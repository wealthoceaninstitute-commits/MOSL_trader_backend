"""
GTT (Good Till Triggered) engine.

Motilal Oswal's OpenAPI has no GTT endpoints, so AutoTrader runs GTT itself:
  * active rules live in the `gtt_rules` table and in an in-memory index
  * their scrips are always subscribed on the market feed (UI open or not)
  * every live feed tick is checked against the rules for that scrip
  * when a trigger is crossed the rule is claimed in the DB (so it can only fire
    once), then orders go out on every chosen account in parallel
  * OCO rules: the first leg to trigger fires; the other leg is dropped

Triggers only fire on real feed ticks (never on REST snapshots) and only in
market hours, so a stale pre-open price can't set them off.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timezone
from typing import Any, Dict, List, Optional, Set
from zoneinfo import ZoneInfo

from sqlalchemy import select, update

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.client import GttRule
from app.models.user import User
from app.services import session_manager as sm
from app.services.hub import hub
from app.services.normalize import tick_key

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

# Exchange trading windows (IST, Mon–Fri). Holidays aren't modelled: an order
# fired on a holiday is rejected by the exchange and the GTT is marked failed.
_HOURS = {
    "NSE": (dtime(9, 15), dtime(15, 30)), "BSE": (dtime(9, 15), dtime(15, 30)),
    "NSEFO": (dtime(9, 15), dtime(15, 30)), "BSEFO": (dtime(9, 15), dtime(15, 30)),
    "NSECD": (dtime(9, 0), dtime(17, 0)), "MCX": (dtime(9, 0), dtime(23, 55)), "NCDEX": (dtime(9, 0), dtime(17, 0)),
}


def market_open(exchange: str, now: Optional[datetime] = None) -> bool:
    if settings.GTT_IGNORE_MARKET_HOURS:
        return True
    now = (now or datetime.now(timezone.utc)).astimezone(IST)
    if now.weekday() >= 5:
        return False
    start, end = _HOURS.get(exchange.upper(), (dtime(9, 15), dtime(15, 30)))
    return start <= now.time() <= end


def crossed(direction: str, trigger: float, ltp: float) -> bool:
    return ltp >= trigger if direction == "above" else ltp <= trigger


@dataclass
class _Leg:
    no: int
    trigger: float
    direction: str


@dataclass
class _Rule:
    id: int
    user_id: int
    key: str
    exchange: str
    legs: List[_Leg]


class GttEngine:
    def __init__(self) -> None:
        self.by_key: Dict[str, Dict[int, _Rule]] = {}
        self.firing: Set[int] = set()
        self.suppressed: Set[int] = set()     # owner blocked; re-checked on reload

    # ── index ──
    def _index(self, r: GttRule) -> None:
        legs = [_Leg(1, r.trigger1, r.dir1)]
        if r.kind == "oco" and r.trigger2 is not None and r.dir2:
            legs.append(_Leg(2, r.trigger2, r.dir2))
        key = tick_key(r.exchange, r.token)
        self.by_key.setdefault(key, {})[r.id] = _Rule(r.id, r.user_id, key, r.exchange, legs)

    def _unindex(self, rule_id: int) -> None:
        for key in list(self.by_key):
            self.by_key[key].pop(rule_id, None)
            if not self.by_key[key]:
                del self.by_key[key]

    def _publish_keys(self) -> None:
        by_user: Dict[int, Set[str]] = {}
        for key, rules in self.by_key.items():
            for r in rules.values():
                by_user.setdefault(r.user_id, set()).add(key)
        hub.set_gtt_keys(by_user)

    def upsert(self, r: GttRule) -> None:
        self._unindex(r.id)
        self.suppressed.discard(r.id)
        if r.status == "active":
            self._index(r)
        self._publish_keys()

    def remove(self, rule_id: int) -> None:
        self._unindex(rule_id)
        self._publish_keys()

    async def reload(self) -> None:
        async with AsyncSessionLocal() as db:
            rows = (await db.execute(select(GttRule).where(GttRule.status == "active"))).scalars().all()
            # 'triggering' left over from a crash mid-fire: don't re-fire, flag for review
            stuck = (await db.execute(select(GttRule).where(GttRule.status == "triggering"))).scalars().all()
            for r in stuck:
                r.status = "failed"
                r.note = "Server restarted while this GTT was firing. Check the order book before re-creating it."
            await db.commit()
        self.by_key.clear()
        self.suppressed.clear()
        for r in rows:
            self._index(r)
        self._publish_keys()
        logger.info("GTT: %d active rules on %d scrips", len(rows), len(self.by_key))

    # ── trigger check (called on every live feed tick) ──
    def on_tick(self, key: str, tick: Dict[str, Any]) -> None:
        rules = self.by_key.get(key)
        if not rules:
            return
        ltp = tick.get("l")
        if not ltp:
            return
        for r in list(rules.values()):
            if r.id in self.firing or r.id in self.suppressed or not market_open(r.exchange):
                continue
            for leg in r.legs:
                if crossed(leg.direction, leg.trigger, ltp):
                    self.firing.add(r.id)
                    asyncio.get_running_loop().create_task(self._fire(r.id, leg.no, float(ltp)))
                    break

    async def _fire(self, rule_id: int, leg_no: int, ltp: float) -> None:
        try:
            # 1. claim it: only one tick can move active → triggering
            async with AsyncSessionLocal() as db:
                res = await db.execute(update(GttRule).where(GttRule.id == rule_id, GttRule.status == "active")
                                       .values(status="triggering"))
                await db.commit()
                if res.rowcount != 1:
                    self.remove(rule_id)
                    return
                r = await db.get(GttRule, rule_id)
                owner = await db.get(User, r.user_id)
            if owner is None or owner.block_reason():
                async with AsyncSessionLocal() as db:
                    await db.execute(update(GttRule).where(GttRule.id == rule_id).values(status="active"))
                    await db.commit()
                self.suppressed.add(rule_id)
                logger.info("GTT %s: owner blocked, not firing", rule_id)
                return
            self.remove(rule_id)

            # 2. place on every account
            otype = r.order_type1 if leg_no == 1 else (r.order_type2 or "LIMIT")
            price = r.price1 if leg_no == 1 else (r.price2 or 0.0)
            accounts = json.loads(r.accounts_json or "[]")

            async def one(a: Dict[str, Any]) -> Dict[str, Any]:
                cid, lots = int(a["client_id"]), int(a["lots"])
                sess = sm.get(r.user_id, cid)
                out = {"client_id": cid, "client_name": sess.name if sess else str(cid), "lots": lots}
                if not sess:
                    return {**out, "status": "FAILED", "message": "Account not logged in when the GTT triggered"}
                order = {"exchange": r.exchange, "symboltoken": r.token, "buyorsell": r.side, "ordertype": otype,
                         "producttype": r.product, "orderduration": "DAY", "price": 0 if otype == "MARKET" else price,
                         "quantityinlot": lots, "amoorder": "N", "tag": f"GTT{r.id}"}
                try:
                    resp = await sm.run(sess, lambda s: s.place_order(order))
                    sm.schedule(sess, "orders", 1.0)
                    return {**out, "status": "SUCCESS", "order_id": resp.get("uniqueorderid") or ""}
                except Exception as exc:  # noqa: BLE001
                    return {**out, "status": "FAILED", "message": str(exc)}

            results = list(await asyncio.gather(*(one(a) for a in accounts)))
            ok = sum(x["status"] == "SUCCESS" for x in results)
            status = "triggered" if ok == len(results) else "partial" if ok else "failed"

            # 3. record + tell the owner
            async with AsyncSessionLocal() as db:
                row = await db.get(GttRule, rule_id)
                row.status = status
                row.triggered_at = datetime.now(timezone.utc)
                row.triggered_leg = leg_no
                row.trigger_ltp = ltp
                row.results_json = json.dumps(results)
                await db.commit()
                await db.refresh(row)
                payload = await rule_out(db, row)
            hub.emit(r.user_id, {"type": "gtt", "rule": payload, "fired": True})
            logger.info("GTT %s fired leg %s at %s: %s/%s placed", rule_id, leg_no, ltp, ok, len(results))
        except Exception:  # noqa: BLE001
            logger.exception("GTT %s fire failed", rule_id)
        finally:
            self.firing.discard(rule_id)

    async def expire_old(self) -> None:
        async with AsyncSessionLocal() as db:
            rows = (await db.execute(select(GttRule).where(GttRule.status == "active",
                                                           GttRule.expires_on < date.today()))).scalars().all()
            for r in rows:
                r.status = "expired"
            await db.commit()
        for r in rows:
            self.remove(r.id)
            hub.emit(r.user_id, {"type": "gtt", "rule": {"id": r.id, "status": "expired"}, "fired": False})


engine = GttEngine()


async def rule_out(db, r: GttRule) -> Dict[str, Any]:
    from app.models.client import MofslClient

    accounts = json.loads(r.accounts_json or "[]")
    names = {}
    ids = [int(a["client_id"]) for a in accounts]
    if ids:
        for c in (await db.execute(select(MofslClient).where(MofslClient.id.in_(ids)))).scalars().all():
            names[c.id] = c.name

    def leg(no: int) -> Optional[Dict[str, Any]]:
        if no == 2 and r.kind != "oco":
            return None
        t, d, ot, p = ((r.trigger1, r.dir1, r.order_type1, r.price1) if no == 1
                       else (r.trigger2, r.dir2, r.order_type2, r.price2))
        return {"trigger": t, "dir": d, "order_type": ot, "price": p}

    def utc(v):
        return v.replace(tzinfo=timezone.utc) if isinstance(v, datetime) and v.tzinfo is None else v

    return {
        "id": r.id, "exchange": r.exchange, "token": r.token, "key": tick_key(r.exchange, r.token), "symbol": r.symbol,
        "lot_size": r.lot_size, "side": r.side, "product": r.product, "kind": r.kind,
        "accounts": [{"client_id": int(a["client_id"]), "lots": int(a["lots"]),
                      "name": names.get(int(a["client_id"]), f"#{a['client_id']}")} for a in accounts],
        "leg1": leg(1), "leg2": leg(2), "ltp_at_create": r.ltp_at_create, "status": r.status,
        "expires_on": r.expires_on.isoformat() if r.expires_on else None, "created_at": utc(r.created_at),
        "triggered_at": utc(r.triggered_at), "triggered_leg": r.triggered_leg, "trigger_ltp": r.trigger_ltp,
        "results": json.loads(r.results_json) if r.results_json else None, "note": r.note,
    }
