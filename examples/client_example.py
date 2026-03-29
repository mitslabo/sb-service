"""
examples/client_example.py - Client usage example for FastAPI service

Run after starting the service:
    SB_ADMIN_KEY=admin123 sb-cdp-serve
    # or
    SB_ADMIN_KEY=admin123 uvicorn sb_service.app:app --port 8000
    $Env:SB_ADMIN_KEY="admin123" ; uv run uvicorn sb_service.app:app --port 8000

    python examples/client_example.py
"""

import base64

import httpx

BASE_URL = "http://localhost:8000"
ADMIN_KEY = "admin123"  # Must match SB_ADMIN_KEY


def key_to_path(key: str) -> str:
    """Convert instance key (JSON) to URL-safe base64url"""
    return base64.urlsafe_b64encode(key.encode()).rstrip(b"=").decode()


def main():
    admin_headers = {"X-Admin-Key": ADMIN_KEY}

    with httpx.Client(base_url=BASE_URL, timeout=90) as client:
        # =========================================================
        # 1. Create users
        # =========================================================
        print("=== Create users ===")
        r = client.post("/admin/users", json={"username": "alice"}, headers=admin_headers)
        r.raise_for_status()
        alice = r.json()
        alice_id = alice["user_id"]
        print(f"Alice: user_id={alice_id}")

        r = client.post("/admin/users", json={"username": "bob"}, headers=admin_headers)
        r.raise_for_status()
        bob_id = r.json()["user_id"]
        print(f"Bob  : user_id={bob_id}")

        # =========================================================
        # 2. Issue API keys
        # =========================================================
        print("=== Issue API keys ===")
        r = client.post(
            f"/admin/users/{alice_id}/keys",
            json={"label": "alice-main"},
            headers=admin_headers,
        )
        r.raise_for_status()
        alice_key_info = r.json()
        alice_key = alice_key_info["key"]
        alice_key_id = alice_key_info["key_id"]
        print(f"Alice key : {alice_key}")
        print("  * Full key is shown only once")

        r = client.post(
            f"/admin/users/{bob_id}/keys",
            json={"label": "bob-main"},
            headers=admin_headers,
        )
        bob_key = r.json()["key"]
        print(f"Bob   key : {bob_key}")

        # =========================================================
        # 3. List users (keys shown as preview only)
        # =========================================================
        print("=== List users ===")
        r = client.get("/admin/users", headers=admin_headers)
        for u in r.json():
            previews = [(k["key_id"], k["key_preview"]) for k in u["api_keys"]]
            print(f"  {u['username']} ({u['user_id']}): {previews}")

        # =========================================================
        # 4. Start instance as Alice
        # =========================================================
        print("=== Start instance as Alice ===")
        r = client.post(
            "/instances",
            json={"headless": True},
            headers={"X-API-Key": alice_key},
        )
        r.raise_for_status()
        ep = r.json()
        print(f"Status : {r.status_code} (201=new)")
        print(f"owner  : {ep['owner']}")
        print(f"cdp_ws : {ep['cdp_ws_url']}")
        inst_key = ep["key"]

        # =========================================================
        # 5. Same params -> Reuse
        # =========================================================
        print("=== Same params -> Reuse ===")
        r = client.post("/instances", json={"headless": True}, headers={"X-API-Key": alice_key})
        print(f"Status : {r.status_code} (200=reused)")
        print(f"ref_count: {r.json()['ref_count']}")

        # =========================================================
        # 6. List instances with Bob
        # =========================================================
        print("=== List instances ===")
        r = client.get("/instances", headers={"X-API-Key": bob_key})
        print(f"Total: {r.json()['total']} instances")

        r = client.get("/instances?mine=true", headers={"X-API-Key": alice_key})
        print(f"Alice's: {r.json()['total']} instances")

        # =========================================================
        # 7. Get instance by key
        # =========================================================
        print("=== Get instance by key ===")
        key_b64 = key_to_path(inst_key)
        r = client.get(f"/instances/{key_b64}", headers={"X-API-Key": alice_key})
        r.raise_for_status()
        print(f"PID: {r.json()['pid']}")

        # =========================================================
        # 8. Revoke key by key_id
        # =========================================================
        print("=== Revoke Alice's key ===")
        r = client.delete(
            f"/admin/users/{alice_id}/keys/{alice_key_id}",
            headers=admin_headers,
        )
        print(f"Status: {r.status_code}")

        r = client.get("/instances", headers={"X-API-Key": alice_key})
        print(f"Access with revoked key -> {r.status_code} (should be 401)")

        # =========================================================
        # 9. Release all instances (admin only)
        # =========================================================
        print("=== Release all instances ===")
        r = client.delete("/instances", headers=admin_headers)
        print(f"Status: {r.status_code}")  # 204

        # =========================================================
        # 10. Delete users
        # =========================================================
        print("=== Delete users ===")
        client.delete(f"/admin/users/{alice_id}", headers=admin_headers)
        client.delete(f"/admin/users/{bob_id}", headers=admin_headers)
        r = client.get("/admin/users", headers=admin_headers)
        print(f"Remaining users: {len(r.json())}")


if __name__ == "__main__":
    main()
