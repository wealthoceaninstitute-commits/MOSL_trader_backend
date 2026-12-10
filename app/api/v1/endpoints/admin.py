"""
Super-admin control for running AutoTrader as SaaS.

Disabling a user (or letting their paid-until date pass) immediately:
  * rejects their logins and API calls with a clear message
  * closes their open browser tabs
  * logs out their MOFSL accounts, stopping order streams and copy trading
  * skips them in the 06:10 automatic re-login
"""

import secrets
import string
from typing import List

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_admin, get_password_hash
from app.models.client import MofslClient
from app.models.user import User
from app.schemas.user import AdminUserCreate, AdminUserOut, AdminUserUpdate
from app.services import session_manager as sm
from app.services.hub import hub

router = APIRouter(prefix="/admin", tags=["admin"])


def _temp_password() -> str:
    alphabet = string.ascii_letters + string.digits
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(10))
        if any(c.isdigit() for c in pw) and any(c.isalpha() for c in pw):
            return pw


async def _out(db: AsyncSession, u: User, counts=None) -> AdminUserOut:
    if counts is None:
        counts = dict((await db.execute(
            select(MofslClient.user_id, func.count()).where(MofslClient.user_id == u.id).group_by(MofslClient.user_id)
        )).all())
    return AdminUserOut(
        **{k: getattr(u, k) for k in ("id", "email", "name", "is_active", "is_admin", "paid_until", "plan",
                                      "max_accounts", "must_change_password", "created_at", "notes", "last_login_at")},
        status=u.block_reason() or "active",
        accounts=counts.get(u.id, 0),
        live_accounts=len(sm.user_sessions(u.id)),
        online=hub.has_viewers(u.id),
    )


async def _get(db: AsyncSession, user_id: int) -> User:
    u = await db.get(User, user_id)
    if not u:
        raise HTTPException(status_code=404, detail="User not found")
    return u


@router.get("/users", response_model=List[AdminUserOut])
async def list_users(admin: User = Depends(get_current_admin), db: AsyncSession = Depends(get_db)):
    users = (await db.execute(select(User).order_by(User.created_at))).scalars().all()
    counts = dict((await db.execute(select(MofslClient.user_id, func.count()).group_by(MofslClient.user_id))).all())
    return [await _out(db, u, counts) for u in users]


@router.post("/users", status_code=status.HTTP_201_CREATED)
async def create_user(body: AdminUserCreate, admin: User = Depends(get_current_admin), db: AsyncSession = Depends(get_db)):
    email = body.email.lower()
    if (await db.execute(select(User).where(func.lower(User.email) == email))).scalar_one_or_none():
        raise HTTPException(status_code=400, detail="This email already has a login")
    temp = body.password or _temp_password()
    u = User(email=email, name=body.name.strip(), password_hash=get_password_hash(temp), is_admin=body.is_admin,
             paid_until=body.paid_until, plan=body.plan, max_accounts=body.max_accounts, notes=body.notes,
             must_change_password=body.password is None)
    db.add(u)
    await db.commit()
    await db.refresh(u)
    return {"user": await _out(db, u), "temporary_password": None if body.password else temp}


@router.patch("/users/{user_id}", response_model=AdminUserOut)
async def update_user(user_id: int, body: AdminUserUpdate, admin: User = Depends(get_current_admin),
                      db: AsyncSession = Depends(get_db)):
    u = await _get(db, user_id)
    data = body.model_dump(exclude_unset=True)
    if u.id == admin.id and (data.get("is_active") is False or data.get("is_admin") is False):
        raise HTTPException(status_code=400, detail="You can't disable or demote your own admin login")
    was_blocked = u.block_reason()
    for k in ("name", "is_active", "is_admin", "paid_until", "plan", "max_accounts", "notes"):
        if k in data:
            setattr(u, k, data[k])
    if data.get("clear_paid_until"):
        u.paid_until = None
    if data.get("clear_max_accounts"):
        u.max_accounts = None
    if data.get("is_active") is False:
        u.token_version = (u.token_version or 0) + 1   # invalidate every session token
    await db.commit()
    await db.refresh(u)
    now_blocked = u.block_reason()
    if now_blocked and not was_blocked:
        await sm.stop_user(u.id, now_blocked)
    return await _out(db, u)


@router.post("/users/{user_id}/reset-password")
async def reset_password(user_id: int, admin: User = Depends(get_current_admin), db: AsyncSession = Depends(get_db)):
    """Sets a temporary password, signs the user out everywhere, and forces a change at next sign-in."""
    u = await _get(db, user_id)
    temp = _temp_password()
    u.password_hash = get_password_hash(temp)
    u.token_version = (u.token_version or 0) + 1
    u.must_change_password = True
    await db.commit()
    await hub.kick_user(u.id, "password_reset")
    return {"temporary_password": temp, "email": u.email}


@router.post("/users/{user_id}/sign-out")
async def sign_out_everywhere(user_id: int, admin: User = Depends(get_current_admin), db: AsyncSession = Depends(get_db)):
    u = await _get(db, user_id)
    u.token_version = (u.token_version or 0) + 1
    await db.commit()
    await hub.kick_user(u.id, "signed_out")
    return {"status": "ok"}
