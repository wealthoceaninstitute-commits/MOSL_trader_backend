from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, Field


class MofslClientCreate(BaseModel):
    name: str
    client_id: str
    api_key: str
    api_secret: str
    totp_secret: Optional[str] = None
    password_hash: str = Field(..., description="Trading password (stored for auto-login)")
    two_fa: Optional[str] = None
    capital: float = 0.0
    qty_multiplier: float = 1.0
    copy_enabled: bool = True


class MofslClientUpdate(BaseModel):
    """Blank / missing secret fields leave the stored value unchanged."""
    name: Optional[str] = None
    client_id: Optional[str] = None
    api_key: Optional[str] = None
    api_secret: Optional[str] = None
    totp_secret: Optional[str] = None
    password_hash: Optional[str] = None
    two_fa: Optional[str] = None
    capital: Optional[float] = None
    qty_multiplier: Optional[float] = None
    copy_enabled: Optional[bool] = None
    is_active: Optional[bool] = None


class MofslClientOut(BaseModel):
    """Never returns secrets to the browser."""
    id: int
    user_id: int
    name: str
    client_id: str
    api_key_hint: str = ""
    has_api_secret: bool = False
    has_totp: bool = False
    has_password: bool = False
    has_two_fa: bool = False
    capital: float
    qty_multiplier: float
    copy_enabled: bool
    is_active: bool
    is_live: bool
    token_expiry: Optional[datetime] = None
    created_at: datetime
    stream: str = "off"
    available_margin: Optional[float] = None
    # static-IP proxy (password never returned)
    proxy_enabled: bool = False
    proxy_scheme: str = "https"
    proxy_host: Optional[str] = None
    proxy_port: Optional[int] = None
    proxy_username: Optional[str] = None
    has_proxy_password: bool = False
    proxy_ip: Optional[str] = None
    proxy_checked_at: Optional[datetime] = None

    @classmethod
    def build(cls, c, stream: str = "off", margin: Optional[float] = None) -> "MofslClientOut":
        key = c.api_key or ""
        return cls(
            id=c.id, user_id=c.user_id, name=c.name, client_id=c.client_id,
            api_key_hint=(key[:4] + "…" + key[-3:]) if len(key) > 8 else ("set" if key else ""),
            has_api_secret=bool(c.api_secret), has_totp=bool(c.totp_secret),
            has_password=bool(c.password_hash), has_two_fa=bool(c.two_fa),
            capital=c.capital, qty_multiplier=c.qty_multiplier, copy_enabled=c.copy_enabled,
            is_active=c.is_active, is_live=c.is_live, token_expiry=c.token_expiry, created_at=c.created_at,
            stream=stream, available_margin=margin,
            proxy_enabled=bool(getattr(c, "proxy_enabled", False)), proxy_scheme=getattr(c, "proxy_scheme", None) or "https",
            proxy_host=getattr(c, "proxy_host", None), proxy_port=getattr(c, "proxy_port", None),
            proxy_username=getattr(c, "proxy_username", None), has_proxy_password=bool(getattr(c, "proxy_password", None)),
            proxy_ip=getattr(c, "proxy_ip", None), proxy_checked_at=_utc(getattr(c, "proxy_checked_at", None)),
        )


def _utc(v):
    from datetime import timezone
    return v.replace(tzinfo=timezone.utc) if isinstance(v, datetime) and v.tzinfo is None else v


class ProxyIn(BaseModel):
    enabled: bool = True
    scheme: str = Field("https", pattern="^(http|https)$")
    host: str = Field("", max_length=255)
    port: Optional[int] = Field(443, ge=1, le=65535)
    username: Optional[str] = Field(None, max_length=255)
    password: Optional[str] = Field(None, max_length=255, description="Blank keeps the saved password")

    def clean_host(self) -> str:
        h = (self.host or "").strip()
        for pre in ("https://", "http://"):
            if h.lower().startswith(pre):
                h = h[len(pre):]
        return h.split("/")[0].split(":")[0]


class ClientBrief(BaseModel):
    id: int
    name: str
    client_id: str
    is_live: bool

    model_config = {"from_attributes": True}


class ClientGroupCreate(BaseModel):
    name: str
    multiplier: float = 1.0
    member_ids: List[int] = []


class ClientGroupOut(BaseModel):
    id: int
    user_id: int
    name: str
    multiplier: float
    members: List[ClientBrief] = []
    created_at: datetime


class CopyChildIn(BaseModel):
    client_id: int
    multiplier: float = Field(1.0, gt=0, le=100)


class CopySetupIn(BaseModel):
    name: str
    master_client_id: int
    children: List[CopyChildIn]
    enabled: Optional[bool] = None


class CopySetupOut(BaseModel):
    id: int
    name: str
    master_client_id: int
    enabled: bool
    children: List[CopyChildIn]
    created_at: datetime
