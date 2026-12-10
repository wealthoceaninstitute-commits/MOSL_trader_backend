import json
from datetime import date, timedelta
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.security import get_current_user
from app.models.client import GttRule, MofslClient
from app.models.user import User
from app.services import session_manager as sm
from app.services.gtt import engine, rule_out
from app.services.hub import hub
from app.services.normalize import tick_key

router = APIRouter(prefix="/gtt", tags=["gtt"])

OType = Literal["LIMIT", "MARKET"]


class GttAccount(BaseModel):
    client_id: int
    lots: int = Field(..., gt=0)


class GttLeg(BaseModel):
    trigger: float = Field(..., gt=0)
    order_type: OType = "LIMIT"
    price: float = 0.0

    @model_validator(mode="after")
    def _price(self):
        if self.order_type == "LIMIT" and self.price <= 0:
            raise ValueError("Enter a limit price for each trigger, or choose Market")
        if self.order_type == "MARKET":
            self.price = 0.0
        return self


class GttIn(BaseModel):
    exchange: str
    token: int
    symbol: str
    lot_size: int = 1
    side: Literal["BUY", "SELL"]
    product: Literal["NORMAL", "DELIVERY", "VALUEPLUS", "SELLFROMDP", "BTST", "MTF"]
    kind: Literal["single", "oco"] = "single"
    accounts: List[GttAccount] = Field(..., min_length=1)
    leg1: GttLeg
    leg2: Optional[GttLeg] = None
    expires_on: Optional[date] = None

    @model_validator(mode="after")
    def _oco(self):
        if self.kind == "oco" and self.leg2 is None:
            raise ValueError("An OCO GTT needs two triggers")
        if self.kind == "single":
            self.leg2 = None
        return self


class GttPatch(BaseModel):
    leg1: Optional[GttLeg] = None
    leg2: Optional[GttLeg] = None
    accounts: Optional[List[GttAccount]] = None
    expires_on: Optional[date] = None


async def _ltp(user_id: int, exchange: str, token: int) -> float:
    key = tick_key(exchange, token)
    if not (hub.ticks.get(key) or {}).get("l"):
        sessions = sm.user_sessions(user_id) or sm.all_sessions()
        if sessions:
            await sm.seed_ltp(sessions[0], {(exchange.upper(), int(token))})
    ltp = (hub.ticks.get(key) or {}).get("l")
    if not ltp:
        raise HTTPException(status_code=400, detail="Couldn't get the current price. Log in at least one account and try again.")
    return float(ltp)


def _direction(trigger: float, ltp: float, label: str) -> str:
    if abs(trigger - ltp) < 1e-9:
        raise HTTPException(status_code=422, detail=f"{label} trigger equals the current price ({ltp}). Set it above or below.")
    return "above" if trigger > ltp else "below"


def _apply_legs(r: GttRule, leg1: GttLeg, leg2: Optional[GttLeg], ltp: float) -> None:
    r.trigger1, r.order_type1, r.price1 = leg1.trigger, leg1.order_type, leg1.price
    r.dir1 = _direction(leg1.trigger, ltp, "First" if leg2 else "The")
    if r.kind == "oco":
        if leg2 is None:
            raise HTTPException(status_code=422, detail="An OCO GTT needs two triggers")
        r.trigger2, r.order_type2, r.price2 = leg2.trigger, leg2.order_type, leg2.price
        r.dir2 = _direction(leg2.trigger, ltp, "Second")
        if r.dir1 == r.dir2:
            raise HTTPException(status_code=422, detail=f"For OCO, put one trigger below the current price ({ltp}) "
                                                        "and one above it, e.g. stop-loss below and target above.")
    else:
        r.trigger2 = r.order_type2 = r.price2 = r.dir2 = None
    r.ltp_at_create = ltp


async def _check_accounts(db: AsyncSession, user_id: int, accounts: List[GttAccount]) -> str:
    ids = {a.client_id for a in accounts}
    mine = set((await db.execute(select(MofslClient.id).where(MofslClient.user_id == user_id,
                                                              MofslClient.id.in_(ids)))).scalars().all())
    if ids - mine:
        raise HTTPException(status_code=422, detail="Unknown account in this GTT")
    merged = {}
    for a in accounts:
        merged[a.client_id] = a.lots
    return json.dumps([{"client_id": k, "lots": v} for k, v in merged.items()])


async def _get(db: AsyncSession, rule_id: int, user_id: int) -> GttRule:
    r = (await db.execute(select(GttRule).where(GttRule.id == rule_id, GttRule.user_id == user_id))).scalar_one_or_none()
    if not r:
        raise HTTPException(status_code=404, detail="GTT not found")
    return r


@router.get("")
async def list_gtt(state: Literal["active", "all"] = Query("all"), user: User = Depends(get_current_user),
                   db: AsyncSession = Depends(get_db)):
    q = select(GttRule).where(GttRule.user_id == user.id)
    if state == "active":
        q = q.where(GttRule.status == "active")
    rows = (await db.execute(q.order_by(GttRule.created_at.desc()).limit(300))).scalars().all()
    return [await rule_out(db, r) for r in rows]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_gtt(body: GttIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    ltp = await _ltp(user.id, body.exchange, body.token)
    expires = body.expires_on or date.today() + timedelta(days=settings.GTT_DEFAULT_DAYS)
    if expires < date.today():
        raise HTTPException(status_code=422, detail="Expiry date is in the past")
    r = GttRule(user_id=user.id, exchange=body.exchange.upper(), token=body.token, symbol=body.symbol[:120],
                lot_size=max(body.lot_size, 1), side=body.side, product=body.product, kind=body.kind,
                accounts_json=await _check_accounts(db, user.id, body.accounts), expires_on=expires, status="active")
    _apply_legs(r, body.leg1, body.leg2, ltp)
    db.add(r)
    await db.commit()
    await db.refresh(r)
    engine.upsert(r)
    return await rule_out(db, r)


@router.patch("/{rule_id}")
async def edit_gtt(rule_id: int, body: GttPatch, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    r = await _get(db, rule_id, user.id)
    if r.status != "active":
        raise HTTPException(status_code=400, detail=f"This GTT is {r.status} and can't be changed")
    if body.leg1 or body.leg2:
        ltp = await _ltp(user.id, r.exchange, r.token)
        leg1 = body.leg1 or GttLeg(trigger=r.trigger1, order_type=r.order_type1, price=r.price1 or 0)
        leg2 = body.leg2 or (GttLeg(trigger=r.trigger2, order_type=r.order_type2 or "LIMIT", price=r.price2 or 0)
                             if r.kind == "oco" else None)
        _apply_legs(r, leg1, leg2, ltp)
    if body.accounts:
        r.accounts_json = await _check_accounts(db, user.id, body.accounts)
    if body.expires_on:
        if body.expires_on < date.today():
            raise HTTPException(status_code=422, detail="Expiry date is in the past")
        r.expires_on = body.expires_on
    await db.commit()
    await db.refresh(r)
    engine.upsert(r)
    return await rule_out(db, r)


@router.delete("/{rule_id}")
async def cancel_gtt(rule_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    r = await _get(db, rule_id, user.id)
    if r.status != "active":
        raise HTTPException(status_code=400, detail=f"This GTT is already {r.status}")
    r.status = "cancelled"
    await db.commit()
    engine.remove(r.id)
    await db.refresh(r)
    return await rule_out(db, r)
