"""
MOFSL market-data broadcast feed (push).

Protocol re-implemented from the official SDK (MOFSLOPENAPI.py, "VER 2.0"):
  * connect to wss://ws1feed.motilaloswal.com/jwebsocket/jwebsocket
  * send a 'Q' login packet carrying the client code
  * send a 'D' register packet per scrip (exchange char, C/D segment, int token)
  * server streams fixed 30-byte records:
        [0]    exchange char
        [1:5]  scrip code  int32 LE
        [5:9]  time        int32 LE, seconds since 1980-01-01
        [9]    message type ('A' LTP, 'B'-'F' depth L1-5, 'G' OHLC, 'W' DPR,
                             'm' OI, 'H' index, '1' heartbeat request)
        [10:30] body
  * answer every heartbeat request with b'1' + uint16(0)

Differences from the SDK: asyncio instead of threads, a real byte buffer
(the SDK's partial-frame handling is broken), automatic reconnect with
backoff, and re-registration of all scrips after reconnect.
"""

from __future__ import annotations

import asyncio
import logging
import struct
import time
from typing import Callable, Dict, Iterable, Optional, Set, Tuple

import websockets

from app.core.config import settings

logger = logging.getLogger(__name__)

PACKET = 30
_EPOCH_1980 = 315532800  # 1980-01-01 00:00:00 UTC in unix seconds

# exchange name -> (exchange char on the wire, segment char)
_EXCH = {
    "NSE": ("N", "C"),
    "BSE": ("B", "C"),
    "NSEFO": ("N", "D"),
    "BSEFO": ("G", "D"),
    "MCX": ("M", "D"),
    "NSECD": ("C", "D"),
    "NCDEX": ("D", "D"),
}


def login_packet(client_code: str, version: str = "VER 2.0") -> bytes:
    cc = client_code.encode()
    return struct.pack(
        "=cHB15sB30sBBBB10sBBBBB45s",
        b"Q", 111, len(cc), cc.ljust(15), len(cc), cc.ljust(30),
        1, 1, 1, len(version), version.encode().ljust(10),
        0, 0, 0, 0, 1, b" " * 45,
    )


def register_packet(exchange: str, token: int, add: bool = True) -> bytes:
    exch_c, seg_c = _EXCH[exchange.upper()]
    return struct.pack("=cHcciB", b"D", 7, exch_c.encode(), seg_c.encode(), int(token), 1 if add else 0)


HEARTBEAT_REPLY = struct.pack("=cH", b"1", 0)


def parse_record(rec: bytes) -> Optional[Tuple[str, int, int, str, Dict[str, float]]]:
    """Returns (exchange_char, scrip, unix_time, msg_type, fields) or None."""
    if len(rec) != PACKET:
        return None
    exch = chr(rec[0])
    scrip, t = struct.unpack_from("<ii", rec, 1)
    mtype = chr(rec[9])
    body = rec[10:30]
    unix_t = t + _EPOCH_1980
    f: Dict[str, float] = {}
    if mtype == "A":
        rate, qty, cum, atp, oi = struct.unpack("<fiifi", body)
        f = {"l": round(rate, 2), "lq": qty, "v": cum, "atp": round(atp, 2), "oi": oi}
    elif mtype in "BCDEF" and mtype != "":
        lvl = "BCDEF".index(mtype) + 1
        br, bq, bo, ar, aq, ao = struct.unpack("<fihfih", body)
        if lvl == 1:
            f = {"b": round(br, 2), "bq": bq, "a": round(ar, 2), "aq": aq}
        else:
            f = {}  # deeper levels ignored for now
    elif mtype == "G":
        o, h, lo, pc, _ = struct.unpack("<ffffi", body)
        f = {"o": round(o, 2), "h": round(h, 2), "lo": round(lo, 2), "c": round(pc, 2)}
    elif mtype == "W":
        up, dn = struct.unpack_from("<ff", body)
        f = {"uc": round(up, 2), "lc": round(dn, 2)}
    elif mtype == "m":
        oi, oih, oil = struct.unpack_from("<iii", body)
        f = {"oi": oi}
    elif mtype == "H":
        (rate,) = struct.unpack_from("<f", body)
        f = {"l": round(rate, 2)}
    return exch, scrip, unix_t, mtype, f


class MarketFeed:
    def __init__(self, on_tick: Callable[[str, Dict[str, float]], None]):
        self.on_tick = on_tick
        self._client_code: Optional[str] = None
        self._proxy_url: Optional[str] = None
        self._wanted: Set[str] = set()
        self._registered: Set[str] = set()
        self._wire_to_key: Dict[Tuple[str, int], str] = {}
        self._ws = None
        self._task: Optional[asyncio.Task] = None
        self._buf = bytearray()
        self._changed = asyncio.Event()
        self.status = "off"
        self.last_msg = 0.0

    # ── public API ──
    @property
    def account(self) -> Optional[str]:
        return self._client_code

    def set_account(self, client_code: Optional[str], proxy_url: Optional[str] = None) -> None:
        if client_code != self._client_code or (proxy_url or None) != self._proxy_url:
            self._client_code = client_code
            self._proxy_url = proxy_url or None
            self._kick(reconnect=True)

    def set_wanted(self, keys: Iterable[str]) -> None:
        new = {k for k in keys if self._valid(k)}
        if new != self._wanted:
            self._wanted = new
            self._kick()

    def start(self) -> None:
        if not self._task:
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None
        await self._close()

    # ── internals ──
    @staticmethod
    def _valid(key: str) -> bool:
        try:
            ex, tok = key.split(":")
            return ex in _EXCH and int(tok) > 0
        except ValueError:
            return False

    def _kick(self, reconnect: bool = False) -> None:
        if reconnect:
            self._registered.clear()
            if self._ws is not None:
                asyncio.get_event_loop().create_task(self._close())
        self._changed.set()

    async def _close(self) -> None:
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass

    async def _sync_registrations(self) -> None:
        if self._ws is None:
            return
        to_add = self._wanted - self._registered
        to_del = self._registered - self._wanted
        for key in to_del:
            ex, tok = key.split(":")
            await self._ws.send(register_packet(ex, int(tok), add=False))
            self._registered.discard(key)
        for key in to_add:
            ex, tok = key.split(":")
            await self._ws.send(register_packet(ex, int(tok), add=True))
            self._registered.add(key)
            self._wire_to_key[(_EXCH[ex][0], int(tok))] = key
        if to_add or to_del:
            logger.info("feed: %d scrips registered (+%d −%d)", len(self._registered), len(to_add), len(to_del))

    async def _run(self) -> None:
        backoff = 1.0
        while True:
            if not self._client_code or not self._wanted:
                self.status = "idle"
                self._changed.clear()
                await self._changed.wait()
                continue
            try:
                self.status = "connecting"
                async with websockets.connect(settings.MOFSL_FEED_URL, ping_interval=None, max_size=2**22,
                                              open_timeout=15, proxy=self._proxy_url) as ws:
                    self._ws = ws
                    self._buf.clear()
                    self._registered.clear()
                    await ws.send(login_packet(self._client_code))
                    await self._sync_registrations()
                    self.status = "live"
                    backoff = 1.0
                    self.last_msg = time.time()
                    await self._pump(ws)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("feed disconnected: %s", exc)
            finally:
                self._ws = None
            self.status = "reconnecting"
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30)

    async def _pump(self, ws) -> None:
        while True:
            if self._changed.is_set():
                self._changed.clear()
                if not self._wanted or self._ws is None:
                    return  # idle / account changed → outer loop decides
                await self._sync_registrations()
            try:
                msg = await asyncio.wait_for(ws.recv(), timeout=1.0)
            except asyncio.TimeoutError:
                if time.time() - self.last_msg > 45:  # server heartbeats ~every 30s
                    raise ConnectionError("feed silent for 45s")
                continue
            self.last_msg = time.time()
            if isinstance(msg, str):
                msg = msg.encode("latin-1", "ignore")
            self._buf.extend(msg)
            await self._drain(ws)

    async def _drain(self, ws) -> None:
        n = len(self._buf) - (len(self._buf) % PACKET)
        if n <= 0:
            return
        chunk, self._buf = bytes(self._buf[:n]), self._buf[n:]
        for i in range(0, n, PACKET):
            parsed = parse_record(chunk[i:i + PACKET])
            if not parsed:
                continue
            exch, scrip, unix_t, mtype, fields = parsed
            if mtype == "1":
                await ws.send(HEARTBEAT_REPLY)
                continue
            if not fields:
                continue
            key = self._wire_to_key.get((exch, scrip))
            if key is None:
                if mtype == "H":
                    key = f"IDX:{exch}:{scrip}"
                else:
                    continue
            fields["t"] = unix_t
            self.on_tick(key, fields)
