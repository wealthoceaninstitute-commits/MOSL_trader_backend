"""
Copy trading.

Trigger: a fill on the master account, pushed by the master's order-status
stream (so it fires for trades placed anywhere: this app, MO app, web).
Action: a MARKET order on every logged-in child of each enabled setup,
same exchange / scrip / side / product, quantity = floor(master lots × multiplier).
A child whose computed quantity rounds to 0 lots is skipped (never rounded up).

Each fill is copied once per setup (deduplicated on master tradeno).
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections import deque
from datetime import datetime, timezone
from typing import Any, Deque, Dict, Set, Tuple

from sqlalchemy import select

from app.core.database import AsyncSessionLocal
from app.models.client import CopySetup, CopySetupChild, CopyTradeLog, MofslClient
from app.services import session_manager as sm
from app.services.hub import hub
from app.services.normalize import display_symbol, num

logger = logging.getLogger(__name__)

_seen: Set[Tuple[int, str]] = set()
_seen_order: Deque[Tuple[int, str]] = deque(maxlen=20000)


def _mark(key: Tuple[int, str]) -> bool:
    if key in _seen:
        return False
    if len(_seen_order) == _seen_order.maxlen:
        _seen.discard(_seen_order[0])
    _seen.add(key)
    _seen_order.append(key)
    return True


async def on_master_trade(master: sm.Session, trade: Dict[str, Any]) -> None:
    tradeno = str(trade.get("tradeno") or "")
    if not tradeno:
        return

    async with AsyncSessionLocal() as db:
        setups = (await db.execute(
            select(CopySetup).where(CopySetup.master_client_id == master.client_db_id,
                                    CopySetup.enabled == True)  # noqa: E712
        )).scalars().all()
        if not setups:
            return
        children_by_setup: Dict[int, list] = {}
        for s in setups:
            children_by_setup[s.id] = (await db.execute(
                select(CopySetupChild).where(CopySetupChild.setup_id == s.id)
            )).scalars().all()

    exchange = str(trade.get("exchange") or "").upper()
    token = int(num(trade.get("symboltoken")))
    side = str(trade.get("buyorsell") or "").upper()
    product = str(trade.get("producttype") or "").upper()
    lot = max(int(num(trade.get("lotsize"), 1)), 1)
    qty_units = int(num(trade.get("tradeqty")))
    master_lots = qty_units / lot
    symbol = display_symbol(trade.get("symbol") or "", trade.get("series"), trade.get("expirydate"),
                            trade.get("strikeprice"), trade.get("optiontype"))
    if not (exchange and token and side in ("BUY", "SELL") and master_lots > 0):
        logger.warning("copy: unusable trade record %s", trade)
        return

    for setup in setups:
        if not _mark((setup.id, tradeno)):
            continue
        children = children_by_setup.get(setup.id, [])

        async def place(child: CopySetupChild) -> Dict[str, Any]:
            if child.client_id == master.client_db_id:
                return {}
            sess = sm.get_by_id(child.client_id)
            lots = math.floor(master_lots * (child.multiplier or 1) + 1e-9)
            result: Dict[str, Any] = {"client_id": child.client_id, "lots": lots}
            if sess is None:
                result.update(status="FAILED", message="Child account not logged in")
            elif lots <= 0:
                result.update(status="SKIPPED", message="Quantity rounds to 0 lots")
            else:
                order = {"exchange": exchange, "symboltoken": token, "buyorsell": side, "ordertype": "MARKET",
                         "producttype": product or "NORMAL", "orderduration": "DAY", "price": 0,
                         "quantityinlot": lots, "amoorder": "N", "tag": f"COPY{setup.id}"}
                try:
                    resp = await sm.run(sess, lambda s: s.place_order(order))
                    result.update(status="SUCCESS", order_id=(resp.get("uniqueorderid") or ""))
                    sm.schedule(sess, "orders", 1.0)
                except Exception as exc:  # noqa: BLE001
                    result.update(status="FAILED", message=str(exc))
            result["client_name"] = sess.name if sess else str(child.client_id)
            return result

        results = [r for r in await asyncio.gather(*(place(c) for c in children)) if r]
        await _log(master, setup, symbol, side, results, qty_units, trade)
        hub.emit(master.user_id, {
            "type": "copy_event", "setup_id": setup.id, "setup": setup.name, "master": master.name,
            "symbol": symbol, "side": side, "master_lots": master_lots, "results": results,
        })


async def _log(master, setup, symbol, side, results, qty_units, trade) -> None:
    async with AsyncSessionLocal() as db:
        for r in results:
            db.add(CopyTradeLog(
                user_id=master.user_id, source_client_id=master.client_db_id, target_client_id=r["client_id"],
                symbol=symbol[:100], action=side, order_type="MARKET", qty=r.get("lots"),
                price=num(trade.get("tradeprice")), status=r.get("status", "FAILED"),
                error=r.get("message"), created_at=datetime.now(timezone.utc),
            ))
        await db.commit()


async def validate_setup_clients(db, user_id: int, ids) -> None:
    rows = (await db.execute(select(MofslClient.id).where(MofslClient.user_id == user_id,
                                                           MofslClient.id.in_(list(ids))))).scalars().all()
    missing = set(ids) - set(rows)
    if missing:
        raise ValueError(f"Unknown accounts: {sorted(missing)}")
