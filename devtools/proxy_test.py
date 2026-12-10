"""Static-IP proxy checks. Needs mock MOFSL on :9100 and an auth proxy on :8899
(user sip_test / password "s3cr:et@pw"), backend with PROXY_IP_CHECK_URL=http://127.0.0.1:9100/ip."""

import asyncio
import sys
import time

import httpx

API = "http://127.0.0.1:8000/api/v1"
GOOD = {"enabled": True, "scheme": "http", "host": "127.0.0.1", "port": 8899, "username": "sip_test", "password": "s3cr:et@pw"}


def check(cond, label):
    print(("  ✓ " if cond else "  ✗ ") + label)
    if not cond:
        sys.exit(1)


def counts():
    try:
        return open("/tmp/proxy_counts.txt").read()
    except FileNotFoundError:
        return ""


def hits(sub):
    return sum(int(l.split(" ", 1)[0]) for l in counts().splitlines() if sub in l)


async def main():
    async with httpx.AsyncClient(base_url=API, timeout=30) as h:
        r = await h.post("/auth/register", json={"name": "Proxy T", "email": f"p{int(time.time())}@woi.in", "password": "secret123"})
        h.headers["Authorization"] = "Bearer " + r.json()["access_token"]
        cc = "PX" + str(int(time.time()))[-5:]
        cid = (await h.post("/clients", json={"name": "Proxied", "client_id": cc, "api_key": "k", "api_secret": "s",
                                               "password_hash": "pw", "totp_secret": "JBSWY3DPEHPK3PXPJBSWY3DP"})).json()["id"]

        r = (await h.post(f"/clients/{cid}/proxy/test", json={**GOOD, "password": "wrong"})).json()
        check(not r["ok"] and "Check host" in (r["error"] or ""), f"wrong password reported: {r['error'][:70]}")
        r = (await h.post(f"/clients/{cid}/proxy/test", json=GOOD)).json()
        check(r["ok"] and r["ip"] == "178.94.250.59" and r["mofsl_reachable"], f"test shows exit IP {r['ip']} in {r['latency_ms']} ms")
        check("s3cr" not in r["proxy"], f"password hidden in reply: {r['proxy']}")

        # login while proxy is OFF, then save proxy → live session re-logs in through it
        await h.post(f"/clients/{cid}/login")
        r = (await h.put(f"/clients/{cid}/proxy", json=GOOD)).json()
        c = r["client"]
        check(c["proxy_enabled"] and c["proxy_ip"] == "178.94.250.59" and c["has_proxy_password"] and "proxy_password" not in c,
              "saved; exit IP stored; password not returned")
        check(r["relogin"]["status"] == "success", f"live account re-logged in: {r['relogin']['message']}")

        await asyncio.sleep(2)
        before = counts()
        rest = [l for l in before.splitlines() if "/rest/" in l]
        check(any("authdirectapi" in l for l in rest), "MOFSL login went through the proxy")
        check(any("CONNECT 127.0.0.1:9100" in l for l in before.splitlines()), "WebSockets tunnelled via CONNECT")

        # blank password keeps the saved one
        r = (await h.put(f"/clients/{cid}/proxy", json={**GOOD, "password": ""})).json()
        check(r["test"]["ok"], "saving with blank password keeps the stored password")

        # place an order → goes through proxy
        n0 = hits("placeorder")
        await h.post("/orders/place", json={"exchange": "NSE", "symboltoken": 3045, "buyorsell": "BUY", "ordertype": "MARKET",
                                            "producttype": "VALUEPLUS", "legs": [{"client_id": cid, "quantityinlot": 1}]})
        await asyncio.sleep(1.5)
        check(hits("placeorder") == n0 + 1, "order placed through the proxy")

        # turn proxy off → direct again
        r = (await h.put(f"/clients/{cid}/proxy", json={**GOOD, "enabled": False})).json()
        check(not r["client"]["proxy_enabled"] and r["relogin"]["status"] == "success", "proxy off: re-logged in directly")
        n_login = hits("authdirectapi")
        await h.post(f"/clients/{cid}/logout")
        await h.post(f"/clients/{cid}/login")
        await asyncio.sleep(1.2)
        check(hits("authdirectapi") == n_login, "with proxy off, login no longer uses the proxy")
    print("ALL PASSED")


asyncio.run(main())
