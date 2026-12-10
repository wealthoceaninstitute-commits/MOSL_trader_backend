import asyncio
from typing import List

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_user
from app.models.client import ClientGroup, GroupMember, MofslClient
from app.models.user import User

from app.schemas.client import (
    ClientBrief, ClientGroupCreate, ClientGroupOut, MofslClientCreate, MofslClientOut, MofslClientUpdate, ProxyIn,
)
from app.services.mofsl_client import build_proxy_url, drop_proxy_pool, redact_proxy_url, test_proxy
from app.services import session_manager as sm
from app.services.hub import hub

router = APIRouter(tags=["clients"])

_SECRET_FIELDS = {"api_key", "api_secret", "totp_secret", "password_hash", "two_fa"}


def _out(c: MofslClient) -> MofslClientOut:
    st = hub.clients.get(c.id)
    live = sm.get_by_id(c.id) is not None
    return MofslClientOut.build(c, stream=(st.stream if st and live else "off"), margin=(st.margin if st else None))


# ────────────────────────────── Clients ──────────────────────────────

@router.get("/clients", response_model=List[MofslClientOut])
async def list_clients(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(MofslClient).where(MofslClient.user_id == user.id)
                             .order_by(MofslClient.name))).scalars().all()
    return [_out(c) for c in rows]


@router.post("/clients", response_model=MofslClientOut, status_code=status.HTTP_201_CREATED)
async def create_client(payload: MofslClientCreate, user: User = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)):
    if user.max_accounts is not None:
        have = len((await db.execute(select(MofslClient.id).where(MofslClient.user_id == user.id))).scalars().all())
        if have >= user.max_accounts:
            raise HTTPException(status_code=403, detail=f"Your plan allows {user.max_accounts} account(s). "
                                                        "Ask your administrator to raise the limit.")
    client = MofslClient(user_id=user.id, **payload.model_dump())
    db.add(client)
    await db.commit()
    await db.refresh(client)
    return _out(client)


@router.api_route("/clients/{client_id}", methods=["PUT", "PATCH"], response_model=MofslClientOut)
async def update_client(client_id: int, payload: MofslClientUpdate, user: User = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)):
    client = await _client_or_404(db, client_id, user.id)
    for k, v in payload.model_dump(exclude_unset=True).items():
        if k in _SECRET_FIELDS and (v is None or str(v).strip() == ""):
            continue  # blank = keep current secret
        setattr(client, k, v)
    await db.commit()
    await db.refresh(client)
    if (sess := sm.get_by_id(client.id)):
        sess.name = client.name
        hub.ensure_client(user.id, client.id, client.name)
    return _out(client)


@router.delete("/clients/{client_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_client(client_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    client = await _client_or_404(db, client_id, user.id)
    await sm.stop(client_id)
    await db.delete(client)
    await db.commit()


@router.post("/clients/{client_id}/login", response_model=MofslClientOut)
async def login_client(client_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    client = await _client_or_404(db, client_id, user.id)
    try:
        await sm.login_client(client)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"MOFSL login failed: {exc}")
    await db.refresh(client)
    return _out(client)


@router.post("/clients/{client_id}/logout", response_model=MofslClientOut)
async def logout_client(client_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    client = await _client_or_404(db, client_id, user.id)
    await sm.stop(client_id, remote_logout=True)
    client.auth_token = client.access_token = None
    client.token_expiry = None
    client.is_live = False
    await db.commit()
    await db.refresh(client)
    return _out(client)


@router.post("/clients/login-all")
async def login_all(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(MofslClient).where(MofslClient.user_id == user.id,
                                                       MofslClient.is_active == True))).scalars().all()  # noqa: E712

    async def one(c: MofslClient):
        if sm.get_by_id(c.id):
            return {"client_id": c.id, "name": c.name, "status": "already_live"}
        try:
            await sm.login_client(c)
            return {"client_id": c.id, "name": c.name, "status": "success"}
        except Exception as exc:  # noqa: BLE001
            return {"client_id": c.id, "name": c.name, "status": "failed", "error": str(exc)}

    return {"results": list(await asyncio.gather(*(one(c) for c in rows)))}


# ────────────────────────────── Static-IP proxy ──────────────────────────────

def _proxy_from(body: ProxyIn, c: MofslClient) -> str:
    host = body.clean_host()
    if not host:
        raise HTTPException(status_code=422, detail="Enter the proxy host, e.g. dc-mum-004.staticip.in")
    password = body.password if body.password else c.proxy_password
    return build_proxy_url(body.scheme, host, body.port, (body.username or "").strip() or None, password)


@router.post("/clients/{client_id}/proxy/test")
async def test_client_proxy(client_id: int, body: ProxyIn | None = None, user: User = Depends(get_current_user),
                            db: AsyncSession = Depends(get_db)):
    """Test the values on screen (or the saved ones if no body). Nothing is saved."""
    client = await _client_or_404(db, client_id, user.id)
    if body is None:
        url = sm.proxy_url_of(client)
        if not url:
            raise HTTPException(status_code=400, detail="No proxy saved for this account")
    else:
        url = _proxy_from(body, client)
    result = await test_proxy(url)
    result["proxy"] = redact_proxy_url(url)
    return result


@router.put("/clients/{client_id}/proxy")
async def save_client_proxy(client_id: int, body: ProxyIn, user: User = Depends(get_current_user),
                            db: AsyncSession = Depends(get_db)):
    """Save, re-test (to learn the exit IP), and re-login a live account through the new route."""
    client = await _client_or_404(db, client_id, user.id)
    old_url = sm.proxy_url_of(client)
    if body.enabled:
        _proxy_from(body, client)  # validates
    client.proxy_enabled = body.enabled
    client.proxy_scheme = body.scheme
    if body.host.strip():
        client.proxy_host = body.clean_host()
    client.proxy_port = body.port
    client.proxy_username = (body.username or "").strip() or None
    if body.password:
        client.proxy_password = body.password
    client.proxy_ip = None
    client.proxy_checked_at = None
    await db.commit()
    await db.refresh(client)
    await drop_proxy_pool(old_url)

    test = None
    if client.proxy_enabled:
        test = await sm.detect_proxy_ip(client)
        test["proxy"] = redact_proxy_url(sm.proxy_url_of(client))
        await db.refresh(client)

    relogin = None
    if sm.get_by_id(client.id):
        if client.proxy_enabled and not (test or {}).get("ip"):
            relogin = {"status": "skipped", "message": "Proxy test failed, so the live session was left on its old route."}
        else:
            try:
                await sm.login_client(client)
                relogin = {"status": "success", "message": "Re-logged in through the new route."}
            except Exception as exc:  # noqa: BLE001
                relogin = {"status": "failed", "message": f"Re-login failed: {exc}"}
            await db.refresh(client)
    return {"client": _out(client), "test": test, "relogin": relogin}


# ────────────────────────────── Groups ──────────────────────────────

@router.get("/groups", response_model=List[ClientGroupOut])
async def list_groups(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    groups = (await db.execute(select(ClientGroup).where(ClientGroup.user_id == user.id)
                               .order_by(ClientGroup.name))).scalars().all()
    return [await _enrich(db, g, user.id) for g in groups]


@router.post("/groups", response_model=ClientGroupOut, status_code=status.HTTP_201_CREATED)
async def create_group(payload: ClientGroupCreate, user: User = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)):
    group = ClientGroup(user_id=user.id, name=payload.name, multiplier=payload.multiplier)
    db.add(group)
    await db.flush()
    await _set_members(db, group.id, payload.member_ids, user.id)
    await db.commit()
    await db.refresh(group)
    return await _enrich(db, group, user.id)


@router.api_route("/groups/{group_id}", methods=["PUT", "PATCH"], response_model=ClientGroupOut)
async def update_group(group_id: int, payload: ClientGroupCreate, user: User = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)):
    group = await _group_or_404(db, group_id, user.id)
    group.name, group.multiplier = payload.name, payload.multiplier
    await db.execute(delete(GroupMember).where(GroupMember.group_id == group_id))
    await _set_members(db, group_id, payload.member_ids, user.id)
    await db.commit()
    await db.refresh(group)
    return await _enrich(db, group, user.id)


@router.delete("/groups/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_group(group_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    group = await _group_or_404(db, group_id, user.id)
    await db.execute(delete(GroupMember).where(GroupMember.group_id == group_id))
    await db.delete(group)
    await db.commit()


# ────────────────────────────── helpers ──────────────────────────────

async def _client_or_404(db: AsyncSession, client_id: int, user_id: int) -> MofslClient:
    c = (await db.execute(select(MofslClient).where(MofslClient.id == client_id,
                                                    MofslClient.user_id == user_id))).scalar_one_or_none()
    if not c:
        raise HTTPException(status_code=404, detail="Client not found")
    return c


async def _group_or_404(db: AsyncSession, group_id: int, user_id: int) -> ClientGroup:
    g = (await db.execute(select(ClientGroup).where(ClientGroup.id == group_id,
                                                    ClientGroup.user_id == user_id))).scalar_one_or_none()
    if not g:
        raise HTTPException(status_code=404, detail="Group not found")
    return g


async def _set_members(db: AsyncSession, group_id: int, ids: List[int], user_id: int) -> None:
    if not ids:
        return
    valid = (await db.execute(select(MofslClient.id).where(MofslClient.user_id == user_id,
                                                           MofslClient.id.in_(ids)))).scalars().all()
    for cid in set(valid):
        db.add(GroupMember(group_id=group_id, client_id=cid))


async def _enrich(db: AsyncSession, g: ClientGroup, user_id: int) -> ClientGroupOut:
    members = (await db.execute(
        select(MofslClient).join(GroupMember, GroupMember.client_id == MofslClient.id)
        .where(GroupMember.group_id == g.id, MofslClient.user_id == user_id)
    )).scalars().all()
    return ClientGroupOut(id=g.id, user_id=g.user_id, name=g.name, multiplier=g.multiplier,
                          members=[ClientBrief.model_validate(m) for m in members], created_at=g.created_at)
