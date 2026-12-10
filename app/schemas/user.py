from datetime import date, datetime
from typing import Optional

from datetime import timezone

from pydantic import BaseModel, EmailStr, Field, field_validator


class UserCreate(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=8)
    name: str = Field(..., min_length=1)


class UserLogin(BaseModel):
    email: EmailStr
    password: str


class UserOut(BaseModel):
    id: int
    email: str
    name: str
    is_active: bool
    is_admin: bool = False
    paid_until: Optional[date] = None
    plan: Optional[str] = None
    max_accounts: Optional[int] = None
    must_change_password: bool = False
    created_at: datetime

    model_config = {"from_attributes": True}

    @field_validator("created_at", "last_login_at", mode="after", check_fields=False)
    @classmethod
    def _aware(cls, v):
        """SQLite drops tz info; stored values are UTC, so say so explicitly."""
        return v.replace(tzinfo=timezone.utc) if isinstance(v, datetime) and v.tzinfo is None else v


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"


class ChangePasswordIn(BaseModel):
    current_password: str
    new_password: str = Field(..., min_length=8)


class ForgotPasswordIn(BaseModel):
    email: EmailStr


class ResetPasswordIn(BaseModel):
    token: str
    new_password: str = Field(..., min_length=8)


# ── admin ──
class AdminUserOut(UserOut):
    notes: Optional[str] = None
    last_login_at: Optional[datetime] = None
    status: str = "active"            # active | disabled | expired
    accounts: int = 0
    live_accounts: int = 0
    online: bool = False              # has the app open right now


class AdminUserCreate(BaseModel):
    email: EmailStr
    name: str = Field(..., min_length=1)
    password: Optional[str] = Field(None, min_length=8)   # blank = generate a temporary one
    paid_until: Optional[date] = None
    plan: Optional[str] = None
    max_accounts: Optional[int] = Field(None, ge=0)
    is_admin: bool = False
    notes: Optional[str] = None


class AdminUserUpdate(BaseModel):
    name: Optional[str] = None
    is_active: Optional[bool] = None
    is_admin: Optional[bool] = None
    paid_until: Optional[date] = None
    clear_paid_until: bool = False    # true = no expiry
    plan: Optional[str] = None
    max_accounts: Optional[int] = Field(None, ge=0)
    clear_max_accounts: bool = False  # true = unlimited
    notes: Optional[str] = None
