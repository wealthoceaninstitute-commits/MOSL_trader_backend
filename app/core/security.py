from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
bearer_scheme = HTTPBearer()

ALGORITHM = "HS256"


def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        return pwd_context.verify(plain_password, hashed_password)
    except ValueError:
        return False


def get_password_hash(password: str) -> str:
    return pwd_context.hash(password)


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (expires_delta or timedelta(days=settings.ACCESS_TOKEN_EXPIRE_DAYS))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=ALGORITHM)


def token_for(user) -> str:
    """Session token. `tv` must match user.token_version, so bumping the
    version (password reset, disable) signs the user out everywhere."""
    return create_access_token({"sub": str(user.id), "tv": user.token_version or 0})


def reset_token_for(user, minutes: int = 30) -> str:
    return create_access_token({"sub": str(user.id), "tv": user.token_version or 0, "purpose": "reset"},
                               expires_delta=timedelta(minutes=minutes))


def decode_token(token: str, purpose: Optional[str] = None) -> Optional[dict]:
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        return None
    if payload.get("purpose") != purpose:
        return None
    return payload


def blocked_message(reason: str, user=None) -> str:
    contact = f" Contact {settings.SUPPORT_CONTACT}." if settings.SUPPORT_CONTACT else " Contact your administrator."
    if reason == "expired":
        when = user.paid_until.strftime("%d %b %Y") if user is not None and user.paid_until else ""
        return f"Your subscription ended{' on ' + when if when else ''}.{contact}"
    return f"Your access has been turned off.{contact}"


def blocked_exception(reason: str, user=None) -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                         detail={"code": f"account_{reason}", "message": blocked_message(reason, user)})


async def user_from_token(db: AsyncSession, token: str):
    """Returns (user, None) or (None|user, reason) where reason is invalid/disabled/expired."""
    from app.models.user import User

    payload = decode_token(token)
    if not payload:
        return None, "invalid"
    try:
        uid = int(payload.get("sub"))
    except (TypeError, ValueError):
        return None, "invalid"
    user = (await db.execute(select(User).where(User.id == uid))).scalar_one_or_none()
    if user is None or int(payload.get("tv", 0)) != (user.token_version or 0):
        return None, "invalid"
    reason = user.block_reason()
    return (user, reason) if reason else (user, None)


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
):
    user, reason = await user_from_token(db, credentials.credentials)
    if reason == "invalid" or user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Could not validate credentials",
                            headers={"WWW-Authenticate": "Bearer"})
    if reason:
        raise blocked_exception(reason, user)
    return user


async def get_current_admin(user=Depends(get_current_user)):
    if not user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admins only")
    return user
