from datetime import date, datetime, timezone
from typing import Optional

from sqlalchemy import Boolean, Date, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False,
    )

    # ── v2: SaaS control (added to existing databases by app.core.migrate) ──
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    paid_until: Mapped[Optional[date]] = mapped_column(Date, nullable=True)       # None = no expiry
    plan: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    max_accounts: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # None = unlimited
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    token_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # bump = sign out everywhere
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # ── access rules ──
    def is_expired(self, today: Optional[date] = None) -> bool:
        if self.is_admin or self.paid_until is None:
            return False
        return self.paid_until < (today or date.today())

    def block_reason(self) -> Optional[str]:
        """None if the user may use the app, else 'disabled' or 'expired'."""
        if not self.is_active:
            return "disabled"
        if self.is_expired():
            return "expired"
        return None
