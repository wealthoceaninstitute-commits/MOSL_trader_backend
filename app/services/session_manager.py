"""
Session manager: one Session per logged-in MOFSL account.

Responsibilities
  * hold the account's API client (tokens) and its order-status stream
  * transparently re-login once when MOFSL says the session expired
  * keep the LiveHub fed: initial REST sync, stream-driven patches,
    debounced position/margin refresh after fills, slow safety reconcile
  * drive the single shared market-data feed
  * restore sessions after a server restart (tokens are kept in the DB)
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, TypeVar

from sqlalchemy import select

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.client import MofslClient
from app.models.user import User
from app.services import normalize as N
from app.services.feed import MarketFeed
from app.services.hub import hub
from app.services.mofsl_client import (
    MofslClientService, MofslError, build_proxy_url, is_session_error, test_proxy,
)
from app.services.order_stream import OrderStream

logger = logging.getLogger(__name__)
T = TypeVar("T")

TOKEN_LIFETIME = timedelta(hours=16)


@dataclass
class Session:
    user_id: int
    client_db_id: int
    name: str
    client_code: str
    svc: MofslClientService
    stream: Optional[OrderStream] = None
    _timers: Dict[str, asyncio.TimerHandle] = field(default_factory=dict)
    _relogin_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_sessions: Dict[int, Session] = {}
feed = MarketFeed(on_tick=hub.on_tick)
_reconcile_task: Optional[asyncio.Task] = None
_ltp_sem = asyncio.Semaphore(8)


# ─────────────────────────── lookup ───────────────────────────

def get(user_id: int, client_db_id: int) -> Optional[Session]:
    s = _sessions.get(client_db_id)
    return s if s and s.user_id == user_id else None


def get_by_id(client_db_id: int) -> Optional[Session]:
    return _sessions.get(client_db_id)


def user_sessions(user_id: int) -> List[Session]:
    return [s for s in _sessions.values() if s.user_id == user_id]


def all_sessions() -> List[Session]:
    return list(_sessions.values())


def proxy_url_of(c: MofslClient) -> Optional[str]:
    if not (c.proxy_enabled and c.proxy_host):
        return None
    return build_proxy_url(c.proxy_scheme, c.proxy_host, c.proxy_port, c.proxy_username, c.proxy_password)


def make_service(c: MofslClient, with_tokens: bool = False) -> MofslClientService:
    proxy = proxy_url_of(c)
    return MofslClientService(
        client_id=c.client_id, api_key=c.api_key, api_secret=c.api_secret,
        totp_secret=c.totp_secret, password=c.password_hash, two_fa=c.two_fa,
        auth_token=(c.auth_token or "") if with_tokens else "",
        access_token=(c.access_token or "") if with_tokens else "",
        proxy_url=proxy,
        public_ip=c.proxy_ip if proxy else None,
    )


async def detect_proxy_ip(c: MofslClient) -> Dict[str, Any]:
    """Test the account's proxy and remember its exit IP (used as clientpublicip)."""
    url = proxy_url_of(c)
    if not url:
        return {"ok": False, "error": "Proxy is off for this account"}
    result = await test_proxy(url)
    if result.get("ip"):
        async with AsyncSessionLocal() as db:
            row = await db.get(MofslClient, c.id)
            if row:
                row.proxy_ip = result["ip"]
                row.proxy_checked_at = datetime.now(timezone.utc)
                await db.commit()
        c.proxy_ip = result["ip"]
    return result


# ─────────────────────────── calls with auto re-login ───────────────────────────

async def run(sess: Session, fn: Callable[[MofslClientService], Awaitable[T]]) -> T:
    try:
        return await fn(sess.svc)
    except MofslError as exc:
        if not is_session_error(exc):
            raise
        logger.info("session expired for %s, re-logging in", sess.client_code)
        await relogin(sess)
        return await fn(sess.svc)


async def relogin(sess: Session) -> None:
    async with sess._relogin_lock:
        await sess.svc.login()
        await _persist_tokens(sess.client_db_id, sess.svc, live=True)
        if sess.stream:
            sess.stream.restart()


async def _persist_tokens(client_db_id: int, svc: Optional[MofslClientService], live: bool) -> None:
    async with AsyncSessionLocal() as db:
        c = await db.get(MofslClient, client_db_id)
        if not c:
            return
        c.auth_token = svc.auth_token if svc and live else None
        c.access_token = svc.access_token if svc and live else None
        c.token_expiry = datetime.now(timezone.utc) + TOKEN_LIFETIME if live else None
        c.is_live = live
        await db.commit()


# ─────────────────────────── start / stop ───────────────────────────

async def start(client: MofslClient, svc: MofslClientService) -> Session:
    """Register a logged-in account and start its live machinery."""
    await stop(client.id, remote_logout=False, drop_state=False)
    sess = Session(user_id=client.user_id, client_db_id=client.id, name=client.name,
                   client_code=client.client_id, svc=svc)
    _sessions[client.id] = sess
    hub.ensure_client(client.user_id, client.id, client.name)

    async def on_order(rec: Dict[str, Any]) -> None:
        o = N.normalize_order(rec, sess.client_db_id, sess.name)
        if not o:
            return
        prev = hub.clients.get(sess.client_db_id, None)
        prev_o = prev.orders.get(o["key"]) if prev else None
        hub.upsert_order(sess.client_db_id, o)
        if o["filled"] and (not prev_o or prev_o.get("filled") != o["filled"]):
            schedule(sess, "positions")
            schedule(sess, "margin", 1.5)

    async def on_trade(rec: Dict[str, Any]) -> None:
        schedule(sess, "positions")
        schedule(sess, "margin", 1.5)
        from app.services import copy_engine  # local import: avoids a cycle
        asyncio.get_running_loop().create_task(copy_engine.on_master_trade(sess, rec))

    sess.stream = OrderStream(
        client_code=client.client_id,
        auth_token_fn=lambda: sess.svc.auth_token,
        api_key=client.api_key,
        on_order=on_order,
        on_trade=on_trade,
        on_status=lambda st: hub.set_stream_status(sess.client_db_id, st),
        proxy_url=svc.proxy_url,
    )
    sess.stream.start()
    asyncio.get_running_loop().create_task(full_sync(sess))
    _update_feed()
    return sess


async def stop(client_db_id: int, remote_logout: bool = True, drop_state: bool = True) -> None:
    sess = _sessions.pop(client_db_id, None)
    if sess:
        for t in sess._timers.values():
            t.cancel()
        if sess.stream:
            await sess.stream.stop()
        if remote_logout:
            await sess.svc.logout()
    if drop_state:
        hub.drop_client(client_db_id)
    _update_feed()


# ─────────────────────────── refreshers ───────────────────────────

async def refresh_orders(sess: Session) -> None:
    rows = await run(sess, lambda s: s.order_book())
    orders = [o for o in (N.normalize_order(r, sess.client_db_id, sess.name) for r in rows) if o]
    hub.replace_orders(sess.client_db_id, orders)


async def refresh_positions(sess: Session) -> None:
    rows = await run(sess, lambda s: s.positions())
    hub.replace_positions(sess.client_db_id,
                          [p for p in (N.normalize_position(r, sess.client_db_id, sess.name) for r in rows) if p])


async def refresh_margin(sess: Session) -> None:
    rows = await run(sess, lambda s: s.margin_summary())
    hub.set_margin(sess.client_db_id, N.available_margin(rows))


async def refresh_holdings(sess: Session) -> None:
    rows = await run(sess, lambda s: s.holdings())
    holdings = [h for h in (N.normalize_holding(r, sess.client_db_id, sess.name) for r in rows) if h]
    hub.replace_holdings(sess.client_db_id, holdings)
    # Seed prices that the feed hasn't delivered yet (e.g. after market hours).
    missing = {(h["exchange"], h["token"]) for h in holdings if h["tick"] and h["tick"] not in hub.ticks}
    await seed_ltp(sess, missing)


async def seed_ltp(sess: Session, pairs) -> None:
    async def one(ex: str, tok: int) -> None:
        async with _ltp_sem:
            try:
                q = await run(sess, lambda s: s.ltp(ex, tok))
                if q.get("ltp"):
                    extra = {"c": q["close"]} if q.get("close") else {}
                    hub.seed_tick(N.tick_key(ex, tok), q["ltp"], **extra)
            except Exception as exc:  # noqa: BLE001
                logger.debug("ltp seed %s:%s failed: %s", ex, tok, exc)

    if pairs:
        await asyncio.gather(*(one(ex, tok) for ex, tok in pairs))


_REFRESHERS = {
    "orders": refresh_orders,
    "positions": refresh_positions,
    "margin": refresh_margin,
    "holdings": refresh_holdings,
}


async def _safe(name: str, sess: Session) -> None:
    try:
        await _REFRESHERS[name](sess)
    except Exception as exc:  # noqa: BLE001
        logger.warning("refresh %s for %s failed: %s", name, sess.client_code, exc)
        hub.emit(sess.user_id, {"type": "sync_error", "client_id": sess.client_db_id, "what": name, "message": str(exc)})


def schedule(sess: Session, what: str, delay: float = 0.4) -> None:
    """Debounced refresh: bursts of fills collapse into a single REST call."""
    loop = asyncio.get_running_loop()
    old = sess._timers.pop(what, None)
    if old:
        old.cancel()
    sess._timers[what] = loop.call_later(delay, lambda: loop.create_task(_safe(what, sess)))


async def full_sync(sess: Session, holdings: bool = True) -> None:
    names = ["orders", "positions", "margin"] + (["holdings"] if holdings else [])
    await asyncio.gather(*(_safe(n, sess) for n in names))


async def sync_user(user_id: int, holdings: bool = False) -> None:
    await asyncio.gather(*(full_sync(s, holdings) for s in user_sessions(user_id)))


# ─────────────────────────── feed + reconcile ───────────────────────────

def _update_feed() -> None:
    codes = {s.client_code for s in _sessions.values()}
    if not codes:
        feed.set_account(None)
    else:
        # keep the current feed account while it stays logged in
        cur = next((s for s in _sessions.values() if s.client_code == feed.account), None) or _sessions[min(_sessions)]
        feed.set_account(cur.client_code, cur.svc.proxy_url)
    feed.set_wanted(hub.wanted_feed_keys())


hub.on_interest_change = _update_feed


async def _reconcile_loop() -> None:
    """Safety net: periodic REST resync only for users who have the UI open."""
    while True:
        await asyncio.sleep(max(settings.RECONCILE_SECONDS, 15))
        now = time.time()
        for uid in hub.viewer_user_ids():
            for sess in user_sessions(uid):
                st = hub.clients.get(sess.client_db_id)
                if not st:
                    continue
                stale_after = settings.RECONCILE_SECONDS * (3 if st.stream == "live" else 1)
                if now - st.synced_at >= stale_after:
                    await full_sync(sess, holdings=now - st.holdings_synced_at > 600)


def start_background() -> None:
    global _reconcile_task
    hub.start()
    feed.start()
    if not _reconcile_task:
        _reconcile_task = asyncio.get_running_loop().create_task(_reconcile_loop())


async def stop_background() -> None:
    global _reconcile_task
    if _reconcile_task:
        _reconcile_task.cancel()
        _reconcile_task = None
    for cid in list(_sessions):
        await stop(cid, remote_logout=False)
    await feed.stop()
    await hub.stop()


# ─────────────────────────── login helpers ───────────────────────────

async def login_client(c: MofslClient) -> Session:
    if proxy_url_of(c) and not c.proxy_ip:
        res = await detect_proxy_ip(c)   # learn the exit IP before the first login
        if not res.get("ip"):
            raise MofslError(res.get("error") or "Static IP proxy test failed")
    svc = make_service(c)
    await svc.login()
    await _persist_tokens(c.id, svc, live=True)
    return await start(c, svc)


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def restore_sessions() -> None:
    """After a restart, reuse today's tokens from the DB (no new login needed)."""
    async with AsyncSessionLocal() as db:
        rows = await _allowed_live_clients(db)

    async def one(c: MofslClient) -> None:
        exp = _aware(c.token_expiry)
        try:
            if c.auth_token and exp and exp > datetime.now(timezone.utc):
                svc = make_service(c, with_tokens=True)
                try:
                    await svc.get_profile()
                except MofslError:
                    await svc.login()
                    await _persist_tokens(c.id, svc, live=True)
                await start(c, svc)
            else:
                await login_client(c)
            logger.info("restored session %s (%s)", c.name, c.client_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not restore %s: %s", c.client_id, exc)
            await _persist_tokens(c.id, None, live=False)

    await asyncio.gather(*(one(c) for c in rows))


async def daily_relogin() -> None:
    async with AsyncSessionLocal() as db:
        rows = await _allowed_live_clients(db)

    async def one(c: MofslClient) -> None:
        try:
            await login_client(c)
        except Exception as exc:  # noqa: BLE001
            logger.error("daily re-login failed for %s: %s", c.client_id, exc)
            await stop(c.id, remote_logout=False)
            await _persist_tokens(c.id, None, live=False)

    await asyncio.gather(*(one(c) for c in rows))


async def _allowed_live_clients(db) -> List[MofslClient]:
    """Live accounts whose owner is enabled and paid up."""
    rows = (await db.execute(
        select(MofslClient, User).join(User, User.id == MofslClient.user_id)
        .where(MofslClient.is_live == True, MofslClient.is_active == True)  # noqa: E712
    )).all()
    out = []
    for c, u in rows:
        if u.block_reason():
            c.is_live = False
        else:
            out.append(c)
    await db.commit()
    return out


async def stop_user(user_id: int, reason: str = "disabled") -> int:
    """Shut down everything a user has running: MOFSL sessions, order streams,
    copy trading (it rides on the master's stream) and open browser tabs."""
    ids = [s.client_db_id for s in user_sessions(user_id)]
    for cid in ids:
        await stop(cid, remote_logout=True)
    async with AsyncSessionLocal() as db:
        for c in (await db.execute(select(MofslClient).where(MofslClient.user_id == user_id))).scalars().all():
            c.is_live = False
            c.auth_token = c.access_token = None
            c.token_expiry = None
        await db.commit()
    await hub.kick_user(user_id, reason)
    return len(ids)


async def enforce_subscriptions() -> None:
    """Hourly job: stop users whose paid period ran out."""
    async with AsyncSessionLocal() as db:
        users = (await db.execute(select(User))).scalars().all()
        blocked = [(u.id, u.block_reason()) for u in users if u.block_reason()]
    for uid, reason in blocked:
        if user_sessions(uid) or hub.has_viewers(uid):
            n = await stop_user(uid, reason)
            logger.info("user %s %s: stopped %d sessions", uid, reason, n)
