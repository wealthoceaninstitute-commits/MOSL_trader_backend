"""
LiveHub — in-memory live state + fan-out to browser WebSockets.

Everything the UI shows is kept here (orders, positions, holdings, margin,
latest ticks). MOFSL pushes (order-status socket, market feed) update the
hub, and the hub pushes the change to every connected browser of the owner.
REST endpoints read from here too, so the UI never waits on MOFSL to render.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Set

from fastapi import WebSocket

from app.core.config import settings

logger = logging.getLogger(__name__)


@dataclass
class ClientState:
    client_id: int
    user_id: int
    name: str
    orders: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    positions: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    holdings: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    margin: Optional[float] = None
    synced_at: float = 0.0
    holdings_synced_at: float = 0.0
    stream: str = "off"  # off | connecting | live | error


class LiveHub:
    def __init__(self) -> None:
        self.sockets: Dict[int, Set[WebSocket]] = defaultdict(set)
        self.clients: Dict[int, ClientState] = {}
        self.ticks: Dict[str, Dict[str, Any]] = {}
        self._dirty_ticks: Set[str] = set()
        self.watch: Dict[int, Set[str]] = defaultdict(set)          # persisted watchlist keys
        self.transient: Dict[WebSocket, Set[str]] = {}               # e.g. symbol open in order ticket
        self.on_interest_change: Optional[Callable[[], None]] = None
        self.tick_listeners: List[Callable[[str, Dict[str, Any]], None]] = []
        self.gtt_keys: Set[str] = set()                     # always streamed, even with no UI open
        self.gtt_user_keys: Dict[int, Set[str]] = {}
        self._flush_task: Optional[asyncio.Task] = None

    # ───────────────────────── sockets ─────────────────────────
    async def connect(self, user_id: int, ws: WebSocket) -> None:
        self.sockets[user_id].add(ws)
        self.transient[ws] = set()
        self._interest_changed()

    def disconnect(self, user_id: int, ws: WebSocket) -> None:
        self.sockets[user_id].discard(ws)
        self.transient.pop(ws, None)
        if not self.sockets[user_id]:
            self.sockets.pop(user_id, None)
        self._interest_changed()

    async def kick_user(self, user_id: int, reason: str) -> None:
        """Tell every open tab of this user why, then close them."""
        for ws in list(self.sockets.get(user_id, ())):
            try:
                await ws.send_text(json.dumps({"type": "blocked", "reason": reason}))
                await ws.close(code=4403)
            except Exception:  # noqa: BLE001
                pass
            self.disconnect(user_id, ws)

    def has_viewers(self, user_id: int) -> bool:
        return bool(self.sockets.get(user_id))

    def viewer_user_ids(self) -> List[int]:
        return [u for u, s in self.sockets.items() if s]

    async def send_user(self, user_id: int, msg: Dict[str, Any]) -> None:
        conns = list(self.sockets.get(user_id, ()))
        if not conns:
            return
        text = json.dumps(msg, default=str, separators=(",", ":"))
        dead = []
        for ws in conns:
            try:
                await ws.send_text(text)
            except Exception:  # noqa: BLE001
                dead.append(ws)
        for ws in dead:
            self.disconnect(user_id, ws)

    def emit(self, user_id: int, msg: Dict[str, Any]) -> None:
        """Fire-and-forget push (safe to call from sync code inside the loop)."""
        if self.has_viewers(user_id):
            asyncio.get_running_loop().create_task(self.send_user(user_id, msg))

    # ───────────────────────── client state ─────────────────────────
    def ensure_client(self, user_id: int, client_id: int, name: str) -> ClientState:
        st = self.clients.get(client_id)
        if st is None or st.user_id != user_id:
            st = ClientState(client_id=client_id, user_id=user_id, name=name)
            self.clients[client_id] = st
        st.name = name
        return st

    def drop_client(self, client_id: int) -> None:
        st = self.clients.pop(client_id, None)
        if st:
            self.emit(st.user_id, {"type": "client_dropped", "client_id": client_id})
            self._interest_changed()

    def user_clients(self, user_id: int) -> List[ClientState]:
        return [c for c in self.clients.values() if c.user_id == user_id]

    def set_stream_status(self, client_id: int, status: str) -> None:
        st = self.clients.get(client_id)
        if st and st.stream != status:
            st.stream = status
            self.emit(st.user_id, {"type": "stream", "client_id": client_id, "status": status})

    def replace_orders(self, client_id: int, orders: Iterable[Dict[str, Any]]) -> None:
        st = self.clients.get(client_id)
        if not st:
            return
        st.orders = {o["key"]: o for o in orders}
        st.synced_at = time.time()
        self.emit(st.user_id, {"type": "orders", "client_id": client_id, "orders": list(st.orders.values())})

    def upsert_order(self, client_id: int, order: Dict[str, Any]) -> None:
        st = self.clients.get(client_id)
        if not st:
            return
        prev = st.orders.get(order["key"])
        st.orders[order["key"]] = order
        self.emit(st.user_id, {"type": "order", "order": order, "is_new": prev is None,
                               "prev_status": prev.get("status") if prev else None})

    def replace_positions(self, client_id: int, positions: Iterable[Dict[str, Any]]) -> None:
        st = self.clients.get(client_id)
        if not st:
            return
        st.positions = {p["key"]: p for p in positions}
        for p in st.positions.values():
            if p.get("ltp"):
                self.seed_tick(p["tick"], p["ltp"])
        self.emit(st.user_id, {"type": "positions", "client_id": client_id, "positions": list(st.positions.values())})
        self._interest_changed()

    def replace_holdings(self, client_id: int, holdings: Iterable[Dict[str, Any]]) -> None:
        st = self.clients.get(client_id)
        if not st:
            return
        st.holdings = {h["key"]: h for h in holdings}
        st.holdings_synced_at = time.time()
        self.emit(st.user_id, {"type": "holdings", "client_id": client_id, "holdings": list(st.holdings.values())})
        self._interest_changed()

    def set_margin(self, client_id: int, margin: Optional[float]) -> None:
        st = self.clients.get(client_id)
        if not st:
            return
        st.margin = margin
        self.emit(st.user_id, {"type": "margin", "client_id": client_id, "available": margin})

    # ───────────────────────── interest / watch ─────────────────────────
    def set_watchlist(self, user_id: int, keys: Iterable[str]) -> None:
        self.watch[user_id] = set(keys)
        self._interest_changed()

    def set_transient(self, ws: WebSocket, keys: Iterable[str]) -> None:
        if ws in self.transient:
            self.transient[ws] = set(list(keys)[:20])
            self._interest_changed()

    def set_gtt_keys(self, by_user: Dict[int, Set[str]]) -> None:
        self.gtt_user_keys = by_user
        new = set().union(*by_user.values()) if by_user else set()
        if new != self.gtt_keys:
            self.gtt_keys = new
            self._interest_changed()

    def user_interest(self, user_id: int) -> Set[str]:
        keys: Set[str] = set(self.watch.get(user_id, ())) | self.gtt_user_keys.get(user_id, set())
        for ws in self.sockets.get(user_id, ()):
            keys |= self.transient.get(ws, set())
        for c in self.user_clients(user_id):
            keys.update(p["tick"] for p in c.positions.values() if p.get("tick"))
            keys.update(h["tick"] for h in c.holdings.values() if h.get("tick"))
        return keys

    def wanted_feed_keys(self) -> List[str]:
        """Union of what connected users are looking at, highest priority first."""
        ordered: List[str] = []
        seen: Set[str] = set()

        def add(keys: Iterable[str]) -> None:
            for k in keys:
                if k and k not in seen:
                    seen.add(k)
                    ordered.append(k)

        add(sorted(self.gtt_keys))  # 0. GTT triggers: always, UI open or not
        users = self.viewer_user_ids()
        for u in users:  # 1. things open in an order ticket
            for ws in self.sockets.get(u, ()):
                add(self.transient.get(ws, ()))
        for u in users:  # 2. watchlist
            add(self.watch.get(u, ()))
        for u in users:  # 3. open positions
            for c in self.user_clients(u):
                add(p["tick"] for p in c.positions.values() if p.get("net_qty"))
        for u in users:  # 4. holdings, closed positions
            for c in self.user_clients(u):
                add(h["tick"] for h in c.holdings.values() if h.get("tick"))
                add(p["tick"] for p in c.positions.values())
        return ordered[: settings.FEED_MAX_SCRIPS]

    def _interest_changed(self) -> None:
        if self.on_interest_change:
            try:
                self.on_interest_change()
            except Exception:  # noqa: BLE001
                logger.exception("interest change handler failed")

    # ───────────────────────── ticks ─────────────────────────
    def seed_tick(self, key: str, ltp: float, **extra: Any) -> None:
        """Seed from REST data without overwriting fresher feed ticks."""
        t = self.ticks.get(key)
        if t and t.get("src") == "feed":
            return
        self.ticks[key] = {**(t or {}), "l": round(float(ltp), 2), "src": "rest", **extra}
        self._dirty_ticks.add(key)

    def on_tick(self, key: str, data: Dict[str, Any]) -> None:
        t = self.ticks.setdefault(key, {})
        t.update(data)
        t["src"] = "feed"
        self._dirty_ticks.add(key)
        if "l" in data:
            for fn in self.tick_listeners:
                try:
                    fn(key, t)
                except Exception:  # noqa: BLE001
                    logger.exception("tick listener failed")

    def ticks_for(self, keys: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        return {k: _public_tick(self.ticks[k]) for k in keys if k in self.ticks}

    async def _flush_loop(self) -> None:
        interval = max(settings.TICK_PUSH_INTERVAL_MS, 50) / 1000
        while True:
            await asyncio.sleep(interval)
            if not self._dirty_ticks:
                continue
            dirty, self._dirty_ticks = self._dirty_ticks, set()
            for uid in self.viewer_user_ids():
                keys = dirty & self.user_interest(uid)
                if keys:
                    await self.send_user(uid, {"type": "ticks", "d": self.ticks_for(keys)})

    def start(self) -> None:
        if not self._flush_task:
            self._flush_task = asyncio.get_running_loop().create_task(self._flush_loop())

    async def stop(self) -> None:
        if self._flush_task:
            self._flush_task.cancel()
            self._flush_task = None

    # ───────────────────────── snapshot ─────────────────────────
    def snapshot(self, user_id: int) -> Dict[str, Any]:
        clients = self.user_clients(user_id)
        return {
            "type": "snapshot",
            "clients": {
                c.client_id: {
                    "stream": c.stream,
                    "margin": c.margin,
                    "synced_at": c.synced_at,
                    "orders": list(c.orders.values()),
                    "positions": list(c.positions.values()),
                    "holdings": list(c.holdings.values()),
                }
                for c in clients
            },
            "ticks": self.ticks_for(self.user_interest(user_id)),
            "server_time": time.time(),
        }


def _public_tick(t: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in t.items() if k != "src"}


hub = LiveHub()
