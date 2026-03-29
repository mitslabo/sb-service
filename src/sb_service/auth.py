"""
auth.py - User and API key management

Storage: JSON file (default: ./api_keys.json)
Thread-safe: Protected by threading.RLock

Key format: sbcdp_<uid6>_<random32hex>
  Example: sbcdp_a1b2c3_4f9e2d1c8b7a6e5d4c3b2a1f0e9d8c7b
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

KEY_PREFIX = "sbcdp"
KEY_RANDOM_BYTES = 16  # 32 hex characters
UID_BYTES = 3  # 6 hex characters


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _generate_key(user_id: str) -> str:
    uid6 = user_id[:6].ljust(6, "0")
    rand = secrets.token_hex(KEY_RANDOM_BYTES)
    return f"{KEY_PREFIX}_{uid6}_{rand}"


# ---------------------------------------------------------------------------
# data classes
# ---------------------------------------------------------------------------


@dataclass
class ApiKey:
    key_id: str  # Short ID (first 8 characters)
    key: str  # Full key (returned only on creation, no hashing needed for storage)
    label: str
    created_at: str


@dataclass
class User:
    user_id: str
    username: str
    created_at: str
    api_keys: list[ApiKey] = field(default_factory=list)

    def to_public_dict(self) -> dict:
        """Return public information without full key values"""
        return {
            "user_id": self.user_id,
            "username": self.username,
            "created_at": self.created_at,
            "api_keys": [
                {
                    "key_id": k.key_id,
                    "key_preview": k.key[:16] + "...",
                    "label": k.label,
                    "created_at": k.created_at,
                }
                for k in self.api_keys
            ],
        }


# ---------------------------------------------------------------------------
# KeyStore
# ---------------------------------------------------------------------------


class KeyStore:
    """
    Store for managing users and API keys.

    Parameters
    ----------
    store_path : Path
        Path to the JSON file.
    """

    def __init__(self, store_path: Path = Path("api_keys.json")) -> None:
        self._path = store_path
        self._lock = threading.RLock()
        # user_id -> User
        self._users: dict[str, User] = {}
        # api_key (full) -> user_id (fast lookup index)
        self._key_index: dict[str, str] = {}
        self._load()

    # ------------------------------------------------------------------
    # User management
    # ------------------------------------------------------------------

    def create_user(self, username: str) -> User:
        """Create a user. Username must be unique."""
        with self._lock:
            if self._find_user_by_name(username):
                raise ValueError(f"Username '{username}' already exists")
            user_id = secrets.token_hex(UID_BYTES)
            user = User(
                user_id=user_id,
                username=username,
                created_at=_now_iso(),
            )
            self._users[user_id] = user
            self._save()
            logger.info("User created: %s (%s)", username, user_id)
            return user

    def get_user(self, user_id: str) -> User | None:
        with self._lock:
            return self._users.get(user_id)

    def list_users(self) -> list[User]:
        with self._lock:
            return list(self._users.values())

    def delete_user(self, user_id: str) -> bool:
        """Delete a user and all associated keys."""
        with self._lock:
            user = self._users.pop(user_id, None)
            if user is None:
                return False
            for ak in user.api_keys:
                self._key_index.pop(ak.key, None)
            self._save()
            logger.info("User deleted: %s (%s)", user.username, user_id)
            return True

    # ------------------------------------------------------------------
    # API key management
    # ------------------------------------------------------------------

    def create_key(self, user_id: str, label: str = "") -> ApiKey:
        """Issue a new API key for a user."""
        with self._lock:
            user = self._users.get(user_id)
            if user is None:
                raise KeyError(f"User not found: {user_id}")
            raw_key = _generate_key(user_id)
            key_id = raw_key[-8:]  # Last 8 characters as ID
            ak = ApiKey(
                key_id=key_id,
                key=raw_key,
                label=label or f"key-{len(user.api_keys) + 1}",
                created_at=_now_iso(),
            )
            user.api_keys.append(ak)
            self._key_index[raw_key] = user_id
            self._save()
            logger.info(
                "API key issued: user=%s label=%s key_id=%s", user.username, ak.label, key_id
            )
            return ak

    def revoke_key(self, user_id: str, key_id: str) -> bool:
        """Revoke a key matching the given key_id."""
        with self._lock:
            user = self._users.get(user_id)
            if user is None:
                return False
            for ak in user.api_keys:
                if ak.key_id == key_id:
                    user.api_keys.remove(ak)
                    self._key_index.pop(ak.key, None)
                    self._save()
                    logger.info("API key revoked: user=%s key_id=%s", user.username, key_id)
                    return True
            return False

    def revoke_all_keys(self, user_id: str) -> int:
        """Revoke all keys for a user and return the count of deleted keys."""
        with self._lock:
            user = self._users.get(user_id)
            if user is None:
                return 0
            count = len(user.api_keys)
            for ak in user.api_keys:
                self._key_index.pop(ak.key, None)
            user.api_keys.clear()
            self._save()
            return count

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    def authenticate(self, raw_key: str) -> User | None:
        """
        Authenticate an API key and return the corresponding user.
        Returns None if the key is invalid.
        """
        with self._lock:
            user_id = self._key_index.get(raw_key)
            if user_id is None:
                return None
            return self._users.get(user_id)

    # ------------------------------------------------------------------
    # Helper methods
    # ------------------------------------------------------------------

    def _find_user_by_name(self, username: str) -> User | None:
        """Search for a user by username."""
        for user in self._users.values():
            if user.username == username:
                return user
        return None

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _load(self) -> None:
        if not self._path.exists():
            logger.debug("Key store file not found, initializing empty: %s", self._path)
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            for ud in data.get("users", []):
                api_keys = [ApiKey(**k) for k in ud.get("api_keys", [])]
                user = User(
                    user_id=ud["user_id"],
                    username=ud["username"],
                    created_at=ud["created_at"],
                    api_keys=api_keys,
                )
                self._users[user.user_id] = user
                for ak in api_keys:
                    self._key_index[ak.key] = user.user_id
            logger.info(
                "Key store loaded: %d users, %d keys",
                len(self._users),
                len(self._key_index),
            )
        except Exception as exc:
            logger.error("Key store loading failed: %s", exc)

    def _save(self) -> None:
        tmp = self._path.with_suffix(".json.tmp")
        payload = {
            "users": [
                {
                    "user_id": u.user_id,
                    "username": u.username,
                    "created_at": u.created_at,
                    "api_keys": [asdict(k) for k in u.api_keys],
                }
                for u in self._users.values()
            ]
        }
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._path)  # Atomic replace
        except Exception as exc:
            logger.error("Key store saving failed: %s", exc)
