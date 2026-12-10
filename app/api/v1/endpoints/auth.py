import logging
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.security import (
    blocked_exception, decode_token, get_current_user, get_password_hash, reset_token_for, token_for, verify_password,
)
from app.models.user import User
from app.schemas.user import (
    ChangePasswordIn, ForgotPasswordIn, ResetPasswordIn, Token, UserCreate, UserLogin, UserOut,
)
from app.services.mailer import send_mail

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["auth"])


@router.get("/config")
async def public_config():
    """What the login screen should offer."""
    return {"registration": settings.ALLOW_REGISTRATION, "email_reset": settings.email_enabled,
            "support_contact": settings.SUPPORT_CONTACT, "trial_days": settings.TRIAL_DAYS}


@router.post("/register", response_model=Token, status_code=status.HTTP_201_CREATED)
async def register(payload: UserCreate, db: AsyncSession = Depends(get_db)):
    if not settings.ALLOW_REGISTRATION:
        raise HTTPException(status_code=403, detail="Sign-up is closed. Ask your administrator for a login.")
    email = payload.email.lower()
    if (await db.execute(select(User).where(func.lower(User.email) == email))).scalar_one_or_none():
        raise HTTPException(status_code=400, detail="This email already has a login")
    first_user = (await db.execute(select(func.count()).select_from(User))).scalar_one() == 0
    user = User(
        email=email, password_hash=get_password_hash(payload.password), name=payload.name.strip(),
        is_admin=first_user or email in settings.admin_emails,
        paid_until=None if first_user or settings.TRIAL_DAYS <= 0 else date.today() + timedelta(days=settings.TRIAL_DAYS),
        plan="Trial" if not first_user and settings.TRIAL_DAYS > 0 else None,
        last_login_at=datetime.now(timezone.utc),
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return Token(access_token=token_for(user))


@router.post("/login", response_model=Token)
async def login(payload: UserLogin, db: AsyncSession = Depends(get_db)):
    user = (await db.execute(select(User).where(func.lower(User.email) == payload.email.lower()))).scalar_one_or_none()
    if not user or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Email or password is wrong", headers={"WWW-Authenticate": "Bearer"})
    reason = user.block_reason()
    if reason:
        raise blocked_exception(reason, user)
    user.last_login_at = datetime.now(timezone.utc)
    await db.commit()
    return Token(access_token=token_for(user))


@router.get("/me", response_model=UserOut)
async def me(current_user: User = Depends(get_current_user)):
    return current_user


@router.post("/change-password", response_model=Token)
async def change_password(body: ChangePasswordIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not verify_password(body.current_password, user.password_hash):
        raise HTTPException(status_code=400, detail="Current password is wrong")
    user.password_hash = get_password_hash(body.new_password)
    user.token_version = (user.token_version or 0) + 1   # sign out other devices
    user.must_change_password = False
    await db.commit()
    return Token(access_token=token_for(user))


@router.post("/forgot-password")
async def forgot_password(body: ForgotPasswordIn, db: AsyncSession = Depends(get_db)):
    """Always answers the same way, so it can't be used to discover emails."""
    if not settings.email_enabled:
        return {"email_reset": False, "message": "Ask your administrator to reset your password."}
    user = (await db.execute(select(User).where(func.lower(User.email) == body.email.lower()))).scalar_one_or_none()
    if user and user.is_active:
        link = f"{settings.APP_URL.rstrip('/')}/reset-password?token={reset_token_for(user)}"
        await send_mail(user.email, "Reset your WOI AutoTrader password",
                        f"Hi {user.name},\n\nUse this link within 30 minutes to set a new password:\n{link}\n\n"
                        "If you didn't ask for this, ignore this email. Your password stays the same.\n")
    return {"email_reset": True, "message": "If that email has a login, a reset link is on its way. It works for 30 minutes."}


@router.post("/reset-password", response_model=Token)
async def reset_password(body: ResetPasswordIn, db: AsyncSession = Depends(get_db)):
    payload = decode_token(body.token, purpose="reset")
    bad = HTTPException(status_code=400, detail="This reset link has expired or was already used. Request a new one.")
    if not payload:
        raise bad
    user = await db.get(User, int(payload.get("sub", 0)))
    if not user or int(payload.get("tv", -1)) != (user.token_version or 0):
        raise bad
    reason = user.block_reason()
    if reason == "disabled":
        raise blocked_exception(reason, user)
    user.password_hash = get_password_hash(body.new_password)
    user.token_version = (user.token_version or 0) + 1   # link becomes single-use
    user.must_change_password = False
    await db.commit()
    if reason:
        raise blocked_exception(reason, user)  # password changed, but subscription still blocks sign-in
    return Token(access_token=token_for(user))
