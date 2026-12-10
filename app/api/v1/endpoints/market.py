from typing import Any, Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_user
from app.models.client import Symbol, WatchItem
from app.models.user import User
from app.services import scrip_master
from app.services import session_manager as sm
from app.services.hub import hub
from app.services.normalize import tick_key

router = APIRouter(prefix="/market", tags=["market"])


@router.get("/search")
async def search(q: str = Query(..., min_length=1), exchange: Optional[str] = None,
                 limit: int = Query(25, ge=1, le=50), user: User = Depends(get_current_user)) -> List[Dict[str, Any]]:
    return await scrip_master.search(q, exchange, limit)


# Back-compat with the old frontend path
@router.get("/symbols/search")
async def search_legacy(q: str = Query(..., min_length=1), exchange: Optional[str] = None,
                        user: User = Depends(get_current_user)):
    return await scrip_master.search(q, exchange)


@router.get("/quote")
async def quote(exchange: str, token: int, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    """Latest known price: from the live feed cache, else one REST call."""
    key = tick_key(exchange, token)
    if key in hub.ticks and hub.ticks[key].get("l"):
        return {"key": key, **hub.ticks_for([key])[key]}
    sessions = sm.user_sessions(user.id)
    if not sessions:
        raise HTTPException(status_code=400, detail="Log in at least one account to fetch prices")
    await sm.seed_ltp(sessions[0], {(exchange.upper(), token)})
    if key not in hub.ticks:
        raise HTTPException(status_code=404, detail="No price available")
    return {"key": key, **hub.ticks_for([key])[key]}


@router.get("/scrips/status")
async def scrips_status(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    rows = (await db.execute(select(Symbol.exchange, func.count()).group_by(Symbol.exchange))).all()
    return {ex: n for ex, n in rows}


@router.post("/scrips/refresh")
async def scrips_refresh(bg: BackgroundTasks, user: User = Depends(get_current_user)):
    bg.add_task(scrip_master.refresh_all, True)
    return {"status": "started"}


# ─────────────────────────── watchlist ───────────────────────────

class WatchIn(BaseModel):
    exchange: str
    token: int
    symbol: str
    lot_size: int = 1


async def _watch_rows(db: AsyncSession, user_id: int) -> List[WatchItem]:
    return (await db.execute(select(WatchItem).where(WatchItem.user_id == user_id)
                             .order_by(WatchItem.position, WatchItem.symbol))).scalars().all()


def _watch_out(rows: List[WatchItem]) -> List[Dict[str, Any]]:
    return [{"exchange": w.exchange, "token": w.token, "symbol": w.symbol, "lot_size": w.lot_size,
             "key": tick_key(w.exchange, w.token)} for w in rows]


async def load_watch_into_hub(db: AsyncSession, user_id: int) -> List[Dict[str, Any]]:
    items = _watch_out(await _watch_rows(db, user_id))
    hub.set_watchlist(user_id, [i["key"] for i in items])
    return items


@router.get("/watchlist")
async def get_watchlist(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return await load_watch_into_hub(db, user.id)


@router.post("/watchlist")
async def add_watch(item: WatchIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    ex = item.exchange.upper()
    existing = await db.get(WatchItem, {"user_id": user.id, "exchange": ex, "token": item.token})
    if not existing:
        count = len(await _watch_rows(db, user.id))
        if count >= 50:
            raise HTTPException(status_code=400, detail="Watchlist is limited to 50 symbols")
        db.add(WatchItem(user_id=user.id, exchange=ex, token=item.token, symbol=item.symbol[:120],
                         lot_size=max(item.lot_size, 1), position=count))
        await db.commit()
    items = await load_watch_into_hub(db, user.id)
    sessions = sm.user_sessions(user.id)
    if sessions and tick_key(ex, item.token) not in hub.ticks:
        await sm.seed_ltp(sessions[0], {(ex, item.token)})
    return items


@router.delete("/watchlist/{exchange}/{token}")
async def remove_watch(exchange: str, token: int, user: User = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)):
    await db.execute(delete(WatchItem).where(WatchItem.user_id == user.id, WatchItem.exchange == exchange.upper(),
                                             WatchItem.token == token))
    await db.commit()
    return await load_watch_into_hub(db, user.id)
