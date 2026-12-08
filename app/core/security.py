import re
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.models.user import User

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
bearer_scheme = HTTPBearer(auto_error=False)

ALGORITHM = "HS256"

_PHONE_SEPARATORS = re.compile(r"[\s().\-]")
_E164_PATTERN = re.compile(r"^\+[1-9]\d{7,14}$", re.ASCII)
_INDIAN_E164_PATTERN = re.compile(r"^\+91[6-9]\d{9}$", re.ASCII)
_INDIAN_10_DIGIT_PATTERN = re.compile(r"^[6-9]\d{9}$", re.ASCII)
_INDIAN_TRUNK_PREFIX_PATTERN = re.compile(r"^0[6-9]\d{9}$", re.ASCII)
_INDIAN_COUNTRY_PREFIX_PATTERN = re.compile(r"^91[6-9]\d{9}$", re.ASCII)
_INVALID_PHONE_DETAIL = "Please enter a valid mobile number with country code."


def _invalid_phone() -> HTTPException:
    return HTTPException(
        status_code=422,
        detail=_INVALID_PHONE_DETAIL,
    )


def normalize_phone(phone: str) -> str:
    """Validate a phone number and return its canonical E.164 form.

    Numbers with a leading ``+`` must be valid E.164; Indian (``+91``) numbers
    additionally require an exact 10-digit mobile starting with 6-9. Bare
    numbers are accepted only in the Indian local, trunk (0...) or ``91...``
    forms and are normalised to ``+91``.
    """
    cleaned = _PHONE_SEPARATORS.sub("", phone)

    if cleaned.startswith("+"):
        if not _E164_PATTERN.fullmatch(cleaned):
            raise _invalid_phone()
        if cleaned.startswith("+91") and not _INDIAN_E164_PATTERN.fullmatch(cleaned):
            raise _invalid_phone()
        return cleaned

    if _INDIAN_10_DIGIT_PATTERN.fullmatch(cleaned):
        return "+91" + cleaned
    if _INDIAN_TRUNK_PREFIX_PATTERN.fullmatch(cleaned):
        return "+91" + cleaned[1:]
    if _INDIAN_COUNTRY_PREFIX_PATTERN.fullmatch(cleaned):
        return "+" + cleaned
    raise _invalid_phone()


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)


def create_access_token(data: dict[str, Any], expires_delta: timedelta | None = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (
        expires_delta if expires_delta is not None else timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=ALGORITHM)


def decode_access_token(token: str, verify_exp: bool = True) -> dict[str, Any]:
    """Decode and verify a signed token, optionally ignoring its expiry.

    The booking checkout passes an expired-but-signature-valid WhatsApp link so
    a customer who opened a valid link and then clicked Confirm after the link's
    short TTL is never kicked out mid-payment.
    """
    try:
        payload = jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=[ALGORITHM],
            options={"verify_exp": verify_exp},
        )
    except JWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        ) from exc

    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token payload",
        )
    return payload


def get_optional_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User | None:
    """Resolve a bearer token when present; otherwise treat the caller as anonymous."""
    if credentials is None or not credentials.credentials:
        return None
    try:
        payload = decode_access_token(credentials.credentials)
    except HTTPException:
        return None
    if payload.get("purpose") not in (None, "access"):
        return None
    subject = payload.get("sub")
    if subject is None:
        return None
    try:
        user_id = int(subject)
    except (TypeError, ValueError):
        return None
    user = db.get(User, user_id)
    if user is None or not user.is_active:
        return None
    return user


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    if credentials is None or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
        )

    payload = decode_access_token(credentials.credentials)
    if payload.get("purpose") not in (None, "access"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token purpose",
        )
    subject = payload.get("sub")
    if subject is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token payload",
        )

    try:
        user_id = int(subject)
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token subject",
        ) from exc

    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is inactive",
        )
    return user
