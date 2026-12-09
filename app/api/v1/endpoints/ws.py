"""
Browser ↔ server live channel.

  connect:  wss://<api>/api/v1/ws?token=<JWT>
  server →  snapshot | orders | order | positions | holdings | margin | ticks |
            stream | copy_event | sync_error | client_dropped | pong
  client →  {"type":"watch","keys":["NSE:2885", ...]}   prices for an open ticket
            {"type":"resync"}                              force a REST resync
            {"type":"ping"}
"""

import asyncio
import json
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from jose import JWTError, jwt
from sqlalchemy import select

from app.api.v1.endpoints.market import load_watch_into_hub
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.security import ALGORITHM
from app.models.user import User
from app.services import session_manager as sm
from app.services.hub import hub

logger = logging.getLogger(__name__)
router = APIRouter()


async def _user_from_token(token: str):
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[ALGORITHM])
        uid = int(payload.get("sub"))
    except (JWTError, TypeError, ValueError):
        return None
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(User).where(User.id == uid, User.is_active == True))  # noqa: E712
                ).scalar_one_or_none()


@router.websocket("/ws")
async def live(ws: WebSocket):
    token = ws.query_params.get("token", "")
    user = await _user_from_token(token)
    if user is None:
        await ws.close(code=4401)
        return
    await ws.accept()
    async with AsyncSessionLocal() as db:
        watch = await load_watch_into_hub(db, user.id)
    await hub.connect(user.id, ws)
    try:
        await ws.send_text(json.dumps({**hub.snapshot(user.id), "watchlist": watch}, default=str))
        # first viewer after a quiet period → make sure the cache is fresh
        stale = [s for s in sm.user_sessions(user.id)
                 if (st := hub.clients.get(s.client_db_id)) is None or not st.synced_at]
        for s in stale:
            asyncio.get_running_loop().create_task(sm.full_sync(s))

        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            t = msg.get("type")
            if t == "watch":
                hub.set_transient(ws, [str(k) for k in (msg.get("keys") or [])][:20])
                keys = [k for k in (msg.get("keys") or []) if k not in hub.ticks]
                sessions = sm.user_sessions(user.id)
                if keys and sessions:
                    pairs = set()
                    for k in keys:
                        try:
                            ex, tok = str(k).split(":")
                            pairs.add((ex, int(tok)))
                        except ValueError:
                            pass
                    asyncio.get_running_loop().create_task(sm.seed_ltp(sessions[0], pairs))
            elif t == "resync":
                asyncio.get_running_loop().create_task(sm.sync_user(user.id, holdings=True))
            elif t == "ping":
                await ws.send_text('{"type":"pong"}')
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        logger.exception("ws error")
    finally:
        hub.disconnect(user.id, ws)
