"""Admin / subscription / password checks. Run against a DB where pramod@woi.in (admin)
and client1@x.in (owns one live MOFSL account) exist, with the mock MOFSL running."""

import asyncio
import json
import sys
from datetime import date, timedelta

import httpx
import websockets

API = "http://127.0.0.1:8000/api/v1"


def check(cond, label):
    print(("  ✓ " if cond else "  ✗ ") + label)
    if not cond:
        sys.exit(1)


async def main():
    async with httpx.AsyncClient(base_url=API, timeout=15) as h:
        r = await h.post("/auth/login", json={"email": "pramod@woi.in", "password": "secret123"})
        admin = {"Authorization": "Bearer " + r.json()["access_token"]}
        me = (await h.get("/auth/me", headers=admin)).json()
        check(me["is_admin"], "v1 database migrated; earliest user became admin")

        r = await h.post("/auth/login", json={"email": "client1@x.in", "password": "secret123"})
        c1 = {"Authorization": "Bearer " + r.json()["access_token"]}
        check((await h.get("/admin/users", headers=c1)).status_code == 403, "non-admin can't open admin API")

        users = (await h.get("/admin/users", headers=admin)).json()
        u1 = next(u for u in users if u["email"] == "client1@x.in")
        check(u1["accounts"] == 1 and u1["status"] == "active", f"admin sees client1 with {u1['accounts']} account")

        # wait for restored MOFSL session, open a live socket as client1
        for _ in range(30):
            if (await h.get("/admin/users", headers=admin)).json()[1]["live_accounts"]:
                break
            await asyncio.sleep(0.2)
        ws = await websockets.connect(f"ws://127.0.0.1:8000/api/v1/ws?token={c1['Authorization'][7:]}")
        snap = json.loads(await ws.recv())
        check(snap["type"] == "snapshot" and len(snap["clients"]) == 1, "client1 live: MOFSL session restored, socket open")

        # disable → kicked, API blocked, login blocked, MOFSL logged out
        r = await h.patch(f"/admin/users/{u1['id']}", headers=admin, json={"is_active": False})
        check(r.json()["status"] == "disabled" and r.json()["live_accounts"] == 0, "disable stops all MOFSL sessions")
        msg, closed = None, None
        try:
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), 3))
                if m["type"] == "blocked":
                    msg = m
        except websockets.ConnectionClosed as e:
            closed = e.rcvd.code if e.rcvd else None
        check(msg == {"type": "blocked", "reason": "disabled"} and closed == 4403, "open tab told 'blocked' and closed (4403)")
        check((await h.get("/clients", headers=c1)).status_code == 401, "old token rejected")
        r = await h.post("/auth/login", json={"email": "client1@x.in", "password": "secret123"})
        check(r.status_code == 403 and r.json()["detail"]["code"] == "account_disabled",
              f"login blocked: {r.json()['detail']['message']}")
        check((await h.patch(f"/admin/users/{me['id']}", headers=admin, json={"is_active": False})).status_code == 400,
              "admin can't disable themself")

        # re-enable with a paid-until in the past → expired
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        r = await h.patch(f"/admin/users/{u1['id']}", headers=admin, json={"is_active": True, "paid_until": yesterday})
        check(r.json()["status"] == "expired", "paid-until in the past = expired")
        r = await h.post("/auth/login", json={"email": "client1@x.in", "password": "secret123"})
        check(r.status_code == 403 and r.json()["detail"]["code"] == "account_expired", f"expired login: {r.json()['detail']['message']}")
        r = await h.patch(f"/admin/users/{u1['id']}", headers=admin,
                          json={"paid_until": (date.today() + timedelta(days=30)).isoformat(), "plan": "Monthly", "max_accounts": 1})
        check(r.json()["status"] == "active", "renewed 30 days")
        r = await h.post("/auth/login", json={"email": "client1@x.in", "password": "secret123"})
        c1 = {"Authorization": "Bearer " + r.json()["access_token"]}
        r = await h.post("/clients", headers=c1, json={"name": "x", "client_id": "Y", "api_key": "k", "api_secret": "s", "password_hash": "p"})
        check(r.status_code == 403, f"account limit enforced: {r.json()['detail']}")

        # admin reset password → temp works once, must change
        r = await h.post(f"/admin/users/{u1['id']}/reset-password", headers=admin)
        temp = r.json()["temporary_password"]
        check((await h.get("/auth/me", headers=c1)).status_code == 401, "reset signs user out everywhere")
        r = await h.post("/auth/login", json={"email": "client1@x.in", "password": temp})
        tok = {"Authorization": "Bearer " + r.json()["access_token"]}
        check((await h.get("/auth/me", headers=tok)).json()["must_change_password"], "temp password works, change required")
        r = await h.post("/auth/change-password", headers=tok, json={"current_password": temp, "new_password": "newpass99"})
        tok2 = {"Authorization": "Bearer " + r.json()["access_token"]}
        check(not (await h.get("/auth/me", headers=tok2)).json()["must_change_password"], "password changed, flag cleared")
        r = await h.post("/auth/login", json={"email": "client1@x.in", "password": "newpass99"})
        check(r.status_code == 200, "new password signs in")

        # admin creates a user with generated password
        r = await h.post("/admin/users", headers=admin, json={"email": "new@x.in", "name": "New Client",
                                                              "paid_until": (date.today() + timedelta(days=30)).isoformat()})
        check(r.status_code == 201 and len(r.json()["temporary_password"]) == 10, "admin created user with temporary password")
        cfg = (await h.get("/auth/config")).json()
        r = await h.post("/auth/forgot-password", json={"email": "client1@x.in"})
        check(r.json()["email_reset"] == cfg["email_reset"], f"forgot-password answers (email configured: {cfg['email_reset']})")
    print("ALL PASSED")


asyncio.run(main())
