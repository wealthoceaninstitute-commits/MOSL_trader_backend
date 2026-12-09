import asyncio
from typing import Any, Dict, List

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import AsyncSessionLocal, get_db
from app.core.security import get_current_user
from app.models.client import CopySetup, CopySetupChild, MofslClient
from app.models.user import User
from app.schemas.order import ClosePositionsRequest
from app.services import scrip_master
from app.services import session_manager as sm
from app.services.hub import hub

router = APIRouter(prefix="/portfolio", tags=["portfolio"])


@router.get("/positions")
async def positions(user: User = Depends(get_current_user)) -> Dict[str, Any]:
    rows = [p for c in hub.user_clients(user.id) for p in c.positions.values()]
    keys = {p["tick"] for p in rows}
    return {"positions": rows, "ticks": hub.ticks_for(keys)}


@router.get("/holdings")
async def holdings(user: User = Depends(get_current_user)) -> Dict[str, Any]:
    rows = [h for c in hub.user_clients(user.id) for h in c.holdings.values()]
    keys = {h["tick"] for h in rows if h["tick"]}
    return {"holdings": rows, "ticks": hub.ticks_for(keys)}


@router.get("/summary")
async def summary(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)) -> Dict[str, Any]:
    clients = (await db.execute(select(MofslClient).where(MofslClient.user_id == user.id))).scalars().all()
    out: List[Dict[str, Any]] = []
    for c in clients:
        st = hub.clients.get(c.id)
        out.append({"client_id": c.id, "name": c.name, "capital": c.capital, "is_live": sm.get_by_id(c.id) is not None,
                    "available_margin": st.margin if st else None})
    return {"clients": out}


@router.post("/refresh")
async def refresh(user: User = Depends(get_current_user)):
    await sm.sync_user(user.id, holdings=True)
    return {"status": "ok"}


@router.post("/close")
async def close_positions(payload: ClosePositionsRequest, user: User = Depends(get_current_user)):
    """Square off selected open positions with MARKET orders.

    If a copy-trading master and its child are both selected for the same
    scrip, the child is skipped: the copy engine mirrors the master's exit,
    so closing both would exit the child twice.
    """
    index = {p["key"]: p for c in hub.user_clients(user.id) for p in c.positions.values()}
    mirrored = await _copy_children_map(user.id)
    selected = {(index[k]["client_id"], index[k]["exchange"], index[k]["token"]) for k in payload.keys if k in index}

    async def one(key: str) -> Dict[str, Any]:
        p = index.get(key)
        if not p:
            return {"key": key, "status": "FAILED", "message": "Position not found"}
        if not p["net_qty"]:
            return {"key": key, "status": "SKIPPED", "message": "Already flat"}
        masters = mirrored.get(p["client_id"], set())
        if any((m, p["exchange"], p["token"]) in selected for m in masters):
            return {"key": key, "status": "SKIPPED",
                    "message": f"{p['client_name']}: will be squared off by copy trading from its master"}
        sess = sm.get(user.id, p["client_id"])
        if not sess:
            return {"key": key, "status": "FAILED", "message": "Account not logged in"}
        sym = await scrip_master.lookup(p["exchange"], p["token"])
        lot = sym.lot_size if sym else 1
        units = abs(p["net_qty"])
        lots = units // lot if lot > 1 else units
        if lots <= 0:
            return {"key": key, "status": "FAILED", "message": f"Quantity {units} is below lot size {lot}"}
        order = {"exchange": p["exchange"], "symboltoken": p["token"],
                 "buyorsell": "SELL" if p["net_qty"] > 0 else "BUY", "ordertype": "MARKET",
                 "producttype": p["product"] or "NORMAL", "orderduration": "DAY", "price": 0,
                 "quantityinlot": lots, "amoorder": "N", "tag": "SQOFF"}
        try:
            resp = await sm.run(sess, lambda s: s.place_order(order))
            sm.schedule(sess, "positions", 1.0)
            return {"key": key, "status": "SUCCESS", "order_id": resp.get("uniqueorderid") or "",
                    "message": f"{order['buyorsell']} {lots} × {p['symbol']} ({sess.name})"}
        except Exception as exc:  # noqa: BLE001
            return {"key": key, "status": "FAILED", "message": str(exc)}

    return {"results": list(await asyncio.gather(*(one(k) for k in payload.keys)))}


async def _copy_children_map(user_id: int) -> Dict[int, set]:
    """child client id -> set of master ids, for enabled copy setups."""
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(
            select(CopySetupChild.client_id, CopySetup.master_client_id)
            .join(CopySetup, CopySetup.id == CopySetupChild.setup_id)
            .where(CopySetup.user_id == user_id, CopySetup.enabled == True)  # noqa: E712
        )).all()
    out: Dict[int, set] = {}
    for child, master in rows:
        out.setdefault(child, set()).add(master)
    return out
