from typing import List

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_user
from app.models.client import CopySetup, CopySetupChild, CopyTradeLog
from app.models.user import User
from app.schemas.client import CopyChildIn, CopySetupIn, CopySetupOut
from app.services.copy_engine import validate_setup_clients

router = APIRouter(prefix="/copy-trading", tags=["copy-trading"])


async def _out(db: AsyncSession, s: CopySetup) -> CopySetupOut:
    kids = (await db.execute(select(CopySetupChild).where(CopySetupChild.setup_id == s.id))).scalars().all()
    return CopySetupOut(id=s.id, name=s.name, master_client_id=s.master_client_id, enabled=s.enabled,
                        children=[CopyChildIn(client_id=k.client_id, multiplier=k.multiplier) for k in kids],
                        created_at=s.created_at)


async def _get(db: AsyncSession, setup_id: int, user_id: int) -> CopySetup:
    s = (await db.execute(select(CopySetup).where(CopySetup.id == setup_id, CopySetup.user_id == user_id))
         ).scalar_one_or_none()
    if not s:
        raise HTTPException(status_code=404, detail="Setup not found")
    return s


async def _write_children(db: AsyncSession, s: CopySetup, payload: CopySetupIn, user_id: int) -> None:
    kids = [c for c in payload.children if c.client_id != payload.master_client_id]
    if not kids:
        raise HTTPException(status_code=422, detail="Pick at least one child account (other than the master)")
    try:
        await validate_setup_clients(db, user_id, {payload.master_client_id, *[k.client_id for k in kids]})
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    await db.execute(delete(CopySetupChild).where(CopySetupChild.setup_id == s.id))
    for k in {k.client_id: k for k in kids}.values():
        db.add(CopySetupChild(setup_id=s.id, client_id=k.client_id, multiplier=k.multiplier))


@router.get("", response_model=List[CopySetupOut])
async def list_setups(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(CopySetup).where(CopySetup.user_id == user.id).order_by(CopySetup.name))
            ).scalars().all()
    return [await _out(db, s) for s in rows]


@router.post("", response_model=CopySetupOut, status_code=status.HTTP_201_CREATED)
async def create_setup(payload: CopySetupIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    s = CopySetup(user_id=user.id, name=payload.name.strip() or "Copy setup",
                  master_client_id=payload.master_client_id, enabled=bool(payload.enabled))
    db.add(s)
    await db.flush()
    await _write_children(db, s, payload, user.id)
    await db.commit()
    await db.refresh(s)
    return await _out(db, s)


@router.put("/{setup_id}", response_model=CopySetupOut)
async def update_setup(setup_id: int, payload: CopySetupIn, user: User = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)):
    s = await _get(db, setup_id, user.id)
    s.name = payload.name.strip() or s.name
    s.master_client_id = payload.master_client_id
    if payload.enabled is not None:
        s.enabled = payload.enabled
    await _write_children(db, s, payload, user.id)
    await db.commit()
    await db.refresh(s)
    return await _out(db, s)


class EnableIn(BaseModel):
    enabled: bool


@router.patch("/{setup_id}", response_model=CopySetupOut)
async def toggle_setup(setup_id: int, body: EnableIn, user: User = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)):
    s = await _get(db, setup_id, user.id)
    s.enabled = body.enabled
    await db.commit()
    await db.refresh(s)
    return await _out(db, s)


@router.delete("/{setup_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_setup(setup_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    s = await _get(db, setup_id, user.id)
    await db.execute(delete(CopySetupChild).where(CopySetupChild.setup_id == s.id))
    await db.delete(s)
    await db.commit()


@router.get("/logs")
async def logs(limit: int = Query(100, le=500), user: User = Depends(get_current_user),
               db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(CopyTradeLog).where(CopyTradeLog.user_id == user.id)
                             .order_by(CopyTradeLog.created_at.desc()).limit(limit))).scalars().all()
    return [{"id": r.id, "source_client_id": r.source_client_id, "target_client_id": r.target_client_id,
             "symbol": r.symbol, "action": r.action, "qty": r.qty, "price": r.price, "status": r.status,
             "error": r.error, "created_at": r.created_at} for r in rows]
