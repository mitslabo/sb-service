"""
sb_service/worker.py - SeleniumBase CDP Worker (runs as subprocess)

Startup example:
    python -m sb_service.worker --params '{"headless": true, "uc": true}'
    # or via pyproject.toml scripts:
    sb-cdp-worker --params '{"headless": true}'

Outputs CDP endpoint information as JSON to stdout,
and stays alive until stdin is closed (or SIGTERM is received).
"""

import argparse
import json
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request


def _fetch_cdp_ws_url(debugger_address: str, retries: int = 10) -> str:
    """
    Fetch WebSocket URL from Chrome DevTools /json/version.
    Retries since it may not respond immediately after startup.
    """
    url = f"http://{debugger_address}/json/version"
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(url, timeout=3) as resp:
                data = json.loads(resp.read())
                return data.get("webSocketDebuggerUrl", "")
        except (urllib.error.URLError, json.JSONDecodeError):
            if attempt < retries - 1:
                time.sleep(0.5)
    return ""


def _stdin_watchdog(stop_event: threading.Event) -> None:
    """
    Set event when parent process closes stdin.
    This prevents worker from staying alive when parent process dies.
    """
    try:
        sys.stdin.read()  # Block until stdin is closed
    except Exception:
        pass
    finally:
        stop_event.set()


def _emit(data: dict) -> None:
    sys.stdout.write(json.dumps(data) + "\n")
    sys.stdout.flush()


def main() -> None:
    parser = argparse.ArgumentParser(description="SeleniumBase CDP Worker")
    parser.add_argument(
        "--params",
        type=str,
        default="{}",
        help="JSON string: parameters to pass to SeleniumBase SB()",
    )
    args = parser.parse_args()

    try:
        params: dict = json.loads(args.params)
    except json.JSONDecodeError as exc:
        _emit({"status": "error", "error": f"Failed to parse params JSON: {exc}"})
        sys.exit(1)

    # ---- Build SeleniumBase SB() keyword arguments ----
    ALLOWED_KEYS = {
        "browser",  # "chrome" | "firefox" | "edge"
        "headless",  # bool
        "headless2",  # bool (--headless=new)
        "uc",  # bool (Undetected-Chrome)
        "proxy",  # "host:port" | "user:pass@host:port"
        "user_data_dir",  # str
        "extension_dir",  # str
        "extension_zip",  # str
        "window_size",  # "width,height"
        "page_load_strategy",  # "normal" | "eager" | "none"
        "incognito",  # bool
        "guest_mode",  # bool
        "locale_code",  # e.g. "ja"
        "block_images",  # bool
        "do_not_track",  # bool
    }
    sb_kwargs: dict = {k: v for k, v in params.items() if k in ALLOWED_KEYS}

    # SeleniumBase headless mode requires uc=True to expose goog:chromeOptions.debuggerAddress.
    # Without uc=True, the CDP endpoint is not available in capabilities, causing startup failure.
    if sb_kwargs.get("headless") or sb_kwargs.get("headless2"):
        sb_kwargs.setdefault("uc", True)
    else:
        sb_kwargs.setdefault("uc", False)

    stop_event = threading.Event()

    # SIGTERM / SIGINT handler
    def _on_signal(sig, frame):
        stop_event.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    # stdin watchdog thread (monitor parent process)
    watchdog = threading.Thread(target=_stdin_watchdog, args=(stop_event,), daemon=True)
    watchdog.start()

    # ---- Start SeleniumBase ----
    try:
        from seleniumbase import SB  # type: ignore
    except ImportError:
        _emit({"status": "error", "error": "seleniumbase is not installed"})
        sys.exit(1)

    try:
        with SB(**sb_kwargs) as sb:
            # Get Chrome debugger address
            caps = sb.driver.capabilities
            debugger_address: str = caps.get("goog:chromeOptions", {}).get(
                "debuggerAddress", ""
            ) or caps.get("se:cdp", "").replace("http://", "").replace("ws://", "")

            if not debugger_address:
                _emit(
                    {
                        "status": "error",
                        "error": "Failed to get debuggerAddress. "
                        "Check if running in Chrome or uc mode.",
                    }
                )
                sys.exit(1)

            cdp_http_url = f"http://{debugger_address}"
            cdp_ws_url = _fetch_cdp_ws_url(debugger_address)

            _emit(
                {
                    "status": "ready",
                    "pid": os.getpid(),
                    "debugger_address": debugger_address,
                    "cdp_http_url": cdp_http_url,
                    "cdp_ws_url": cdp_ws_url,
                    "params": params,
                }
            )

            # ---- Wait until stop signal is received ----
            while not stop_event.is_set():
                stop_event.wait(timeout=0.2)

    except Exception as exc:
        _emit({"status": "error", "error": str(exc)})
        sys.exit(1)


if __name__ == "__main__":
    main()
