"""
Turn raw MOFSL records into the compact shapes the UI uses.
Field names follow the MOFSL OpenAPI documentation (order book v5,
position v4, DP holding v3, order/trade status WebSocket).
"""

from __future__ import annotations

from typing import Any, Dict, Optional


def num(v: Any, default: float = 0.0) -> float:
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def tick_key(exchange: str, token: Any) -> str:
    return f"{str(exchange).upper()}:{int(num(token))}"


def display_symbol(symbol: str, series: Any = "", expiry: Any = "", strike: Any = "", opt: Any = "") -> str:
    symbol = (symbol or "").strip()
    expiry = str(expiry or "").strip()
    strike_f = num(strike)
    opt = str(opt or "").strip().upper()
    if expiry and expiry not in ("0", "None"):
        parts = [symbol, expiry.split(" ")[0]]
        if strike_f > 0:
            parts.append(f"{strike_f:g}")
        if opt in ("CE", "PE"):
            parts.append(opt)
        return " ".join(parts)
    s = str(series or "").strip()
    return f"{symbol} {s}".strip() if s and s not in ("EQ",) else symbol


# ──────────────────────────────── orders ────────────────────────────────

def order_bucket(status: str) -> str:
    s = (status or "").strip().upper()
    if not s:
        return "others"
    if "REJECT" in s or s in ("ERROR", "INVALID"):
        return "rejected"
    if "CANCEL" in s and "PENDING" not in s:
        return "cancelled"
    if s in ("TRADED", "COMPLETE", "FILLED", "FULLY EXECUTED", "EXECUTED"):
        return "traded"
    if "PARTIAL" in s:
        return "pending"  # still working
    if any(x in s for x in ("OPEN", "PENDING", "CONFIRM", "SENT", "PLACED", "NEW", "TRIGGER", "RECEIVED", "MODIF", "AMO")):
        return "pending"
    if "TRADE" in s:
        return "traded"
    return "others"


def normalize_order(raw: Dict[str, Any], client_db_id: int, client_name: str) -> Optional[Dict[str, Any]]:
    oid = str(raw.get("uniqueorderid") or raw.get("orderid") or "").strip()
    if not oid:
        return None
    status = str(raw.get("orderstatus") or raw.get("status") or "")
    lot = int(num(raw.get("lotsize"), 1)) or 1
    qty = int(num(raw.get("orderqty")))
    filled = int(num(raw.get("totalqtytraded") or raw.get("qtytradedtoday")))
    return {
        "key": f"{client_db_id}:{oid}",
        "order_id": oid,
        "exch_order_id": str(raw.get("orderid") or ""),
        "client_id": client_db_id,
        "client_name": client_name,
        "exchange": str(raw.get("exchange") or ""),
        "token": int(num(raw.get("symboltoken"))),
        "symbol": display_symbol(raw.get("symbol") or "", raw.get("series"), raw.get("expirydate"),
                                 raw.get("strikeprice"), raw.get("optiontype")),
        "side": str(raw.get("buyorsell") or "").upper(),
        "order_type": str(raw.get("ordertype") or "").upper(),
        "product": str(raw.get("producttype") or "").upper(),
        "duration": str(raw.get("orderduration") or "DAY").upper(),
        "good_till": str(raw.get("goodtilldate") or "").strip(),
        "qty": qty,
        "filled": filled,
        "remaining": int(num(raw.get("totalqtyremaining"), max(qty - filled, 0))),
        "lot_size": lot,
        "price": num(raw.get("price")),
        "trigger_price": num(raw.get("triggerprice")),
        "avg_price": num(raw.get("averageprice")),
        "status": status,
        "bucket": order_bucket(status),
        "error": str(raw.get("error") or ""),
        "placed_at": str(raw.get("entrydatetime") or raw.get("recordinserttime") or ""),
        "last_modified": str(raw.get("lastmodifiedtime") or ""),
        "qty_traded_today": int(num(raw.get("qtytradedtoday"))),
        "tag": str(raw.get("tag") or ""),
    }


# ─────────────────────────────── positions ───────────────────────────────

def normalize_position(raw: Dict[str, Any], client_db_id: int, client_name: str) -> Optional[Dict[str, Any]]:
    exchange = str(raw.get("exchange") or "").upper()
    token = int(num(raw.get("symboltoken")))
    if not exchange or not token:
        return None
    product = str(raw.get("productname") or raw.get("producttype") or "").upper()
    buy_qty = num(raw.get("buyquantity"))
    sell_qty = num(raw.get("sellquantity"))
    buy_amt = num(raw.get("buyamount"))
    sell_amt = num(raw.get("sellamount"))
    net = int(buy_qty - sell_qty)
    return {
        "key": f"{client_db_id}:{exchange}:{token}:{product}",
        "client_id": client_db_id,
        "client_name": client_name,
        "exchange": exchange,
        "token": token,
        "tick": tick_key(exchange, token),
        "symbol": display_symbol(raw.get("symbol") or "", raw.get("series"), raw.get("expirydate"),
                                 raw.get("strikeprice"), raw.get("optiontype")),
        "product": product,
        "net_qty": net,
        "buy_qty": int(buy_qty),
        "sell_qty": int(sell_qty),
        "buy_amount": round(buy_amt, 2),
        "sell_amount": round(sell_amt, 2),
        "buy_avg": round(buy_amt / buy_qty, 2) if buy_qty else 0.0,
        "sell_avg": round(sell_amt / sell_qty, 2) if sell_qty else 0.0,
        "ltp": num(raw.get("LTP") or raw.get("ltp")),
        "booked": num(raw.get("bookedprofitloss") or raw.get("actualbookedprofitloss")),
        "mtm": num(raw.get("marktomarket") or raw.get("actualmarktomarket")),
    }


# ──────────────────────────────── holdings ────────────────────────────────

def normalize_holding(raw: Dict[str, Any], client_db_id: int, client_name: str) -> Optional[Dict[str, Any]]:
    qty = int(num(raw.get("dpquantity") or raw.get("holdingqty") or raw.get("quantity")))
    isin = str(raw.get("scripisinno") or "").strip()
    name = str(raw.get("scripname") or raw.get("symbol") or "").strip()
    if not (isin or name):
        return None
    nse = int(num(raw.get("nsesymboltoken")))
    bse = int(num(raw.get("bsescripcode")))
    exchange, token = ("NSE", nse) if nse else ("BSE", bse)
    return {
        "key": f"{client_db_id}:{isin or name}",
        "client_id": client_db_id,
        "client_name": client_name,
        "symbol": name.replace(" EQ", "").strip() or name,
        "isin": isin,
        "exchange": exchange,
        "token": token,
        "tick": tick_key(exchange, token) if token else "",
        "qty": qty,
        "blocked": int(num(raw.get("blockedquantity"))),
        "avg_price": num(raw.get("buyavgprice") or raw.get("avgcostprice")),
    }


def available_margin(rows: list) -> Optional[float]:
    for item in rows or []:
        label = str(item.get("particulars") or "").strip().lower()
        if label == "total available margin for cash" or ("available" in label and "margin" in label and "total" in label):
            return num(item.get("amount"))
    return None
