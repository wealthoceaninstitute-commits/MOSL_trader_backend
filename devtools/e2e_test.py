"""End-to-end check against devtools/mock_mofsl.py. Usage: python devtools/e2e_test.py"""

import asyncio
import json
import sys
import time

import httpx
import websockets

API = "http://127.0.0.1:8000/api/v1"
WS = "ws://127.0.0.1:8000/api/v1/ws"


class Live:
    def __init__(self):
        self.msgs = []
        self.ticks = {}

    async def run(self, token):
        async with websockets.connect(f"{WS}?token={token}") as ws:
            self.ws = ws
            async for raw in ws:
                m = json.loads(raw)
                self.msgs.append((time.time(), m))
                if m["type"] == "ticks":
                    self.ticks.update(m["d"])

    def count(self, t):
        return sum(1 for _, m in self.msgs if m["type"] == t)

    async def wait(self, pred, timeout=6.0):
        t0 = time.time()
        while time.time() - t0 < timeout:
            for ts, m in self.msgs:
                if pred(m):
                    return ts - t0, m
            await asyncio.sleep(0.02)
        raise AssertionError("timeout waiting for push")


def check(cond, label):
    print(("  ✓ " if cond else "  ✗ ") + label)
    if not cond:
        sys.exit(1)


async def main():
    async with httpx.AsyncClient(base_url=API, timeout=15) as h:
        r = await h.post("/auth/register", json={"name": "Pramod", "email": f"t{int(time.time())}@woi.in", "password": "secret123"})
        tok = r.json()["access_token"]
        h.headers["Authorization"] = f"Bearer {tok}"

        ids = []
        run = str(int(time.time()))[-5:]  # unique client codes: the simulator keeps state between runs
        for n, cc in [("Master A", "AA" + run), ("Child B", "BB" + run), ("Child C", "CC" + run)]:
            r = await h.post("/clients", json={"name": n, "client_id": cc, "api_key": "key-" + cc, "api_secret": "s",
                                               "password_hash": "pw", "two_fa": "ABCDE1234F", "totp_secret": "JBSWY3DPEHPK3PXP"})
            ids.append(r.json()["id"])
        out = r.json()
        check("api_secret" not in out and "totp_secret" not in out and out["has_totp"], "client API hides secrets")

        live = Live()
        task = asyncio.create_task(live.run(tok))
        await asyncio.sleep(0.3)
        _, snap = await live.wait(lambda m: m["type"] == "snapshot")
        check(snap["clients"] == {}, "snapshot on connect")

        t0 = time.time()
        r = await h.post("/clients/login-all")
        check(all(x["status"] == "success" for x in r.json()["results"]), f"login-all ({time.time() - t0:.2f}s)")
        await live.wait(lambda m: m["type"] == "stream" and m["status"] == "live")
        await live.wait(lambda m: m["type"] == "holdings")
        await asyncio.sleep(1.5)
        check(len(live.ticks) >= 3, f"holdings prices pushed from feed ({len(live.ticks)} scrips ticking)")

        res = (await h.get("/market/search", params={"q": "nifty ce"})).json()
        check(res and res[0]["option_type"] == "CE" and res[0]["lot_size"] == 75, f"symbol search → {res[0]['label']}")
        await h.post("/market/watchlist", json={"exchange": "NSE", "token": 11536, "symbol": "TCS"})
        before = live.count("ticks")
        await asyncio.sleep(1.2)
        check("NSE:11536" in live.ticks, "watchlist symbol streams ticks")
        check(live.count("ticks") - before >= 3, f"tick batches arriving (~{(live.count('ticks') - before) / 1.2:.1f}/s)")

        # Multi-account MARKET order → order + position updates are PUSHED
        t0 = time.time()
        r = await h.post("/orders/place", json={"exchange": "NSE", "symboltoken": 3045, "symbol": "SBIN", "buyorsell": "BUY",
                                                "ordertype": "MARKET", "producttype": "VALUEPLUS",
                                                "legs": [{"client_id": ids[1], "quantityinlot": 10}, {"client_id": ids[2], "quantityinlot": 5}]})
        check(r.json()["placed"] == 2, f"placed on 2 accounts in {time.time() - t0:.2f}s")
        dt, m = await live.wait(lambda m: m["type"] == "order" and m["order"]["symbol"].startswith("SBIN") and m["order"]["bucket"] == "traded")
        check(True, f"fill pushed to browser {dt:.2f}s after placement (mock fills at 0.6s)")
        dt, m = await live.wait(lambda m: m["type"] == "positions" and any(p["net_qty"] for p in m["positions"]))
        check(True, f"positions pushed {dt:.2f}s after placement")

        # LIMIT → modify → cancel
        r = await h.post("/orders/place", json={"exchange": "NSE", "symboltoken": 1594, "buyorsell": "BUY", "ordertype": "LIMIT",
                                                "producttype": "DELIVERY", "price": 1500, "legs": [{"client_id": ids[1], "quantityinlot": 3}]})
        oid = r.json()["results"][0]["order_id"]
        await live.wait(lambda m: m["type"] == "order" and m["order"]["order_id"] == oid)
        r = await h.post("/orders/modify", json={"items": [{"client_id": ids[1], "order_id": oid, "price": 1510, "quantityinlot": 4}]})
        check(r.json()["results"][0]["status"] == "SUCCESS", "modify sends lastmodifiedtime + qtytradedtoday (accepted)")
        await live.wait(lambda m: m["type"] == "order" and m["order"]["order_id"] == oid and m["order"]["qty"] == 4)
        r = await h.post("/orders/cancel", json={"orders": [{"client_id": ids[1], "order_id": oid}]})
        await live.wait(lambda m: m["type"] == "order" and m["order"]["order_id"] == oid and m["order"]["bucket"] == "cancelled")
        check(True, "modify + cancel reflected via push")

        # Copy trading: master fill → children MARKET orders
        r = await h.post("/copy-trading", json={"name": "Nifty copy", "master_client_id": ids[0], "enabled": True,
                                                "children": [{"client_id": ids[1], "multiplier": 2}, {"client_id": ids[2], "multiplier": 0.5}]})
        check(r.status_code == 201, "copy setup created")
        await h.post("/orders/place", json={"exchange": "NSEFO", "symboltoken": 43521, "buyorsell": "BUY", "ordertype": "MARKET",
                                            "producttype": "NORMAL", "legs": [{"client_id": ids[0], "quantityinlot": 1}]})
        dt, ev = await live.wait(lambda m: m["type"] == "copy_event", timeout=8)
        st = {x["client_name"]: (x["status"], x["lots"]) for x in ev["results"]}
        check(st.get("Child B") == ("SUCCESS", 2) and st.get("Child C", ("", 0))[0] == "SKIPPED",
              f"copy fired {dt:.2f}s after master order: {st}")

        # Square off everything (child NIFTY must be skipped: copy mirrors the master's exit)
        await live.wait(lambda m: m["type"] == "positions" and m["client_id"] == ids[1]
                        and any(p["symbol"].startswith("NIFTY") for p in m["positions"]))
        await asyncio.sleep(0.6)
        pos = (await h.get("/portfolio/positions")).json()["positions"]
        keys = [p["key"] for p in pos if p["net_qty"]]
        r = await h.post("/portfolio/close", json={"keys": keys})
        res = r.json()["results"]
        skipped = [x for x in res if x["status"] == "SKIPPED"]
        check(len(skipped) == 1 and all(x["status"] in ("SUCCESS", "SKIPPED") for x in res),
              f"close {len(keys)} positions; child skipped ({skipped[0]['message'] if skipped else '-'})")
        await asyncio.sleep(2.5)
        pos = (await h.get("/portfolio/positions")).json()["positions"]
        check(all(p["net_qty"] == 0 for p in pos), "all positions flat")

        orders = (await h.get("/orders")).json()
        check(len(orders["traded"]) >= 6, f"GET /orders from cache: {sum(len(v) for v in orders.values())} orders")
        t0 = time.time()
        for _ in range(20):
            await h.get("/orders")
        check(True, f"GET /orders avg {(time.time() - t0) / 20 * 1000:.1f} ms (cache, no MOFSL call)")
        task.cancel()
    print("ALL PASSED")


asyncio.run(main())
