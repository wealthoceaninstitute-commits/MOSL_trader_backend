"""
Offline MOFSL simulator for development and testing.

Implements the subset of MOFSL OpenAPI this app uses:
  REST  /rest/login/*, /rest/book/*, /rest/trans/*, /rest/report/*
  CSV   /getscripmastercsv?name=NSE|NSEFO
  WS    /ws    order/trade status (JSON)
  WS    /feed  market-data broadcast (binary 30-byte records, same layout as MOFSL)

Run:   uvicorn devtools.mock_mofsl:app --port 9100
Point the backend at it with env vars:
  MOFSL_BASE_URL=http://127.0.0.1:9100
  MOFSL_TRADE_WS_URL=ws://127.0.0.1:9100/ws
  MOFSL_FEED_URL=ws://127.0.0.1:9100/feed
  MOFSL_SCRIP_MASTER_URL=http://127.0.0.1:9100/getscripmastercsv
  STATIC_IP=127.0.0.1

Not for production. Prices are a random walk; MARKET orders fill after ~0.6 s.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import random
import struct
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Set

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import PlainTextResponse

app = FastAPI(title="Mock MOFSL")

EPOCH_1980 = 315532800
NEXT_EXPIRY = (datetime.now() + timedelta(days=(3 - datetime.now().weekday()) % 7 + 7)).strftime("%d-%b-%Y")

SCRIPS = {
    ("NSE", 2885): {"sym": "RELIANCE", "name": "RELIANCE EQ", "px": 1285.0, "lot": 1, "inst": "EQ"},
    ("NSE", 1594): {"sym": "INFY", "name": "INFY EQ", "px": 1890.0, "lot": 1, "inst": "EQ"},
    ("NSE", 11536): {"sym": "TCS", "name": "TCS EQ", "px": 4120.0, "lot": 1, "inst": "EQ"},
    ("NSE", 1333): {"sym": "HDFCBANK", "name": "HDFCBANK EQ", "px": 1745.0, "lot": 1, "inst": "EQ"},
    ("NSE", 3045): {"sym": "SBIN", "name": "SBIN EQ", "px": 812.0, "lot": 1, "inst": "EQ"},
    ("NSE", 14977): {"sym": "POWERGRID", "name": "POWERGRID EQ", "px": 318.0, "lot": 1, "inst": "EQ"},
    ("NSEFO", 43521): {"sym": "NIFTY", "name": f"NIFTY {NEXT_EXPIRY} 24500 CE", "px": 182.0, "lot": 75,
                        "inst": "OPTIDX", "strike": 24500, "opt": "CE"},
    ("NSEFO", 43522): {"sym": "NIFTY", "name": f"NIFTY {NEXT_EXPIRY} 24500 PE", "px": 141.0, "lot": 75,
                        "inst": "OPTIDX", "strike": 24500, "opt": "PE"},
    ("NSEFO", 43001): {"sym": "NIFTY", "name": f"NIFTY {NEXT_EXPIRY} FUT", "px": 24560.0, "lot": 75, "inst": "FUTIDX"},
}
PREV = {k: v["px"] for k, v in SCRIPS.items()}
WIRE = {"NSE": ("N", "C"), "NSEFO": ("N", "D")}

TOKENS: Dict[str, str] = {}                 # auth token -> client id
ORDERS: Dict[str, Dict[str, Dict[str, Any]]] = {}
TRADES: Dict[str, List[Dict[str, Any]]] = {}
SUBS: Dict[str, Set[WebSocket]] = {}
_seq = itertools.count(1000)


def ok(**kw):
    return {"status": "SUCCESS", "message": "OK", "errorcode": "", **kw}


def fail(msg, code="MO9999"):
    return {"status": "FAILED", "message": msg, "errorcode": code, "data": None}


def who(req: Request) -> str | None:
    return TOKENS.get(req.headers.get("authorization", ""))


def now_s() -> str:
    return datetime.now().strftime("%d-%b-%Y %H:%M:%S")


async def push(cid: str, rec: Dict[str, Any]) -> None:
    for ws in list(SUBS.get(cid, ())):
        try:
            await ws.send_text(json.dumps(rec))
        except Exception:  # noqa: BLE001
            SUBS[cid].discard(ws)


def _base(ex, tok):
    s = SCRIPS[(ex, tok)]
    return {"exchange": ex, "symboltoken": tok, "symbol": s["sym"], "series": "EQ" if ex == "NSE" else "",
            "expirydate": NEXT_EXPIRY if ex == "NSEFO" else "", "strikeprice": s.get("strike", 0),
            "optiontype": s.get("opt", ""), "lotsize": s["lot"]}


@app.post("/rest/login/v7/authdirectapi")
async def login(req: Request):
    b = await req.json()
    if not b.get("userid") or len(b.get("password", "")) != 64:
        return fail("Invalid credentials", "MO1000")
    tok = f"auth-{b['userid']}-{random.randint(1000, 9999)}"
    TOKENS[tok] = b["userid"]
    ORDERS.setdefault(b["userid"], {})
    TRADES.setdefault(b["userid"], [])
    return ok(AuthToken=tok)


@app.post("/rest/login/v1/getaccesstoken")
async def access(req: Request):
    return ok(accesstoken="acc-" + str(random.randint(1, 10**9))) if who(req) else fail("Invalid session", "MO1004")


@app.post("/rest/login/v5/getprofile")
async def profile(req: Request):
    c = who(req)
    return ok(data={"clientcode": c, "name": f"Client {c}"}) if c else fail("Invalid session", "MO1004")


@app.post("/rest/login/v5/logout")
async def logout(req: Request):
    TOKENS.pop(req.headers.get("authorization", ""), None)
    return ok()


@app.post("/rest/book/v5/getorderbook")
async def orderbook(req: Request):
    c = who(req)
    if not c:
        return fail("Invalid session", "MO1004")
    rows = list(ORDERS[c].values())
    return ok(data=rows) if rows else fail("No data found", "MO5001")


@app.post("/rest/book/v4/gettradebook")
async def tradebook(req: Request):
    c = who(req)
    return ok(data=TRADES.get(c, [])) if c else fail("Invalid session", "MO1004")


def _positions(c: str) -> List[Dict[str, Any]]:
    agg: Dict[tuple, Dict[str, Any]] = {}
    for t in TRADES.get(c, []):
        k = (t["exchange"], t["symboltoken"], t["producttype"])
        p = agg.setdefault(k, {**_base(t["exchange"], t["symboltoken"]), "clientcode": c, "productname": t["producttype"],
                               "buyquantity": 0, "buyamount": 0.0, "sellquantity": 0, "sellamount": 0.0})
        if t["buyorsell"] == "BUY":
            p["buyquantity"] += t["tradeqty"]; p["buyamount"] += t["tradevalue"]
        else:
            p["sellquantity"] += t["tradeqty"]; p["sellamount"] += t["tradevalue"]
    for (ex, tok, _), p in agg.items():
        p["LTP"] = round(SCRIPS[(ex, tok)]["px"], 2)
        net = p["buyquantity"] - p["sellquantity"]
        p["marktomarket"] = round(p["sellamount"] - p["buyamount"] + net * p["LTP"], 2)
        p["bookedprofitloss"] = 0
    return list(agg.values())


@app.post("/rest/book/v4/getposition")
async def positions(req: Request):
    c = who(req)
    if not c:
        return fail("Invalid session", "MO1004")
    rows = _positions(c)
    return ok(data=rows) if rows else fail("No data found", "MO5001")


@app.post("/rest/report/v3/getdpholding")
async def holdings(req: Request):
    c = who(req)
    if not c:
        return fail("Invalid session", "MO1004")
    return ok(data=[
        {"clientcode": c, "scripisinno": "INE002A01018", "dpquantity": 40, "blockedquantity": 0,
         "scripname": "RELIANCE EQ", "buyavgprice": 1190.5, "nsesymboltoken": 2885, "bsescripcode": 500325},
        {"clientcode": c, "scripisinno": "INE009A01021", "dpquantity": 25, "blockedquantity": 0,
         "scripname": "INFY EQ", "buyavgprice": 1620.0, "nsesymboltoken": 1594, "bsescripcode": 500209},
        {"clientcode": c, "scripisinno": "INE752E01010", "dpquantity": 300, "blockedquantity": 0,
         "scripname": "POWERGRID EQ", "buyavgprice": 335.2, "nsesymboltoken": 14977, "bsescripcode": 532898},
    ])


@app.post("/rest/report/v3/getreportmarginsummary")
async def margin(req: Request):
    c = who(req)
    if not c:
        return fail("Invalid session", "MO1004")
    return ok(data=[{"srno": 1, "particulars": "Total Available Margin for Cash", "amount": 250000 + hash(c) % 90000}])


@app.post("/rest/report/v3/getltpdata")
async def ltp(req: Request):
    b = await req.json()
    s = SCRIPS.get((b.get("exchange"), int(b.get("scripcode", 0))))
    if not s:
        return fail("Scrip not found")
    p = int(s["px"] * 100)
    return ok(data={"exchange": b["exchange"], "scripcode": b["scripcode"], "ltp": p, "open": p, "high": p,
                    "low": p, "close": int(PREV[(b["exchange"], int(b["scripcode"]))] * 100), "volume": 0})


async def _fill_later(c: str, oid: str) -> None:
    await asyncio.sleep(0.6)
    o = ORDERS[c].get(oid)
    if not o or o["orderstatus"] != "Confirm":
        return
    px = SCRIPS[(o["exchange"], o["symboltoken"])]["px"]
    o.update(orderstatus="Traded", qtytradedtoday=o["orderqty"], totalqtytraded=o["orderqty"], totalqtyremaining=0,
             averageprice=round(px, 2), lastmodifiedtime=now_s())
    t = {**_base(o["exchange"], o["symboltoken"]), "clientid": c, "producttype": o["producttype"],
         "tradeprice": round(px, 2), "tradeqty": o["orderqty"], "tradevalue": round(px * o["orderqty"], 2),
         "buyorsell": o["buyorsell"], "orderid": o["orderid"], "tradeno": str(next(_seq)), "tradetime": now_s(),
         "uniqueorderid": oid}
    TRADES[c].append(t)
    await push(c, o)
    await push(c, t)


@app.post("/rest/trans/v2/placeorder")
async def place(req: Request):
    c = who(req)
    if not c:
        return fail("Invalid session", "MO1004")
    b = await req.json()
    key = (b["exchange"], int(b["symboltoken"]))
    if key not in SCRIPS:
        return fail("Invalid scrip")
    lot = SCRIPS[key]["lot"]
    gtd = str(b.get("goodtilldate") or "")
    if b.get("orderduration") == "GTD":
        try:
            datetime.strptime(gtd, "%d-%b-%Y")
        except ValueError:
            return fail("Invalid Good Till Date In Input Parameter", "MO1063")
    oid = f"{c}-{next(_seq)}"
    o = {**_base(*key), "clientid": c, "uniqueorderid": oid, "orderid": str(next(_seq)), "ordertype": b["ordertype"],
         "orderduration": b.get("orderduration", "DAY"), "producttype": b["producttype"], "orderstatus": "Confirm",
         "buyorsell": b["buyorsell"], "orderqty": int(b["quantityinlot"]) * lot, "totalqtyremaining": int(b["quantityinlot"]) * lot,
         "qtytradedtoday": 0, "totalqtytraded": 0, "price": b.get("price", 0), "triggerprice": b.get("triggerprice", 0),
         "averageprice": 0, "goodtilldate": gtd, "entrydatetime": now_s(), "lastmodifiedtime": now_s(), "error": "", "tag": b.get("tag", "")}
    ORDERS[c][oid] = o
    await push(c, o)
    if b["ordertype"] == "MARKET":
        asyncio.get_running_loop().create_task(_fill_later(c, oid))
    return ok(uniqueorderid=oid, message="Order placed")


@app.post("/rest/trans/v5/modifyorder")
async def modify(req: Request):
    c = who(req)
    if not c:
        return fail("Invalid session", "MO1004")
    b = await req.json()
    o = ORDERS[c].get(b.get("uniqueorderid", ""))
    if not o:
        return fail("Order not found")
    if b.get("lastmodifiedtime") != o["lastmodifiedtime"] or "qtytradedtoday" not in b:
        return fail("lastmodifiedtime / qtytradedtoday mismatch", "MO6001")
    if b.get("neworderduration") == "GTD":
        try:
            datetime.strptime(str(b.get("newgoodtilldate") or ""), "%d-%b-%Y")
        except ValueError:
            return fail("Invalid Good Till Date In Input Parameter", "MO1063")
        o["goodtilldate"] = b["newgoodtilldate"]
    o["orderduration"] = b.get("neworderduration", o["orderduration"])
    lot = o["lotsize"]
    o.update(ordertype=b["newordertype"], price=b["newprice"], triggerprice=b.get("newtriggerprice", 0),
             orderqty=int(b["newquantityinlot"]) * lot, totalqtyremaining=int(b["newquantityinlot"]) * lot,
             lastmodifiedtime=now_s())
    await push(c, o)
    if o["ordertype"] == "MARKET":
        asyncio.get_running_loop().create_task(_fill_later(c, o["uniqueorderid"]))
    return ok(uniqueorderid=o["uniqueorderid"], message="Order modified")


@app.post("/rest/trans/v2/cancelorder")
async def cancel(req: Request):
    c = who(req)
    if not c:
        return fail("Invalid session", "MO1004")
    b = await req.json()
    o = ORDERS[c].get(b.get("uniqueorderid", ""))
    if not o or o["orderstatus"] != "Confirm":
        return fail("Order cannot be cancelled")
    o.update(orderstatus="Cancel", lastmodifiedtime=now_s())
    await push(c, o)
    return ok(message="Cancel request sent")


@app.post("/_test/price")
async def set_price(req: Request):
    """Test hook: jump a scrip's price, e.g. {"exchange": "NSE", "token": 3045, "px": 820}."""
    b = await req.json()
    SCRIPS[(b["exchange"], int(b["token"]))]["px"] = float(b["px"])
    return {"ok": True}


@app.get("/ip")
async def my_ip(req: Request):
    """Stand-in for api.ipify.org: pretends the static IP is 178.94.250.59 when reached through a proxy."""
    return {"ip": "178.94.250.59" if req.headers.get("x-via-proxy") else (req.client.host if req.client else "")}


@app.get("/")
async def root():
    return PlainTextResponse("mock mofsl", status_code=404)


@app.get("/getscripmastercsv")
async def scrips(name: str):
    cols = ["exchange", "exchangename", "scripcode", "scripname", "marketlot", "scripshortname", "issuspended",
            "instrumentname", "expirydate", "strikeprice", "optiontype", "markettype", "foexposurepercent",
            "ticksize", "scripisinno", "indicesidentifier", "isbanscrip", "scripfullname", "facevalue",
            "calevel", "maxqtyperorder"]
    lines = [",".join(cols)]
    for (ex, tok), s in SCRIPS.items():
        if ex != name:
            continue
        lines.append(",".join(str(x) for x in [
            ex[0], ex, tok, s["name"], s["lot"], s["sym"], 0, s["inst"], NEXT_EXPIRY if ex == "NSEFO" else "",
            s.get("strike", 0), s.get("opt", ""), "", 0, 0.05, "", "", 0, s["name"], 1, 0, 0]))
    return PlainTextResponse("\n".join(lines))


@app.websocket("/ws")
async def trade_ws(ws: WebSocket):
    await ws.accept()
    cid = None
    try:
        while True:
            msg = json.loads(await ws.receive_text())
            if "authtoken" in msg and TOKENS.get(msg["authtoken"]) == msg.get("clientid"):
                cid = msg["clientid"]
                SUBS.setdefault(cid, set()).add(ws)
                await ws.send_text(json.dumps({"status": "SUCCESS", "message": "Login successful"}))
    except WebSocketDisconnect:
        pass
    finally:
        if cid:
            SUBS.get(cid, set()).discard(ws)


@app.websocket("/feed")
async def feed_ws(ws: WebSocket):
    await ws.accept()
    registered: Set[tuple] = set()
    logged_in = asyncio.Event()

    async def reader():
        while True:
            data = await ws.receive_bytes()
            if data[:1] == b"Q":
                logged_in.set()
            elif data[:1] == b"D":
                _, _, exch, seg, tok, add = struct.unpack("=cHcciB", data[:10])
                ex = "NSEFO" if seg == b"D" else "NSE"
                (registered.add if add else registered.discard)((ex, tok))

    def rec(ex: str, tok: int, mtype: str, body: bytes) -> bytes:
        t = int(time.time()) - EPOCH_1980
        return WIRE[ex][0].encode() + struct.pack("<ii", tok, t) + mtype.encode() + body

    task = asyncio.get_running_loop().create_task(reader())
    try:
        await logged_in.wait()
        n = 0
        while True:
            await asyncio.sleep(0.3)
            n += 1
            out = bytearray()
            for ex, tok in list(registered):
                s = SCRIPS.get((ex, tok))
                if not s:
                    continue
                s["px"] = max(0.05, s["px"] * (1 + random.gauss(0, 0.0009)))
                px = s["px"]
                out += rec(ex, tok, "A", struct.pack("<fiifi", px, random.randint(1, 500), n * 1000, px, 0))
                out += rec(ex, tok, "B", struct.pack("<fihfih", px - 0.05, 120, 3, px + 0.05, 95, 2))
                if n % 10 == 1:
                    p0 = PREV[(ex, tok)]
                    out += rec(ex, tok, "G", struct.pack("<ffffi", p0 * 1.002, px * 1.01, px * 0.99, p0, 0))
            if n % 33 == 0:
                out += b"N" + struct.pack("<ii", 0, 0) + b"1" + b"\x00" * 20  # heartbeat request
            if out:
                # split across frames at a non-30 boundary to exercise reassembly
                cut = 17 if len(out) > 40 else len(out)
                await ws.send_bytes(bytes(out[:cut]))
                if cut < len(out):
                    await ws.send_bytes(bytes(out[cut:]))
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        task.cancel()
