"""
Native async MOFSL OpenAPI client.

Why this replaces the vendored MOFSLOPENAPI SDK for REST calls:
  * The SDK opens a brand-new TCP+TLS connection for every request
    (requests.post with no Session). Here one pooled httpx.AsyncClient
    keeps connections alive, so calls after the first skip the handshake.
  * The SDK calls os.chdir() to write a log file on every request. chdir is
    process-wide, so under a thread pool it races with every other request.
  * Each SDK object looks up the public IP over HTTP in its constructor.
    We resolve identity headers once at startup.
  * No thread pool hop: calls are natively async.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import socket
import time
import uuid
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote

import httpx
import pyotp

from app.core.config import settings

logger = logging.getLogger(__name__)

# ────────────────────────── shared HTTP pool ──────────────────────────

_http: Optional[httpx.AsyncClient] = None
_proxied: Dict[str, httpx.AsyncClient] = {}
_identity: Dict[str, str] = {}

_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=40, keepalive_expiry=120)
_TIMEOUT = httpx.Timeout(10.0, connect=8.0)


def http(proxy_url: Optional[str] = None) -> httpx.AsyncClient:
    """One keep-alive pool for direct traffic and one per proxy."""
    global _http
    if proxy_url:
        c = _proxied.get(proxy_url)
        if c is None:
            c = httpx.AsyncClient(proxy=proxy_url, timeout=_TIMEOUT, limits=_LIMITS, trust_env=False)
            _proxied[proxy_url] = c
        return c
    if _http is None:
        _http = httpx.AsyncClient(timeout=_TIMEOUT, limits=_LIMITS)
    return _http


async def drop_proxy_pool(proxy_url: Optional[str]) -> None:
    c = _proxied.pop(proxy_url or "", None)
    if c is not None:
        await c.aclose()


async def close_http() -> None:
    global _http
    for c in list(_proxied.values()):
        await c.aclose()
    _proxied.clear()
    if _http is not None:
        await _http.aclose()
        _http = None


def build_proxy_url(scheme: str, host: str, port: Optional[int], username: Optional[str], password: Optional[str]) -> str:
    """e.g. https://user:pass@dc-mum-004.staticip.in:443 (credentials URL-encoded)."""
    scheme = (scheme or "https").lower()
    auth = ""
    if username:
        auth = quote(username, safe="") + (":" + quote(password, safe="") if password else "") + "@"
    return f"{scheme}://{auth}{host.strip()}" + (f":{int(port)}" if port else "")


def redact_proxy_url(url: Optional[str]) -> str:
    if not url:
        return ""
    return re.sub(r"//([^:@/]+)(:[^@/]*)?@", lambda m: f"//{m.group(1)}@", url)


async def test_proxy(proxy_url: str) -> Dict[str, Any]:
    """Exit IP through the proxy + whether MOFSL answers through it."""
    out: Dict[str, Any] = {"ok": False, "ip": None, "latency_ms": None, "mofsl_reachable": False, "error": None}
    async with httpx.AsyncClient(proxy=proxy_url, timeout=httpx.Timeout(12.0, connect=10.0), trust_env=False) as c:
        try:
            t0 = time.perf_counter()
            r = await c.get(settings.PROXY_IP_CHECK_URL)
            out["latency_ms"] = round((time.perf_counter() - t0) * 1000)
            if r.status_code == 407:
                raise httpx.ProxyError("407 Proxy Authentication Required")
            ip = ""
            try:
                ip = str(r.json().get("ip", "")).strip()
            except ValueError:
                ip = r.text.strip()
            if not re.fullmatch(r"[0-9a-fA-F:.]{3,45}", ip or ""):
                raise ValueError(f"unexpected answer from IP check: {r.text[:80]!r}")
            out["ip"] = ip
        except httpx.ProxyError as exc:
            out["error"] = f"Proxy refused the connection: {exc}. Check host, port, username and password."
            return out
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if "Name or service not known" in msg or "nodename nor servname" in msg or "getaddrinfo" in msg:
                out["error"] = "Couldn't find that proxy host. Check the host name for typos."
            elif "timed out" in msg.lower() or isinstance(exc, httpx.TimeoutException):
                out["error"] = "The proxy didn't answer in time. Check the host and port, or try again."
            elif "ssl" in msg.lower() or "certificate" in msg.lower():
                out["error"] = f"Secure connection to the proxy failed. Try scheme http if your provider says so. ({msg})"
            else:
                out["error"] = f"Could not get through the proxy: {msg}"
            return out
        try:
            await c.get(settings.MOFSL_BASE_URL.rstrip("/") + "/")
            out["mofsl_reachable"] = True  # any HTTP answer (even 404) means the tunnel to MOFSL works
        except Exception as exc:  # noqa: BLE001
            out["error"] = f"Proxy works but Motilal Oswal did not answer through it: {exc}"
            return out
    out["ok"] = True
    return out


async def init_identity() -> Dict[str, str]:
    """Resolve the identity headers once. Called from app startup."""
    public_ip = settings.STATIC_IP.strip()
    if not public_ip:
        try:
            r = await http().get("https://api.ipify.org", timeout=4.0)
            if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", r.text.strip()):
                public_ip = r.text.strip()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Public IP lookup failed (%s); set STATIC_IP in env", exc)
    local_ip = settings.LOCAL_IP.strip()
    if not local_ip:
        try:
            local_ip = socket.gethostbyname(socket.gethostname())
        except Exception:  # noqa: BLE001
            local_ip = "127.0.0.1"
    mac = settings.MAC_ADDRESS.strip() or ":".join(re.findall("..", "%012x" % uuid.getnode()))
    _identity.update(
        {
            "clientpublicip": public_ip or "1.2.3.4",
            "clientlocalip": local_ip,
            "macaddress": mac,
        }
    )
    logger.info("MOFSL identity: public=%s local=%s", _identity["clientpublicip"], local_ip)
    return _identity


# ────────────────────────────── errors ──────────────────────────────


class MofslError(RuntimeError):
    def __init__(self, message: str, code: str = "", raw: Any = None):
        super().__init__(message)
        self.code = code
        self.raw = raw


# Error codes MOFSL uses for an expired / invalid session. When we see one,
# the session manager re-logs in once and retries.
SESSION_ERROR_HINTS = ("MO1001", "MO1002", "MO1004", "MO8050", "INVALID SESSION", "AUTHORIZATION", "TOKEN")


def is_session_error(exc: Exception) -> bool:
    text = f"{getattr(exc, 'code', '')} {exc}".upper()
    return any(h in text for h in SESSION_ERROR_HINTS)


# ────────────────────────────── client ──────────────────────────────


class MofslClientService:
    """One instance per trading account. Holds that account's tokens."""

    def __init__(
        self,
        client_id: str,
        api_key: str,
        api_secret: str,
        totp_secret: Optional[str],
        password: str,
        two_fa: Optional[str],
        auth_token: str = "",
        access_token: str = "",
        proxy_url: Optional[str] = None,
        public_ip: Optional[str] = None,
    ):
        self.client_id = client_id
        self.api_key = api_key
        self.api_secret = api_secret
        self.totp_secret = totp_secret
        self._password = password
        self.two_fa = two_fa or ""
        self.base_url = settings.MOFSL_BASE_URL.rstrip("/")
        self.auth_token = auth_token
        self.access_token = access_token
        self._login_lock = asyncio.Lock()
        self.proxy_url = proxy_url or None
        self.public_ip = public_ip or None   # the proxy's exit IP, sent as clientpublicip

    # ── transport ────────────────────────────────────────────────────
    def _headers(self) -> Dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": self.auth_token,
            "User-Agent": "MOSL/V.1.1.0",
            "apikey": self.api_key,
            "apisecretkey": self.api_secret,
            "accesstoken": self.access_token,
            "sourceid": settings.MOFSL_SOURCE_ID,
            "vendorinfo": self.client_id,
            "osname": "Ubuntu 22.04 LTS",
            "osversion": "22.04",
            "installedappid": "woi-autotrader",
            "devicemodel": "Server",
            "manufacturer": "unknown",
            "productname": settings.MOFSL_PRODUCT_NAME,
            "productversion": settings.MOFSL_PRODUCT_VERSION,
            "latitude": "0.0000",
            "longitude": "0.0000",
            "sdkversion": "Python 5.0",
            **(_identity or {"clientpublicip": "1.2.3.4", "clientlocalip": "127.0.0.1", "macaddress": "00:00:00:00:00:00"}),
            **({"clientpublicip": self.public_ip} if self.public_ip else {}),
        }

    async def _post(self, path: str, body: Dict[str, Any], *, check: bool = True) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        try:
            resp = await http(self.proxy_url).post(url, headers=self._headers(), json=body)
        except httpx.ProxyError as exc:
            raise MofslError(f"Static IP proxy error ({redact_proxy_url(self.proxy_url)}): {exc}") from exc
        except httpx.HTTPError as exc:
            raise MofslError(f"Network error calling MOFSL {path}: {exc}") from exc
        try:
            data = resp.json()
        except ValueError:
            raise MofslError(f"MOFSL {path} returned non-JSON (HTTP {resp.status_code}): {resp.text[:200]}")
        if not isinstance(data, dict):
            data = {"status": "ERROR", "message": str(data)}
        if check and str(data.get("status", "")).upper() != "SUCCESS":
            raise MofslError(data.get("message") or str(data), str(data.get("errorcode") or ""), data)
        return data

    # ── auth ─────────────────────────────────────────────────────────
    async def login(self) -> Tuple[str, str]:
        async with self._login_lock:
            totp = pyotp.TOTP(self.totp_secret).now() if self.totp_secret else ""
            checksum = hashlib.sha256((self._password + self.api_key).encode()).hexdigest()
            self.auth_token = ""
            self.access_token = ""
            r1 = await self._post(
                "/rest/login/v7/authdirectapi",
                {"userid": self.client_id, "password": checksum, "2FA": self.two_fa, "totp": totp},
            )
            self.auth_token = r1.get("AuthToken") or ""
            if not self.auth_token:
                raise MofslError("MOFSL login returned no AuthToken", raw=r1)
            r2 = await self._post("/rest/login/v1/getaccesstoken", {"clientcode": ""})
            self.access_token = r2.get("accesstoken") or (r2.get("data") or {}).get("accesstoken", "")
            if not self.access_token:
                raise MofslError("MOFSL GetAccessToken returned no accesstoken", raw=r2)
            return self.auth_token, self.access_token

    async def logout(self) -> None:
        try:
            await self._post("/rest/login/v5/logout", {"clientcode": ""}, check=False)
        except MofslError:
            pass

    async def get_profile(self) -> Dict[str, Any]:
        return await self._post("/rest/login/v5/getprofile", {"clientcode": ""})

    # ── orders ───────────────────────────────────────────────────────
    async def place_order(self, order: Dict[str, Any]) -> Dict[str, Any]:
        body = {
            "clientcode": "",
            "exchange": order["exchange"],
            "symboltoken": int(order["symboltoken"]),
            "buyorsell": order["buyorsell"],
            "ordertype": order["ordertype"],
            "producttype": order["producttype"],
            "orderduration": order.get("orderduration", "DAY"),
            "price": float(order.get("price") or 0),
            "triggerprice": float(order.get("triggerprice") or 0),
            "quantityinlot": int(order["quantityinlot"]),
            "disclosedquantity": int(order.get("disclosedquantity") or 0),
            "amoorder": order.get("amoorder", "N"),
            "algoid": order.get("algoid", ""),
            "goodtilldate": order.get("goodtilldate", ""),
            "tag": (order.get("tag") or "WOI")[:20],
        }
        return await self._post("/rest/trans/v2/placeorder", body)

    async def modify_order(self, body: Dict[str, Any]) -> Dict[str, Any]:
        """body must contain uniqueorderid, newordertype, neworderduration, newprice,
        newtriggerprice, newquantityinlot, lastmodifiedtime, qtytradedtoday."""
        return await self._post("/rest/trans/v5/modifyorder", {"clientcode": "", **body})

    async def cancel_order(self, uniqueorderid: str) -> Dict[str, Any]:
        return await self._post("/rest/trans/v2/cancelorder", {"clientcode": "", "uniqueorderid": uniqueorderid})

    # ── books (check=False: an empty book comes back as FAILED/"no data") ──
    async def order_book(self) -> list:
        r = await self._post("/rest/book/v5/getorderbook", {"clientcode": "", "dateandtime": ""}, check=False)
        return _rows(r)

    async def trade_book(self) -> list:
        r = await self._post("/rest/book/v4/gettradebook", {"clientcode": ""}, check=False)
        return _rows(r)

    async def positions(self) -> list:
        r = await self._post("/rest/book/v4/getposition", {"clientcode": ""}, check=False)
        return _rows(r)

    async def holdings(self) -> list:
        r = await self._post("/rest/report/v3/getdpholding", {"clientcode": ""}, check=False)
        return _rows(r)

    async def margin_summary(self) -> list:
        r = await self._post("/rest/report/v3/getreportmarginsummary", {"clientcode": ""}, check=False)
        return _rows(r)

    # ── market data (REST fallback; live prices come from the feed) ──
    async def ltp(self, exchange: str, scripcode: int) -> Dict[str, Any]:
        r = await self._post("/rest/report/v3/getltpdata", {"clientcode": "", "exchange": exchange, "scripcode": int(scripcode)})
        data = r.get("data") or {}
        if isinstance(data, list):
            data = data[0] if data else {}
        # REST prices are in paise
        return {k: (float(data[k]) / 100 if k in data and data[k] not in (None, "") else None)
                for k in ("ltp", "open", "high", "low", "close")}


def _rows(resp: Dict[str, Any]) -> list:
    if str(resp.get("status", "")).upper() not in ("SUCCESS", ""):
        msg = str(resp.get("message", "")).lower()
        # "no data" style answers are an empty book, anything else is a real error
        if not any(s in msg for s in ("no data", "not found", "no record", "no position", "no order", "no holding")):
            raise MofslError(resp.get("message") or "MOFSL error", str(resp.get("errorcode") or ""), resp)
    data = resp.get("data")
    if isinstance(data, list):
        return [d for d in data if isinstance(d, dict)]
    if isinstance(data, dict):
        for k in ("orderbook", "orders", "data"):
            if isinstance(data.get(k), list):
                return data[k]
    return []
