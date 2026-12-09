"""
Scrip master: daily download of MOFSL getscripmastercsv per exchange into
the `symbols` table, plus a fast ranked search for the order ticket.

CSV columns (MOFSL docs): exchange, exchangename, scripcode, scripname,
marketlot, scripshortname, issuspended, instrumentname, expirydate,
strikeprice, optiontype, markettype, foexposurepercent, ticksize,
scripisinno, indicesidentifier, isbanscrip, scripfullname, facevalue,
calevel, maxqtyperorder
"""

from __future__ import annotations

import csv
import io
import logging
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy import delete, func, insert, select, text

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.client import AppMeta, Symbol
from app.services.mofsl_client import http

logger = logging.getLogger(__name__)

_DERIV = {"NSEFO", "BSEFO", "MCX", "NSECD", "NCDEX"}
_EPOCH_1980 = datetime(1980, 1, 1)


def _f(v: Any, d: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def _expiry(v: Any) -> Optional[str]:
    s = str(v or "").strip()
    if not s or s in ("0", "-"):
        return None
    for fmt in ("%d-%b-%Y", "%d%b%Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d %b %Y", "%Y%m%d",
                "%d-%b-%Y %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    if s.isdigit():  # seconds since 1980 (exchange convention) or unix seconds
        n = int(s)
        try:
            d = (_EPOCH_1980 + timedelta(seconds=n)).date() if n < 1_500_000_000 else datetime.utcfromtimestamp(n).date()
            return d.isoformat()
        except (OverflowError, ValueError):
            return None
    return None


def _row(exchange: str, r: Dict[str, str]) -> Optional[Dict[str, Any]]:
    token = int(_f(r.get("scripcode")))
    if not token or str(r.get("issuspended", "")).strip().upper() in ("1", "Y", "TRUE"):
        return None
    short = (r.get("scripshortname") or r.get("scripname") or "").strip().upper()
    full = (r.get("scripname") or r.get("scripfullname") or short).strip().upper()
    expiry = _expiry(r.get("expirydate")) if exchange in _DERIV else None
    if expiry and expiry < date.today().isoformat():
        return None  # expired contract
    return {
        "exchange": exchange,
        "token": token,
        "symbol": short[:60],
        "name": full[:160],
        "instrument": (r.get("instrumentname") or "").strip().upper()[:20],
        "expiry": expiry,
        "strike": _f(r.get("strikeprice")),
        "option_type": (r.get("optiontype") or "").strip().upper()[:4] if exchange in _DERIV else "",
        "lot_size": max(int(_f(r.get("marketlot"), 1)), 1),
        "tick_size": _f(r.get("ticksize"), 0.05) or 0.05,
        "isin": (r.get("scripisinno") or "").strip()[:20],
    }


async def load_exchange(exchange: str) -> int:
    resp = await http().get(settings.MOFSL_SCRIP_MASTER_URL, params={"name": exchange}, timeout=120.0)
    resp.raise_for_status()
    reader = csv.DictReader(io.StringIO(resp.text))
    reader.fieldnames = [(f or "").strip().lower() for f in (reader.fieldnames or [])]
    rows = [x for x in (_row(exchange, r) for r in reader) if x]
    if not rows:
        logger.warning("scrip master %s: 0 rows (columns: %s)", exchange, reader.fieldnames)
        return 0
    # de-duplicate on primary key
    rows = list({(r["exchange"], r["token"]): r for r in rows}.values())
    async with AsyncSessionLocal() as db:
        await db.execute(delete(Symbol).where(Symbol.exchange == exchange))
        for i in range(0, len(rows), 5000):
            await db.execute(insert(Symbol), rows[i:i + 5000])
        await db.commit()
    logger.info("scrip master %s: %d rows", exchange, len(rows))
    return len(rows)


async def refresh_all(force: bool = False) -> Dict[str, Any]:
    today = date.today().isoformat()
    async with AsyncSessionLocal() as db:
        meta = await db.get(AppMeta, "scrips_loaded_on")
        have = (await db.execute(select(func.count()).select_from(Symbol))).scalar_one()
    if not force and meta and meta.value == today and have:
        return {"skipped": True, "rows": have}
    out: Dict[str, Any] = {}
    for ex in settings.scrip_exchanges:
        try:
            out[ex] = await load_exchange(ex)
        except Exception as exc:  # noqa: BLE001
            logger.error("scrip master %s failed: %s", ex, exc)
            out[ex] = f"error: {exc}"
    if any(isinstance(v, int) and v > 0 for v in out.values()):
        async with AsyncSessionLocal() as db:
            m = await db.get(AppMeta, "scrips_loaded_on")
            if m:
                m.value = today
            else:
                db.add(AppMeta(key="scrips_loaded_on", value=today))
            await db.commit()
    return out


def label(s: Symbol) -> str:
    if s.expiry:
        d = datetime.fromisoformat(s.expiry).strftime("%d %b %y").upper()
        parts = [s.symbol, d]
        if s.strike:
            parts.append(f"{s.strike:g}")
        if s.option_type in ("CE", "PE"):
            parts.append(s.option_type)
        elif s.instrument.startswith("FUT"):
            parts.append("FUT")
        return " ".join(parts)
    return s.symbol


def to_dict(s: Symbol) -> Dict[str, Any]:
    return {
        "exchange": s.exchange, "token": s.token, "symbol": s.symbol, "label": label(s), "name": s.name,
        "instrument": s.instrument, "expiry": s.expiry, "strike": s.strike, "option_type": s.option_type,
        "lot_size": s.lot_size, "tick_size": s.tick_size, "key": f"{s.exchange}:{s.token}",
    }


async def search(q: str, exchange: Optional[str] = None, limit: int = 25) -> List[Dict[str, Any]]:
    """Every word must match; exact/prefix symbol hits rank first, then nearest expiry, then strike."""
    words = [w for w in q.upper().replace("-", " ").split() if w][:5]
    if not words:
        return []
    head = words[0]
    clauses, params = [], {"head": head, "head_pfx": f"{head}%", "lim": limit}
    for i, w in enumerate(words):
        params[f"w{i}"] = f"%{w}%"
        clauses.append(f"(symbol LIKE :w{i} OR name LIKE :w{i} OR CAST(strike AS TEXT) LIKE :w{i} "
                       f"OR option_type = :e{i} OR instrument LIKE :w{i})")
        params[f"e{i}"] = w
    where = " AND ".join(clauses)
    if exchange:
        where += " AND exchange = :ex"
        params["ex"] = exchange.upper()
    sql = text(f"""
        SELECT * FROM symbols WHERE {where}
        ORDER BY
          CASE WHEN symbol = :head THEN 0 WHEN symbol LIKE :head_pfx THEN 1 ELSE 2 END,
          CASE WHEN expiry IS NULL THEN 0 ELSE 1 END,
          expiry, strike, exchange
        LIMIT :lim
    """)
    async with AsyncSessionLocal() as db:
        res = await db.execute(sql, params)
        out = []
        for row in res.mappings():
            s = Symbol(**{k: row[k] for k in row.keys()})
            out.append(to_dict(s))
        return out


async def lookup(exchange: str, token: int) -> Optional[Symbol]:
    async with AsyncSessionLocal() as db:
        return await db.get(Symbol, {"exchange": exchange.upper(), "token": int(token)})
