"""
MOFSL trade/order status WebSocket (push) — one per logged-in account.

  wss://openapi.motilaloswal.com/ws
  → {"clientid", "authtoken", "apikey"}            login
  → {"clientid", "action": "OrderSubscribe"}       full order record on every change
  → {"clientid", "action": "TradeSubscribe"}       one record per fill (has tradeno)
  → {"clientid", "action": "heartbeat"} every 30s

Records are passed to callbacks; reconnects with backoff until stopped.
MOFSL marks this socket "WIP" in its docs, so the session manager also runs
a slow REST reconcile as a safety net.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable, Dict, Iterable

import websockets

from app.core.config import settings

logger = logging.getLogger(__name__)

Callback = Callable[[Dict[str, Any]], Awaitable[None]]


def _records(payload: Any) -> Iterable[Dict[str, Any]]:
    if isinstance(payload, list):
        for p in payload:
            yield from _records(p)
    elif isinstance(payload, dict):
        inner = payload.get("data")
        if isinstance(inner, (dict, list)) and not payload.get("uniqueorderid"):
            yield from _records(inner)
        else:
            yield payload


class OrderStream:
    def __init__(self, client_code: str, auth_token_fn: Callable[[], str], api_key: str,
                 on_order: Callback, on_trade: Callback, on_status: Callable[[str], None],
                 proxy_url: str | None = None):
        self.client_code = client_code
        self.auth_token_fn = auth_token_fn
        self.api_key = api_key
        self.on_order = on_order
        self.on_trade = on_trade
        self.on_status = on_status
        self.proxy_url = proxy_url or None
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if not self._task:
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None
        self.on_status("off")

    def restart(self) -> None:
        """Reconnect with a fresh token (after re-login)."""
        if self._task:
            self._task.cancel()
            self._task = None
        self.start()

    async def _send(self, ws, obj: Dict[str, Any]) -> None:
        await ws.send(json.dumps(obj))

    async def _heartbeat(self, ws) -> None:
        while True:
            await asyncio.sleep(30)
            await self._send(ws, {"clientid": self.client_code, "action": "heartbeat"})

    async def _run(self) -> None:
        backoff = 1.0
        while True:
            hb = None
            try:
                self.on_status("connecting")
                async with websockets.connect(settings.MOFSL_TRADE_WS_URL, ping_interval=None,
                                              open_timeout=15, proxy=self.proxy_url) as ws:
                    await self._send(ws, {"clientid": self.client_code, "authtoken": self.auth_token_fn(),
                                          "apikey": self.api_key})
                    await self._send(ws, {"clientid": self.client_code, "action": "OrderSubscribe"})
                    await self._send(ws, {"clientid": self.client_code, "action": "TradeSubscribe"})
                    hb = asyncio.get_running_loop().create_task(self._heartbeat(ws))
                    self.on_status("live")
                    backoff = 1.0
                    async for raw in ws:
                        await self._handle(raw)
            except asyncio.CancelledError:
                if hb:
                    hb.cancel()
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("order stream %s dropped: %s", self.client_code, exc)
            finally:
                if hb:
                    hb.cancel()
            self.on_status("error")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    async def _handle(self, raw: Any) -> None:
        try:
            payload = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
        except ValueError:
            logger.debug("order stream %s non-JSON: %r", self.client_code, raw[:200] if raw else raw)
            return
        for rec in _records(payload):
            try:
                if rec.get("tradeno") not in (None, ""):
                    await self.on_trade(rec)
                elif rec.get("uniqueorderid") and ("orderstatus" in rec or "orderqty" in rec):
                    await self.on_order(rec)
                else:
                    logger.debug("order stream %s msg: %s", self.client_code, str(rec)[:300])
            except Exception:  # noqa: BLE001
                logger.exception("order stream %s handler failed", self.client_code)
