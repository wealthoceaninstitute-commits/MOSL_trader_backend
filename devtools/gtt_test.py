"""GTD + GTT checks against devtools/mock_mofsl.py. Start the backend with GTT_IGNORE_MARKET_HOURS=true."""

import asyncio
import json
import sys
import time
from datetime import date, timedelta

import httpx
import websockets

API = "http://127.0.0.1:8000/api/v1"


def check(cond, label):
    print(("  ✓ " if cond else "  ✗ ") + label)
    if not cond:
        sys.exit(1)


async def main():
    async with httpx.AsyncClient(base_url=API, timeout=20) as h:
        tok = (await h.post("/auth/register", json={"name": "G", "email": f"g{int(time.time())}@woi.in", "password": "secret123"})).json()["access_token"]
        h.headers["Authorization"] = "Bearer " + tok
        run = str(int(time.time()))[-5:]
        ids = []
        for n in ("A", "B"):
            ids.append((await h.post("/clients", json={"name": f"Acct {n}", "client_id": f"G{n}{run}", "api_key": "k", "api_secret": "s",
                                                        "password_hash": "p", "totp_secret": "JBSWY3DPEHPK3PXPJBSWY3DP"})).json()["id"])
        await h.post("/clients/login-all")
        msgs = []

        async def listen():
            async with websockets.connect(f"ws://127.0.0.1:8000/api/v1/ws?token={tok}") as ws:
                async for raw in ws:
                    msgs.append(json.loads(raw))
        lt = asyncio.create_task(listen())
        await asyncio.sleep(1)

        # ── GTD ──
        base = {"exchange": "NSE", "symboltoken": 1594, "buyorsell": "BUY", "ordertype": "LIMIT", "producttype": "DELIVERY",
                "price": 1500, "legs": [{"client_id": ids[0], "quantityinlot": 2}]}
        r = await h.post("/orders/place", json={**base, "orderduration": "GTD"})
        check(r.status_code == 422 and "good-till" in r.text.lower(), "GTD without a date is refused")
        r = await h.post("/orders/place", json={**base, "orderduration": "GTD", "goodtilldate": (date.today() - timedelta(days=1)).isoformat()})
        check(r.status_code == 422, "GTD date in the past is refused")
        till = (date.today() + timedelta(days=20))
        r = (await h.post("/orders/place", json={**base, "orderduration": "GTD", "goodtilldate": till.isoformat()})).json()
        check(r["placed"] == 1, "GTD order accepted by MOFSL (date sent as DD-MMM-YYYY)")
        oid = r["results"][0]["order_id"]
        await asyncio.sleep(0.8)
        o = next(x for x in (await h.get("/orders")).json()["pending"] if x["order_id"] == oid)
        check(o["duration"] == "GTD" and o["good_till"] == till.strftime("%d-%b-%Y"), f"order book shows GTD till {o['good_till']}")
        r = (await h.post("/orders/modify", json={"items": [{"client_id": ids[0], "order_id": oid, "price": 1490}]})).json()
        check(r["results"][0]["status"] == "SUCCESS", "modify keeps the GTD date (MOFSL accepted)")

        # ── GTT ──
        q = (await h.get("/market/quote", params={"exchange": "NSE", "token": 3045})).json()
        ltp = q["l"]
        far = {"exchange": "NSE", "token": 3045, "symbol": "SBIN", "side": "BUY", "product": "VALUEPLUS", "kind": "single",
               "accounts": [{"client_id": ids[0], "lots": 3}, {"client_id": ids[1], "lots": 1}],
               "leg1": {"trigger": round(ltp * 1.5, 2), "order_type": "LIMIT", "price": round(ltp * 1.5, 2)}}
        r = await h.post("/gtt", json={**far, "leg1": {"trigger": ltp, "order_type": "MARKET"}})
        check(r.status_code == 422, "trigger equal to LTP is refused")
        r = await h.post("/gtt", json={**far, "kind": "oco", "leg2": {"trigger": round(ltp * 1.6, 2), "order_type": "MARKET"}})
        check(r.status_code == 422 and "one above" in r.text, "OCO with both triggers on the same side is refused")
        g_far = (await h.post("/gtt", json=far)).json()
        check(g_far["status"] == "active" and g_far["leg1"]["dir"] == "above", f"single GTT created: buy above {g_far['leg1']['trigger']}")
        g_cancel = (await h.post("/gtt", json=far)).json()
        r = (await h.delete(f"/gtt/{g_cancel['id']}")).json()
        check(r["status"] == "cancelled", "GTT cancelled")
        health = (await h.get("http://127.0.0.1:8000/health")).json()
        check(health["gtt_active"] >= 1 and health["feed"] in ("live", "connecting"), f"engine watching {health['gtt_scrips']} scrip(s), feed {health['feed']}")

        # OCO exit, tight triggers → fires within seconds on the random walk
        ltp = (await h.get("/market/quote", params={"exchange": "NSE", "token": 3045})).json()["l"]
        oco = {**far, "side": "SELL", "kind": "oco", "accounts": [{"client_id": ids[0], "lots": 2}, {"client_id": ids[1], "lots": 1}],
               "leg1": {"trigger": round(ltp * 0.9996, 2), "order_type": "MARKET"},
               "leg2": {"trigger": round(ltp * 1.0004, 2), "order_type": "LIMIT", "price": round(ltp * 1.0004, 2)}}
        g = (await h.post("/gtt", json=oco)).json()
        async with httpx.AsyncClient() as m:   # drop the price through the stop-loss leg
            await m.post("http://127.0.0.1:9100/_test/price", json={"exchange": "NSE", "token": 3045, "px": ltp * 0.99})
        t0 = time.time()
        while time.time() - t0 < 20 and not any(m["type"] == "gtt" and m["rule"]["id"] == g["id"] for m in msgs):
            await asyncio.sleep(0.1)
        ev = next((m for m in msgs if m["type"] == "gtt" and m["rule"]["id"] == g["id"]), None)
        check(ev is not None, f"OCO fired after {time.time() - t0:.1f}s, pushed to the browser")
        rule = ev["rule"]
        check(rule["triggered_leg"] == 1, "stop-loss leg fired, target leg dropped")
        check(rule["status"] == "triggered" and len(rule["results"]) == 2 and all(x["status"] == "SUCCESS" for x in rule["results"]),
              f"leg {rule['triggered_leg']} hit at {rule['trigger_ltp']}: orders on both accounts")
        await asyncio.sleep(3)
        tagged = [o for b in (await h.get("/orders")).json().values() for o in b if o["tag"] == f"GTT{g['id']}"]
        check(len(tagged) == 2, f"fired exactly once ({len(tagged)} orders tagged GTT{g['id']})")

        # edit the far GTT to just above the price, then push the simulated price through it
        ltp = (await h.get("/market/quote", params={"exchange": "NSE", "token": 3045})).json()["l"]
        r = await h.patch(f"/gtt/{g_far['id']}", json={"leg1": {"trigger": round(ltp * 1.01, 2), "order_type": "MARKET"}})
        check(r.json()["leg1"]["dir"] == "above", f"edited: buy above {r.json()['leg1']['trigger']} (price {ltp})")
        await asyncio.sleep(1.5)
        st = next(x for x in (await h.get("/gtt")).json() if x["id"] == g_far["id"])["status"]
        check(st == "active", "doesn't fire while price stays below the trigger")
        async with httpx.AsyncClient() as m:
            await m.post("http://127.0.0.1:9100/_test/price", json={"exchange": "NSE", "token": 3045, "px": ltp * 1.03})
        t0 = time.time()
        while time.time() - t0 < 25:
            st = next(x for x in (await h.get("/gtt")).json() if x["id"] == g_far["id"])["status"]
            if st != "active":
                break
            await asyncio.sleep(0.3)
        check(st == "triggered", f"edited GTT fired ({st})")
        lt.cancel()
    print("ALL PASSED")


asyncio.run(main())
