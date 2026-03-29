"""
sb_service/app.py - SeleniumBase CDP Manager FastAPI service

Startup:
    uvicorn sb_service.app:app --host 0.0.0.0 --port 8000
    # or via pyproject.toml scripts:
    sb-cdp-serve

Environment variables (or .env):
    SB_STARTUP_TIMEOUT=60
    SB_SHUTDOWN_TIMEOUT=10
    SB_WORKER_SCRIPT=          # Empty=use bundled worker.py
    SB_ADMIN_KEY=your_secret   # For admin operations (required)
    SB_KEY_STORE_PATH=./api_keys.json
    SB_MAX_INSTANCES=10
    SB_LOG_LEVEL=INFO

Authentication:
    Admin    → X-Admin-Key header for /admin/* operations
    Users    → X-API-Key header for /instances, /health operations
"""

from __future__ import annotations

import asyncio
import base64
import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from sb_service.auth import KeyStore, User
from sb_service.manager import SBCDPManager, _params_key

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SB_", env_file=".env", extra="ignore")

    startup_timeout: int = Field(60, description="Worker startup timeout (seconds)")
    shutdown_timeout: int = Field(10, description="Worker shutdown timeout (seconds)")
    worker_script: str = Field("", description="Path to worker.py (empty=use bundled)")
    admin_key: str = Field("", description="Admin key (empty=admin API disabled)")
    key_store_path: str = Field("api_keys.json", description="Key store JSON path")
    max_instances: int = Field(0, description="Max concurrent instances (0=unlimited)")
    log_level: str = Field("INFO")
    host: str = Field("0.0.0.0", description="sb-cdp-serve startup host")
    port: int = Field(8000, description="sb-cdp-serve startup port")
    reload: bool = Field(False, description="uvicorn --reload flag")


settings = Settings()

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Global singletons
# ---------------------------------------------------------------------------

_manager: SBCDPManager | None = None
_key_store: KeyStore | None = None


def get_manager() -> SBCDPManager:
    if _manager is None:
        raise RuntimeError("Manager not initialized")
    return _manager


def get_key_store() -> KeyStore:
    if _key_store is None:
        raise RuntimeError("KeyStore not initialized")
    return _key_store


# ---------------------------------------------------------------------------
# Authentication dependencies
# ---------------------------------------------------------------------------

_user_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
_admin_key_header = APIKeyHeader(name="X-Admin-Key", auto_error=False)


async def get_current_user(
    raw_key: Annotated[str | None, Depends(_user_key_header)],
    request: Request,
) -> User:
    ks = get_key_store()
    if not raw_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="X-API-Key header is required",
            headers={"WWW-Authenticate": "ApiKey"},
        )
    user = ks.authenticate(raw_key)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid API key",
            headers={"WWW-Authenticate": "ApiKey"},
        )
    request.state.user = user
    return user


async def verify_admin_key(
    admin_key: Annotated[str | None, Depends(_admin_key_header)],
) -> None:
    if not settings.admin_key:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin API is disabled (SB_ADMIN_KEY not set)",
        )
    if not admin_key or not secrets.compare_digest(admin_key, settings.admin_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin key",
            headers={"WWW-Authenticate": "ApiKey"},
        )


UserDep = Annotated[User, Depends(get_current_user)]
AdminDep = Annotated[None, Depends(verify_admin_key)]

# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _manager, _key_store

    _key_store = KeyStore(store_path=Path(settings.key_store_path))

    worker_script = Path(settings.worker_script) if settings.worker_script else None
    _manager = SBCDPManager(
        startup_timeout=settings.startup_timeout,
        shutdown_timeout=settings.shutdown_timeout,
        worker_script=worker_script,
    )
    logger.info(
        "Startup complete (startup_timeout=%ds, max_instances=%d)",
        settings.startup_timeout,
        settings.max_instances,
    )

    yield

    instances = _manager.list_instances()
    logger.info("Shutdown: managed instances before release: %d", len(instances))
    for idx, info in enumerate(instances, start=1):
        logger.info(
            "  [%d] key=%s owner=%s pid=%s ref_count=%s alive=%s params=%s",
            idx,
            info.get("key"),
            _instance_owner.get(info.get("key", ""), "-"),
            info.get("endpoint", {}).get("pid"),
            info.get("ref_count"),
            info.get("alive"),
            info.get("params"),
        )

    logger.info("Shutdown: releasing all instances")
    await asyncio.to_thread(_manager.release_all)
    logger.info("Shutdown complete")


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

app = FastAPI(
    title="SeleniumBase CDP Manager",
    description=(
        "API to manage SeleniumBase in subprocesses and provide CDP endpoints.\n\n"
        "**User operations**: Set the issued key in the `X-API-Key` header.\n"
        "**Admin operations**: Set the admin key in the `X-Admin-Key` header."
    ),
    version="2.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class CreateUserRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)


class CreateKeyRequest(BaseModel):
    label: str = Field("", max_length=64)


class UserResponse(BaseModel):
    user_id: str
    username: str
    created_at: str
    api_keys: list[dict]


class ApiKeyCreatedResponse(BaseModel):
    key_id: str
    key: str = Field(..., description="Full key — shown only on creation")
    label: str
    created_at: str
    user_id: str
    username: str


class RevokeKeyResponse(BaseModel):
    revoked: bool
    key_id: str


class BrowserParams(BaseModel):
    browser: str = Field("chrome")
    headless: bool = Field(False)
    headless2: bool = Field(False)
    uc: bool = Field(False)
    proxy: str | None = Field(None)
    user_data_dir: str | None = Field(None)
    extension_dir: str | None = Field(None)
    window_size: str | None = Field(None)
    incognito: bool = Field(False)
    guest_mode: bool = Field(False)
    locale_code: str | None = Field(None)
    block_images: bool = Field(False)
    do_not_track: bool = Field(False)
    page_load_strategy: str = Field("normal")
    tag: str | None = Field(
        None, description="Identifier to separate instances with same SB params"
    )

    def to_clean_dict(self) -> dict:
        raw = self.model_dump(exclude_none=True)
        defaults_false = {
            "headless",
            "headless2",
            "uc",
            "incognito",
            "guest_mode",
            "block_images",
            "do_not_track",
        }
        return {
            k: v
            for k, v in raw.items()
            if not (k in defaults_false and v is False)
            and not (k == "browser" and v == "chrome")
            and not (k == "page_load_strategy" and v == "normal")
        }


class CDPEndpointResponse(BaseModel):
    key: str
    pid: int
    debugger_address: str
    cdp_http_url: str
    cdp_ws_url: str
    params: dict
    ref_count: int
    alive: bool
    owner: str = Field(..., description="Username of the user who created this instance")


class InstanceListResponse(BaseModel):
    total: int
    instances: list[CDPEndpointResponse]


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------

_instance_owner: dict[str, str] = {}


def _build_response(info: dict) -> CDPEndpointResponse:
    return CDPEndpointResponse(
        key=info["key"],
        pid=info["endpoint"]["pid"],
        debugger_address=info["endpoint"]["debugger_address"],
        cdp_http_url=info["endpoint"]["cdp_http_url"],
        cdp_ws_url=info["endpoint"]["cdp_ws_url"],
        params=info["params"],
        ref_count=info["ref_count"],
        alive=info["alive"],
        owner=_instance_owner.get(info["key"], "unknown"),
    )


def _find_instance_info(manager: SBCDPManager, key: str) -> dict | None:
    for info in manager.list_instances():
        if info["key"] == key:
            return info
    return None


def _try_decode_key(key: str) -> str:
    try:
        decoded = base64.urlsafe_b64decode(key + "==").decode("utf-8")
        if decoded.startswith("{"):
            return decoded
    except Exception:
        pass
    return key


# ---------------------------------------------------------------------------
# Endpoints: System
# ---------------------------------------------------------------------------


@app.get("/health", tags=["system"])
async def health():
    """Service health check and instance count"""
    manager = get_manager()
    instances = manager.list_instances()
    return {
        "status": "ok",
        "instance_count": len(instances),
        "alive_count": sum(1 for i in instances if i["alive"]),
    }


# ---------------------------------------------------------------------------
# Endpoints: Admin — User management
# ---------------------------------------------------------------------------


@app.post(
    "/admin/users",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["admin"],
    summary="Create user",
)
async def create_user(body: CreateUserRequest, _admin: AdminDep):
    try:
        user = get_key_store().create_user(body.username)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return user.to_public_dict()


@app.get("/admin/users", response_model=list[UserResponse], tags=["admin"], summary="List users")
async def list_users(_admin: AdminDep):
    return [u.to_public_dict() for u in get_key_store().list_users()]


@app.get(
    "/admin/users/{user_id}",
    response_model=UserResponse,
    tags=["admin"],
    summary="Get user",
)
async def get_user(user_id: str, _admin: AdminDep):
    user = get_key_store().get_user(user_id)
    if not user:
        raise HTTPException(status_code=404, detail=f"User not found: {user_id}")
    return user.to_public_dict()


@app.delete(
    "/admin/users/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["admin"],
    summary="Delete user (also deletes all associated keys)",
)
async def delete_user(user_id: str, _admin: AdminDep):
    if not get_key_store().delete_user(user_id):
        raise HTTPException(status_code=404, detail=f"User not found: {user_id}")


# ---------------------------------------------------------------------------
# Endpoints: Admin — API key management
# ---------------------------------------------------------------------------


@app.post(
    "/admin/users/{user_id}/keys",
    response_model=ApiKeyCreatedResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["admin"],
    summary="Issue API key",
)
async def create_api_key(user_id: str, body: CreateKeyRequest, _admin: AdminDep):
    ks = get_key_store()
    try:
        ak = ks.create_key(user_id, label=body.label)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    user = ks.get_user(user_id)
    return ApiKeyCreatedResponse(
        key_id=ak.key_id,
        key=ak.key,
        label=ak.label,
        created_at=ak.created_at,
        user_id=user_id,
        username=user.username,
    )


@app.delete(
    "/admin/users/{user_id}/keys/{key_id}",
    response_model=RevokeKeyResponse,
    tags=["admin"],
    summary="Revoke API key",
)
async def revoke_api_key(user_id: str, key_id: str, _admin: AdminDep):
    if not get_key_store().revoke_key(user_id, key_id):
        raise HTTPException(
            status_code=404,
            detail=f"Key not found: user_id={user_id} key_id={key_id}",
        )
    return RevokeKeyResponse(revoked=True, key_id=key_id)


@app.delete(
    "/admin/users/{user_id}/keys",
    tags=["admin"],
    summary="Revoke all API keys for a user",
)
async def revoke_all_keys(user_id: str, _admin: AdminDep):
    ks = get_key_store()
    count = ks.revoke_all_keys(user_id)
    if count == 0 and not ks.get_user(user_id):
        raise HTTPException(status_code=404, detail=f"User not found: {user_id}")
    return {"revoked_count": count, "user_id": user_id}


# ---------------------------------------------------------------------------
# Endpoints: User — CDP instance operations
# ---------------------------------------------------------------------------


@app.post(
    "/instances",
    response_model=CDPEndpointResponse,
    tags=["instances"],
    summary="Get or create instance (201=new, 200=reused)",
)
async def get_or_create_instance(body: BrowserParams, current_user: UserDep):
    manager = get_manager()
    params = body.to_clean_dict()
    key = _params_key(params)

    if settings.max_instances > 0:
        instances = manager.list_instances()
        if key not in {i["key"] for i in instances} and len(instances) >= settings.max_instances:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Maximum instance limit ({settings.max_instances}) reached",
            )

    is_new = not manager.is_alive(params)

    try:
        await asyncio.to_thread(manager.get_or_create, params)
    except (TimeoutError, RuntimeError, FileNotFoundError) as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    if is_new:
        _instance_owner[key] = current_user.username

    info = _find_instance_info(manager, key)
    if not info:
        raise HTTPException(status_code=500, detail="Failed to retrieve instance information")

    return JSONResponse(
        content=_build_response(info).model_dump(),
        status_code=status.HTTP_201_CREATED if is_new else status.HTTP_200_OK,
    )


@app.get(
    "/instances",
    response_model=InstanceListResponse,
    tags=["instances"],
    summary="List instances",
)
async def list_instances(
    current_user: UserDep,
    mine: bool = Query(False, description="Show only instances created by me"),
):
    manager = get_manager()
    responses = [_build_response(i) for i in manager.list_instances()]
    if mine:
        responses = [r for r in responses if r.owner == current_user.username]
    return InstanceListResponse(total=len(responses), instances=responses)


@app.get(
    "/instances/{key}",
    response_model=CDPEndpointResponse,
    tags=["instances"],
    summary="Get instance (by key)",
)
async def get_instance(key: str, current_user: UserDep):
    manager = get_manager()
    decoded_key = _try_decode_key(key)
    info = _find_instance_info(manager, decoded_key)
    if not info:
        raise HTTPException(status_code=404, detail=f"Instance not found: {decoded_key!r}")
    return _build_response(info)


@app.delete(
    "/instances/{key}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["instances"],
    summary="Release instance (by key)",
)
async def release_instance(
    key: str,
    current_user: UserDep,
    force: bool = Query(False, description="Force termination regardless of ref count"),
):
    manager = get_manager()
    decoded_key = _try_decode_key(key)
    info = _find_instance_info(manager, decoded_key)
    if not info:
        raise HTTPException(status_code=404, detail=f"Instance not found: {decoded_key!r}")
    await asyncio.to_thread(manager.release, info["params"], force)
    if force or info["ref_count"] <= 1:
        _instance_owner.pop(decoded_key, None)


@app.delete(
    "/instances",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["instances"],
    summary="Release all instances (admin key required)",
    dependencies=[Depends(verify_admin_key)],
)
async def release_all_instances():
    manager = get_manager()
    await asyncio.to_thread(manager.release_all)
    _instance_owner.clear()


# ---------------------------------------------------------------------------
# CLI entry point (sb-cdp-serve)
# ---------------------------------------------------------------------------


def _serve() -> None:
    """Entry point for sb-cdp-serve in pyproject.toml [project.scripts]."""
    import uvicorn

    uvicorn.run(
        "sb_service.app:app",
        host=settings.host,
        port=settings.port,
        reload=settings.reload,
    )


if __name__ == "__main__":
    _serve()
