"""
sb_service/manager.py - SeleniumBase CDP instance management module

Since SeleniumBase is not thread-safe, each instance is launched in a subprocess,
and CDP endpoints (WebSocket URLs) are returned.

Usage example:
    from sb_service.manager import SBCDPManager

    with SBCDPManager() as manager:
        ep = manager.get_or_create({"headless": True})
        print(ep.cdp_ws_url)  # ws://localhost:PORT/devtools/browser/...
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

# worker.py is placed in the same package directory as this file
_WORKER_SCRIPT = Path(__file__).parent / "worker.py"

DEFAULT_STARTUP_TIMEOUT = 60
DEFAULT_SHUTDOWN_TIMEOUT = 10


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CDPEndpoint:
    """CDP connection information"""

    pid: int
    """Worker subprocess PID"""

    debugger_address: str
    """Example: localhost:9222"""

    cdp_http_url: str
    """Example: http://localhost:9222"""

    cdp_ws_url: str
    """Example: ws://localhost:9222/devtools/browser/<uuid>"""

    params: dict = field(hash=False, compare=False)
    """SB parameters used to launch this endpoint"""

    def __str__(self) -> str:
        return (
            f"CDPEndpoint(pid={self.pid}, "
            f"ws={self.cdp_ws_url or self.cdp_http_url}, "
            f"params={self.params})"
        )


@dataclass
class _Instance:
    proc: subprocess.Popen
    endpoint: CDPEndpoint
    ref_count: int = 1


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------


class SBCDPManager:
    """
    Manager for managing SeleniumBase CDP instances in subprocesses.

    Parameters
    ----------
    startup_timeout : int
        Worker startup timeout in seconds.
    shutdown_timeout : int
        Worker shutdown timeout in seconds.
    worker_script : Path | str | None
        Path to worker.py. If None, the bundled version is used.
    """

    def __init__(
        self,
        startup_timeout: int = DEFAULT_STARTUP_TIMEOUT,
        shutdown_timeout: int = DEFAULT_SHUTDOWN_TIMEOUT,
        worker_script: Path | str | None = None,
    ) -> None:
        self._startup_timeout = startup_timeout
        self._shutdown_timeout = shutdown_timeout
        self._worker_script = Path(worker_script) if worker_script else _WORKER_SCRIPT
        self._lock = threading.Lock()
        self._instances: dict[str, _Instance] = {}

        if not self._worker_script.exists():
            raise FileNotFoundError(f"Worker script not found: {self._worker_script}")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def get_or_create(self, params: dict) -> CDPEndpoint:
        """
        Return a CDP endpoint for the given params.
        Reuses an existing instance if available, otherwise spawns a new subprocess.

        Parameters
        ----------
        params : dict
            Parameters to pass to SeleniumBase SB().
            Available keys: browser, headless, headless2, uc, proxy,
            user_data_dir, extension_dir, window_size, incognito,
            locale_code, block_images, page_load_strategy, do_not_track,
            tag (identifier to create separate instances with same SB params)
        """
        key = _params_key(params)
        with self._lock:
            inst = self._instances.get(key)
            if inst is not None:
                if inst.proc.poll() is None:
                    inst.ref_count += 1
                    logger.debug("Reusing existing instance: %s", inst.endpoint)
                    return inst.endpoint
                else:
                    logger.warning("Existing worker died (rc=%d), restarting", inst.proc.returncode)
                    del self._instances[key]

            return self._spawn(params)

    def release(self, params: dict, force: bool = False) -> None:
        """
        Decrease reference count of the instance for the given params.
        Terminates the subprocess when count reaches 0.
        """
        key = _params_key(params)
        with self._lock:
            inst = self._instances.get(key)
            if inst is None:
                logger.warning("release: unmanaged params: %s", params)
                return
            inst.ref_count -= 1
            if force or inst.ref_count <= 0:
                self._terminate(inst)
                del self._instances[key]
                logger.info("Instance released: %s", params)

    def release_all(self) -> None:
        """Force terminate all instances."""
        with self._lock:
            for inst in list(self._instances.values()):
                self._terminate(inst)
            self._instances.clear()
            logger.info("All instances released")

    def list_instances(self) -> list[dict]:
        """Return information about managed instances."""
        with self._lock:
            return [
                {
                    "key": key,
                    "params": inst.endpoint.params,
                    "endpoint": {
                        "pid": inst.endpoint.pid,
                        "cdp_ws_url": inst.endpoint.cdp_ws_url,
                        "cdp_http_url": inst.endpoint.cdp_http_url,
                        "debugger_address": inst.endpoint.debugger_address,
                    },
                    "ref_count": inst.ref_count,
                    "alive": inst.proc.poll() is None,
                }
                for key, inst in self._instances.items()
            ]

    def is_alive(self, params: dict) -> bool:
        """Check if the instance for the given params is alive."""
        key = _params_key(params)
        with self._lock:
            inst = self._instances.get(key)
            return inst is not None and inst.proc.poll() is None

    # ------------------------------------------------------------------
    # Context Manager
    # ------------------------------------------------------------------

    def __enter__(self) -> SBCDPManager:
        return self

    def __exit__(self, *_) -> None:
        self.release_all()

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _spawn(self, params: dict) -> CDPEndpoint:
        """Spawn a worker subprocess and return CDP information. Assumes lock is held."""
        key = _params_key(params)
        logger.info("Starting worker: params=%s", params)

        proc = subprocess.Popen(
            [sys.executable, str(self._worker_script), "--params", json.dumps(params)],
            stdout=subprocess.PIPE,
            stdin=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )

        result: list[str] = []

        def _read():
            result.append(proc.stdout.readline())

        reader = threading.Thread(target=_read, daemon=True)
        reader.start()
        reader.join(timeout=self._startup_timeout)

        if reader.is_alive():
            proc.terminate()
            raise TimeoutError(
                f"Worker failed to start within {self._startup_timeout}s. params={params}"
            )

        if not result or not result[0].strip():
            stderr = proc.stderr.read()
            raise RuntimeError(f"Worker did not output startup message.\nstderr: {stderr}")

        try:
            info = json.loads(result[0].strip())
        except json.JSONDecodeError as exc:
            proc.terminate()
            raise RuntimeError(f"Failed to parse worker output JSON: {result[0]!r}") from exc

        if info.get("status") != "ready":
            proc.terminate()
            raise RuntimeError(f"Worker startup error: {info.get('error', 'unknown error')}")

        endpoint = CDPEndpoint(
            pid=info["pid"],
            debugger_address=info["debugger_address"],
            cdp_http_url=info["cdp_http_url"],
            cdp_ws_url=info.get("cdp_ws_url", ""),
            params=params,
        )
        logger.info("Worker startup complete: %s", endpoint)
        self._instances[key] = _Instance(proc=proc, endpoint=endpoint)
        return endpoint

    def _terminate(self, inst: _Instance) -> None:
        """Terminate the subprocess for an instance."""
        if inst.proc.poll() is not None:
            return
        try:
            inst.proc.stdin.close()
        except OSError:
            pass
        try:
            inst.proc.wait(timeout=self._shutdown_timeout)
        except subprocess.TimeoutExpired:
            logger.warning("Worker not terminating, force killing (PID=%d)", inst.proc.pid)
            inst.proc.terminate()
            try:
                inst.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                inst.proc.kill()


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------


def _params_key(params: dict) -> str:
    """Normalize params and create a unique string key."""
    return json.dumps(params, sort_keys=True, ensure_ascii=False)
