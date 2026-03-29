"""
examples/fetch_title.py - Launch a managed browser via sb-service and retrieve page titles

Connects to the browser using Playwright's connect_over_cdp() with the CDP WebSocket URL
returned by sb-service.  The browser lifecycle is fully managed by sb-service; Playwright
only attaches to and detaches from the running Chrome process without closing it.

Prerequisites (start the service in another terminal):
    $Env:SB_ADMIN_KEY="admin123"; uv run uvicorn sb_service.app:app --port 8000

Run:
    uv run examples/fetch_title.py
"""

import uuid
from pathlib import Path

import httpx
from playwright.sync_api import sync_playwright

BASE_URL = "http://localhost:8000"
ADMIN_KEY = "admin123"  # Must match SB_ADMIN_KEY

# Per-site configuration.
# Required keys : name, url
# Optional keys : wait         (float, seconds to pause after navigation, default 0)
#                 browser_args (dict, parameters forwarded to POST /instances)
#                 If browser_args.mobile=True, Playwright applies iPhone 13 emulation.
SITES: list[dict] = [
    {
        "name": "buffalo",
        "url": "https://www.buffalo.jp",
        "browser_args": {
            "headless": False,
            "block_images": True,
        },
    },
    {
        "name": "qoo10_mobile",
        "url": "https://www.qoo10.jp",
        "browser_args": {
            "headless": True,
            "mobile": True,
        },
        "wait": 2,
    },
    {
        "name": "iodata",
        "url": "https://www.iodata.co.jp",
        "browser_args": {
            "headless": False,
            "block_images": True,
        },
    },
]

SNAPSHOT_DIR = Path(__file__).parent / "snapshots"


def main() -> None:
    admin_headers = {"X-Admin-Key": ADMIN_KEY}
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)

    with httpx.Client(base_url=BASE_URL, timeout=120) as client:
        # ----------------------------------------------------------------
        # 1. Create temporary user and issue API key
        # ----------------------------------------------------------------
        username = f"demo-{uuid.uuid4().hex[:8]}"
        r = client.post("/admin/users", json={"username": username}, headers=admin_headers)
        r.raise_for_status()
        user_id = r.json()["user_id"]

        r = client.post(
            f"/admin/users/{user_id}/keys",
            json={"label": "demo"},
            headers=admin_headers,
        )
        r.raise_for_status()
        api_key = r.json()["key"]
        api_headers = {"X-API-Key": api_key}

        # ----------------------------------------------------------------
        # 2. Visit each site with its own browser instance
        # ----------------------------------------------------------------
        print()
        for site in SITES:
            name = site["name"]
            url = site["url"]
            wait_ms: int = int(site.get("wait", 0) * 1000)
            instance_params = site.get("browser_args", {})

            print(f"=== {name}: {url} ===")
            print(f"  instance params : {instance_params}")

            r = client.post("/instances", json=instance_params, headers=api_headers)
            r.raise_for_status()
            ep = r.json()

            cdp_ws_url = ep["cdp_ws_url"]
            print(f"  PID             : {ep['pid']}")
            print(f"  cdp_ws_url      : {cdp_ws_url}")

            # Connect via Playwright CDP without spawning a new Chrome process.
            # sync_playwright().__exit__ disconnects the WebSocket but does NOT
            # send Browser.close, so the Chrome process keeps running until
            # sb-service terminates it via DELETE /instances.
            with sync_playwright() as p:
                browser = p.chromium.connect_over_cdp(cdp_ws_url)
                is_mobile = bool(instance_params.get("mobile"))
                if is_mobile:
                    device = p.devices["iPhone 13"]
                    context = browser.new_context(**device)
                    print("  Emulation       : iPhone 13")
                else:
                    context = browser.new_context()

                page = context.new_page()
                try:
                    page.goto(url, wait_until="domcontentloaded")
                    if wait_ms:
                        page.wait_for_timeout(wait_ms)
                    title = page.title()
                    print(f"  Title           : {title}")

                    screenshot_path = SNAPSHOT_DIR / f"{name}.png"
                    page.screenshot(path=str(screenshot_path), full_page=True)
                    print(f"  Snapshot        : {screenshot_path}")
                finally:
                    page.close()
                    context.close()
                # Exiting the with-block disconnects Playwright; Chrome stays alive.

            print()

        # ----------------------------------------------------------------
        # 3. Show instances, then release all instances at once
        # ----------------------------------------------------------------
        r = client.get("/instances", headers=api_headers)
        r.raise_for_status()
        instances = r.json().get("instances", [])
        print("Managed instances before bulk release:")
        for idx, inst in enumerate(instances, start=1):
            print(
                f"  [{idx}] pid={inst.get('pid')} "
                f"debugger={inst.get('debugger_address')} "
                f"params={inst.get('params')}"
            )

        r = client.delete("/instances", headers=admin_headers)
        r.raise_for_status()

        # ----------------------------------------------------------------
        # 4. Delete the temporary user
        # ----------------------------------------------------------------
        client.delete(f"/admin/users/{user_id}", headers=admin_headers)
        print("All instances released in bulk and user deleted.")


if __name__ == "__main__":
    main()
