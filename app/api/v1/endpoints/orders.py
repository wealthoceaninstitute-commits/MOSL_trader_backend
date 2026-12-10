import asyncio
import logging
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Query

from app.core.security import get_current_user
from app.models.user import User
from app.schemas.order import BatchCancelRequest, ModifyRequest, PlaceOrderRequest
from app.services import session_manager as sm
from app.services.hub import hub

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/orders", tags=["orders"])

BUCKETS = ("pending", "traded", "rejected", "cancelled", "others")


def _after_action(sess: sm.Session) -> None:
    """If the push stream is down, pull the order book once so the UI still updates."""
    st = hub.clients.get(sess.client_db_id)
    if not st or st.stream != "live":
        sm.schedule(sess, "orders", 1.2)


@router.get("")
async def list_orders(user: User = Depends(get_current_user)) -> Dict[str, List[Dict[str, Any]]]:
    """Served from the live cache (instant). Shape: {pending, traded, rejected, cancelled, others}."""
    out: Dict[str, List[Dict[str, Any]]] = {b: [] for b in BUCKETS}
    for c in hub.user_clients(user.id):
        for o in c.orders.values():
            out[o["bucket"]].append(o)
    for b in out.values():
        b.sort(key=lambda o: o.get("last_modified") or o.get("placed_at") or "", reverse=True)
    return out


@router.post("/refresh")
async def refresh(user: User = Depends(get_current_user)):
    await sm.sync_user(user.id, holdings=False)
    return {"status": "ok"}


@router.post("/place")
async def place_order(payload: PlaceOrderRequest, user: User = Depends(get_current_user)):
    base = payload.model_dump(exclude={"legs"})
    if base["ordertype"] == "MARKET":
        base["price"] = 0.0
    if base["ordertype"] == "STOPLOSS" and base["triggerprice"] <= 0:
        raise HTTPException(status_code=422, detail="Trigger price is required for STOPLOSS orders")
    if base["ordertype"] in ("LIMIT", "STOPLOSS") and base["price"] <= 0:
        raise HTTPException(status_code=422, detail="Price is required for LIMIT / STOPLOSS orders")

    async def one(leg) -> Dict[str, Any]:
        sess = sm.get(user.id, leg.client_id)
        if not sess:
            return {"client_id": leg.client_id, "status": "FAILED", "message": "Account not logged in"}
        order = {**base, "quantityinlot": leg.quantityinlot}
        try:
            resp = await sm.run(sess, lambda s: s.place_order(order))
            _after_action(sess)
            return {"client_id": leg.client_id, "client_name": sess.name, "status": "SUCCESS",
                    "order_id": resp.get("uniqueorderid") or "", "message": resp.get("message") or "Order placed"}
        except Exception as exc:  # noqa: BLE001
            logger.warning("place failed for %s: %s", sess.client_code, exc)
            return {"client_id": leg.client_id, "client_name": sess.name, "status": "FAILED", "message": str(exc)}

    results = list(await asyncio.gather(*(one(l) for l in payload.legs)))
    ok = sum(r["status"] == "SUCCESS" for r in results)
    return {"results": results, "placed": ok, "failed": len(results) - ok}


def _lots(o: Dict[str, Any]) -> int:
    qty, lot = int(o.get("qty") or 0), int(o.get("lot_size") or 1)
    return qty // lot if lot > 1 and qty % lot == 0 else qty


@router.post("/modify")
async def modify_orders(payload: ModifyRequest, user: User = Depends(get_current_user)):
    async def one(item) -> Dict[str, Any]:
        sess = sm.get(user.id, item.client_id)
        if not sess:
            return {"order_id": item.order_id, "status": "FAILED", "message": "Account not logged in"}
        st = hub.clients.get(item.client_id)
        key = f"{item.client_id}:{item.order_id}"
        o = st.orders.get(key) if st else None
        if o is None:
            await sm.refresh_orders(sess)
            o = hub.clients[item.client_id].orders.get(key)
        if o is None:
            return {"order_id": item.order_id, "status": "FAILED", "message": "Order not found in order book"}
        otype = item.ordertype or o["order_type"] or "LIMIT"
        body = {
            "uniqueorderid": item.order_id,
            "newordertype": otype,
            "neworderduration": (duration := item.orderduration or o["duration"] or "DAY"),
            "newprice": 0.0 if otype == "MARKET" else float(item.price if item.price is not None else o["price"]),
            "newtriggerprice": (float(item.triggerprice if item.triggerprice is not None else o["trigger_price"])
                                if otype == "STOPLOSS" else 0.0),
            "newquantityinlot": int(item.quantityinlot or _lots(o)),
            "newdisclosedquantity": 0,
            # GTD orders must keep (or change) their date, otherwise MOFSL rejects the modify
            "newgoodtilldate": (item.goodtilldate or o.get("good_till") or "") if duration == "GTD" else "",
            "lastmodifiedtime": o["last_modified"],
            "qtytradedtoday": int(o["qty_traded_today"]),
        }
        try:
            resp = await sm.run(sess, lambda s: s.modify_order(body))
            _after_action(sess)
            return {"order_id": item.order_id, "status": "SUCCESS", "message": resp.get("message") or "Modified"}
        except Exception as exc:  # noqa: BLE001
            return {"order_id": item.order_id, "status": "FAILED", "message": str(exc)}

    results = list(await asyncio.gather(*(one(i) for i in payload.items)))
    return {"results": results}


@router.post("/cancel")
async def cancel_orders(payload: BatchCancelRequest, user: User = Depends(get_current_user)):
    async def one(item) -> Dict[str, Any]:
        sess = sm.get(user.id, item.client_id)
        if not sess:
            return {"order_id": item.order_id, "status": "FAILED", "message": "Account not logged in"}
        try:
            resp = await sm.run(sess, lambda s: s.cancel_order(item.order_id))
            _after_action(sess)
            return {"order_id": item.order_id, "status": "SUCCESS", "message": resp.get("message") or "Cancel sent"}
        except Exception as exc:  # noqa: BLE001
            return {"order_id": item.order_id, "status": "FAILED", "message": str(exc)}

    results = list(await asyncio.gather(*(one(i) for i in payload.orders)))
    return {"results": results}


@router.get("/trades")
async def trade_book(client_id: int = Query(...), user: User = Depends(get_current_user)):
    sess = sm.get(user.id, client_id)
    if not sess:
        raise HTTPException(status_code=400, detail="Account not logged in")
    try:
        return {"trades": await sm.run(sess, lambda s: s.trade_book())}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=str(exc))
