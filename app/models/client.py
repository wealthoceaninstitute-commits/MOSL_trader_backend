from datetime import date, datetime, timezone
from typing import Optional

from sqlalchemy import (
    Boolean, Date, DateTime, Float, ForeignKey, Index, Integer, PrimaryKeyConstraint, String, Text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class MofslClient(Base):
    __tablename__ = "mofsl_clients"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    client_id: Mapped[str] = mapped_column(String(100), nullable=False)
    api_key: Mapped[str] = mapped_column(String(255), nullable=False)
    api_secret: Mapped[str] = mapped_column(String(255), nullable=False)
    totp_secret: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # NOTE: despite the name this holds the trading password (needed for auto login).
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    two_fa: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    capital: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    auth_token: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    access_token: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    token_expiry: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_live: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    copy_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    qty_multiplier: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)

    # ── Static-IP proxy (per account). All MOFSL traffic for this account —
    #    REST, order-status socket, market feed — leaves from the proxy's IP.
    proxy_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    proxy_scheme: Mapped[str] = mapped_column(String(10), default="https", nullable=False)
    proxy_host: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    proxy_port: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    proxy_username: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    proxy_password: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    proxy_ip: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)          # exit IP seen by the last test
    proxy_checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class ClientGroup(Base):
    __tablename__ = "client_groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    multiplier: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)


class GroupMember(Base):
    __tablename__ = "group_members"
    __table_args__ = (PrimaryKeyConstraint("group_id", "client_id"),)

    group_id: Mapped[int] = mapped_column(Integer, ForeignKey("client_groups.id", ondelete="CASCADE"), nullable=False)
    client_id: Mapped[int] = mapped_column(Integer, ForeignKey("mofsl_clients.id", ondelete="CASCADE"), nullable=False)


class CopySetup(Base):
    """Master → children mirroring. When the master account gets a fill
    (from any source: this app, MO app, web), children get a MARKET order."""

    __tablename__ = "copy_setups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    master_client_id: Mapped[int] = mapped_column(Integer, ForeignKey("mofsl_clients.id", ondelete="CASCADE"), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)


class CopySetupChild(Base):
    __tablename__ = "copy_setup_children"
    __table_args__ = (PrimaryKeyConstraint("setup_id", "client_id"),)

    setup_id: Mapped[int] = mapped_column(Integer, ForeignKey("copy_setups.id", ondelete="CASCADE"), nullable=False)
    client_id: Mapped[int] = mapped_column(Integer, ForeignKey("mofsl_clients.id", ondelete="CASCADE"), nullable=False)
    multiplier: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)


class CopyTradeLog(Base):
    __tablename__ = "copy_trade_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    source_client_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    target_client_id: Mapped[int] = mapped_column(Integer, nullable=False)
    symbol: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    action: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    order_type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    qty: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="PENDING", nullable=False)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)


class WatchItem(Base):
    __tablename__ = "watch_items"
    __table_args__ = (PrimaryKeyConstraint("user_id", "exchange", "token"),)

    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    exchange: Mapped[str] = mapped_column(String(10), nullable=False)
    token: Mapped[int] = mapped_column(Integer, nullable=False)
    symbol: Mapped[str] = mapped_column(String(120), nullable=False)
    lot_size: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    position: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class Symbol(Base):
    """Scrip master, loaded daily from MOFSL getscripmastercsv."""

    __tablename__ = "symbols"
    __table_args__ = (
        PrimaryKeyConstraint("exchange", "token"),
        Index("ix_symbols_exch_sym", "exchange", "symbol"),
    )

    exchange: Mapped[str] = mapped_column(String(10), nullable=False)
    token: Mapped[int] = mapped_column(Integer, nullable=False)
    symbol: Mapped[str] = mapped_column(String(60), nullable=False)       # upper-cased short name
    name: Mapped[str] = mapped_column(String(160), nullable=False)        # upper-cased full scrip name
    instrument: Mapped[str] = mapped_column(String(20), default="", nullable=False)
    expiry: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)   # ISO yyyy-mm-dd
    strike: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    option_type: Mapped[str] = mapped_column(String(4), default="", nullable=False)
    lot_size: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    tick_size: Mapped[float] = mapped_column(Float, default=0.05, nullable=False)
    isin: Mapped[str] = mapped_column(String(20), default="", nullable=False)


class AppMeta(Base):
    __tablename__ = "app_meta"

    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)


class GttRule(Base):
    """Good-Till-Triggered order, run by AutoTrader (MOFSL OpenAPI has no GTT).

    kind = "single": one trigger. kind = "oco": two triggers (e.g. stop-loss
    below and target above); the first to hit fires, the other is dropped.
    Each leg fires when the live price crosses its trigger in the direction
    recorded at creation (dir "above": LTP >= trigger, "below": LTP <= trigger).
    """

    __tablename__ = "gtt_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    exchange: Mapped[str] = mapped_column(String(10), nullable=False)
    token: Mapped[int] = mapped_column(Integer, nullable=False)
    symbol: Mapped[str] = mapped_column(String(120), nullable=False)
    lot_size: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    side: Mapped[str] = mapped_column(String(4), nullable=False)
    product: Mapped[str] = mapped_column(String(20), nullable=False)
    kind: Mapped[str] = mapped_column(String(8), default="single", nullable=False)
    accounts_json: Mapped[str] = mapped_column(Text, nullable=False)        # [{"client_id": 1, "lots": 2}, ...]

    trigger1: Mapped[float] = mapped_column(Float, nullable=False)
    dir1: Mapped[str] = mapped_column(String(6), nullable=False)
    order_type1: Mapped[str] = mapped_column(String(10), default="LIMIT", nullable=False)
    price1: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    trigger2: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    dir2: Mapped[Optional[str]] = mapped_column(String(6), nullable=True)
    order_type2: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    price2: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    ltp_at_create: Mapped[float] = mapped_column(Float, nullable=False)
    status: Mapped[str] = mapped_column(String(12), default="active", nullable=False, index=True)
    #   active | triggering | triggered | partial | failed | cancelled | expired
    expires_on: Mapped[date] = mapped_column(Date, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    triggered_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    triggered_leg: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    trigger_ltp: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    results_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
