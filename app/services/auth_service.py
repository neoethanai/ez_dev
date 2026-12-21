import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from fastapi import HTTPException, status
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import (
    create_access_token,
    hash_password,
    normalize_phone,
    verify_password,
)
from app.models.booking import Booking
from app.models.user import OTPCode, User
from app.models.venue import PaymentTransaction, Venue
from app.services import whatsapp_service

OTP_EXPIRY_MINUTES = 5
OTP_PHONE_LIMIT = 3
OTP_PHONE_WINDOW_MINUTES = 10
OTP_IP_LIMIT = 10
OTP_IP_WINDOW_HOURS = 1
OTP_COOLDOWN_SECONDS = 30
OTP_RATE_LIMIT_MESSAGE = "Too many OTP requests. Please wait a few minutes and try again."

OTP_PURPOSE = Literal["register", "reset_password", "venue_contact_phone"]
CONTACT_PHONE_OTP_PURPOSE = "venue_contact_phone"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _recent_otp_count(
    db: Session, *, phone: str | None = None, client_ip: str | None = None, window: timedelta
) -> int:
    """Count OTPs created in the trailing window for a phone or client IP."""
    filters = [OTPCode.created_at >= _utc_now() - window]
    if phone is not None:
        filters.append(OTPCode.phone == phone)
    if client_ip is not None:
        filters.append(OTPCode.client_ip == client_ip)
    stmt = select(func.count(OTPCode.id)).where(*filters)
    return int(db.scalar(stmt) or 0)


def _raise_rate_limit() -> None:
    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=OTP_RATE_LIMIT_MESSAGE,
    )


def _enforce_otp_limit(db: Session, phone: str, client_ip: str = "unknown") -> None:
    """Apply sliding-window limits and the short retry cooldown before sending an OTP."""
    if _recent_otp_count(
        db, phone=phone, window=timedelta(minutes=OTP_PHONE_WINDOW_MINUTES)
    ) >= OTP_PHONE_LIMIT:
        _raise_rate_limit()
    if _recent_otp_count(
        db, client_ip=client_ip, window=timedelta(hours=OTP_IP_WINDOW_HOURS)
    ) >= OTP_IP_LIMIT:
        _raise_rate_limit()

    last_created_at = db.scalar(
        select(OTPCode.created_at)
        .where(OTPCode.phone == phone)
        .order_by(OTPCode.created_at.desc())
        .limit(1)
    )
    if last_created_at is not None:
        if last_created_at.tzinfo is None:
            last_created_at = last_created_at.replace(tzinfo=timezone.utc)
        if (_utc_now() - last_created_at).total_seconds() < OTP_COOLDOWN_SECONDS:
            _raise_rate_limit()


def _token_response(user: User) -> dict[str, Any]:
    access_token = create_access_token({"sub": str(user.id), "role": user.role})
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "role": user.role,
        "requires_password_setup": user.hashed_password is None,
    }


def normalize_existing_user_phones(db: Session) -> int:
    """Bring legacy phone rows to the canonical +91 form exactly once.

    Erased accounts (``deleted_<id>``) and counter walk-in placeholders
    (``walkin_<id>``) are never touched. When a canonical row already exists,
    bookings, payments and venues are moved to
    it before the duplicate is removed, so no real data is discarded. Returns the
    number of rows renamed or merged.
    """
    legacy_users = db.execute(
        select(User).where(
            ~User.phone.startswith("deleted_", autoescape=True),
            ~User.phone.startswith("walkin_", autoescape=True),
        )
    ).scalars().all()

    changes = 0
    for user in legacy_users:
        canonical = normalize_phone(user.phone)
        if canonical == user.phone:
            continue

        canonical_user = db.execute(
            select(User).where(User.phone == canonical)
        ).scalars().first()
        if canonical_user is None:
            user.phone = canonical
            db.add(user)
            changes += 1
            continue

        for model, user_column in (
            (Booking, Booking.user_id),
            (PaymentTransaction, PaymentTransaction.user_id),
            (Venue, Venue.owner_id),
        ):
            db.execute(
                update(model)
                .where(user_column == user.id)
                .values({user_column: canonical_user.id})
            )
        db.delete(user)
        changes += 1

    db.commit()
    return changes


def phone_status(db: Session, phone: str) -> dict[str, bool]:
    """Report whether a phone already has a password, without sending an OTP."""
    phone = normalize_phone(phone)
    user = db.execute(select(User).where(User.phone == phone)).scalars().first()
    return {
        "exists": user is not None,
        "has_password": user is not None and user.hashed_password is not None,
    }


def validate_whatsapp_booking_link(wa_token: str) -> dict[str, Any]:
    """Check a WhatsApp booking link without minting a session.

    Called by the book page before it renders the booking form, so an expired
    or tampered link fails even when the browser still holds a cached session.
    """
    claims = whatsapp_service.decode_whatsapp_booking_token(wa_token)
    return {
        "valid": True,
        "phone": normalize_phone(str(claims["sub"])),
        "venue_code": str(claims.get("venue_code") or "").strip().upper(),
    }


def create_session_from_whatsapp(
    db: Session,
    wa_token: str,
    consent_accepted: bool = False,
) -> dict[str, Any]:
    """Turn a verified WhatsApp booking token into a logged-in user JWT.

    The phone number was already verified by Meta when the customer messaged us,
    so no OTP is required. Privacy notice is passive: no blocking DPDP checkbox
    stands between a WhatsApp arrival and their booking.

    Exchanging the link for a session never burns it: the signed token stays
    usable for read-only pass views and for the booking attempt that follows.
    ``booking_service`` records the single-use nonce only when a booking is
    actually created (or the 30-minute TTL expires).
    """
    claims = whatsapp_service.decode_whatsapp_booking_token(wa_token)
    phone = normalize_phone(str(claims["sub"]))
    user = db.execute(select(User).where(User.phone == phone)).scalars().first()
    if user is None:
        user = User(phone=phone, role="user", is_verified=True, is_active=True)
    else:
        if not user.is_active:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Account is inactive",
            )
        user.is_verified = True

    user.consent_accepted_at = _utc_now()
    user.privacy_policy_version = "v1.0"
    db.add(user)
    db.commit()
    db.refresh(user)
    return _token_response(user)


def request_otp(
    db: Session,
    phone: str,
    role: str | None = None,
    purpose: OTP_PURPOSE = "register",
    client_ip: str = "unknown",
) -> dict[str, Any]:
    phone = normalize_phone(phone)
    user = db.execute(
        select(User).where(User.phone == phone, User.is_active.is_(True))
    ).scalars().first()

    if purpose == "register":
        if role is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Role is required for registration.",
            )
        if user is not None and user.hashed_password is not None:
            # A verified customer can upgrade to owner via OTP verification.
            if role == "owner" and user.role == "user" and user.is_verified:
                otp_role = role
            elif user.role != role:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"This mobile number is already registered as a {user.role}. "
                        "Please log in with your password or use a different number."
                    ),
                )
            else:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="This mobile number is already registered. Please log in with your password.",
                )
        else:
            # Unverified shadow/booking records must not be auto-granted owner access.
            # They can complete OTP as a customer; owner upgrade requires a verified customer account.
            if role == "owner" and user is not None and (not user.is_verified) and user.role == "user":
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=(
                        "This phone number is linked to an unverified booking record. "
                        "Please verify your account as a customer first."
                    ),
                )
            otp_role = role
    elif purpose == CONTACT_PHONE_OTP_PURPOSE:
        # The new venue contact number need not have an EzziBook account yet.
        otp_role = role or (user.role if user is not None else "user")
    else:
        if user is None or not user.is_verified:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No verified account found for this phone number.",
            )
        otp_role = user.role

    _enforce_otp_limit(db, phone, client_ip)

    now = _utc_now()
    code = f"{secrets.randbelow(900000) + 100000}"
    otp = OTPCode(
        phone=phone,
        code=code,
        role=otp_role,
        purpose=purpose,
        client_ip=client_ip,
        created_at=now,
        expires_at=now + timedelta(minutes=OTP_EXPIRY_MINUTES),
        is_used=False,
    )
    db.add(otp)
    db.commit()
    whatsapp_service.send_whatsapp_otp(phone=phone, otp_code=code)

    response: dict[str, Any] = {"message": "OTP sent successfully"}
    if settings.APP_ENV == "dev":
        response["otp"] = code
    return response


def verify_otp(
    db: Session, phone: str, code: str, full_name: str | None = None
) -> dict[str, Any]:
    phone = normalize_phone(phone)
    stmt = (
        select(OTPCode)
        .where(
            OTPCode.phone == phone,
            OTPCode.code == code,
            OTPCode.purpose == "register",
            OTPCode.is_used.is_(False),
            OTPCode.expires_at >= _utc_now(),
        )
        .order_by(OTPCode.id.desc())
    )
    otp = db.execute(stmt).scalars().first()
    if otp is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired OTP")

    otp.is_used = True

    user = db.execute(select(User).where(User.phone == phone)).scalars().first()
    is_admin_phone = bool(settings.ADMIN_PHONE) and phone == normalize_phone(settings.ADMIN_PHONE)
    if user is None:
        user = User(
            phone=phone,
            full_name=(full_name.strip() or None) if full_name is not None else None,
            role="admin" if is_admin_phone else otp.role,
            is_verified=True,
        )
        db.add(user)
    else:
        # Allow verified customer -> owner upgrade only; block unverified shadow/booking users from owner upgrade.
        if otp.role == "owner" and user.role == "user":
            if not user.is_verified:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=(
                        "This phone number is linked to an unverified booking record. "
                        "Please verify your account as a customer first."
                    ),
                )
            user.role = "owner"
        if is_admin_phone:
            user.role = "admin"
        user.is_verified = True
        if full_name is not None:
            user.full_name = full_name.strip() or None

    db.commit()
    db.refresh(user)
    return _token_response(user)


def register_with_otp(
    db: Session,
    phone: str,
    code: str,
    password: str,
    full_name: str | None = None,
) -> dict[str, Any]:
    """Complete OTP signup in one call, persisting the supplied display name."""
    verify_otp(db=db, phone=phone, code=code, full_name=full_name)
    user = db.execute(
        select(User).where(User.phone == normalize_phone(phone))
    ).scalars().first()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Registered user could not be loaded",
        )
    set_password(db=db, user=user, password=password, full_name=full_name)
    return _token_response(user)


def consume_otp(db: Session, phone: str, code: str, purpose: OTP_PURPOSE) -> None:
    """Validate and consume an OTP without committing the caller's other changes."""
    phone = normalize_phone(phone)
    stmt = (
        select(OTPCode)
        .where(
            OTPCode.phone == phone,
            OTPCode.code == code,
            OTPCode.purpose == purpose,
            OTPCode.is_used.is_(False),
            OTPCode.expires_at >= _utc_now(),
        )
        .order_by(OTPCode.id.desc())
    )
    otp = db.execute(stmt).scalars().first()
    if otp is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired OTP")
    otp.is_used = True
    db.add(otp)


def set_password(db: Session, user: User, password: str, full_name: str | None) -> dict[str, str]:
    user.hashed_password = hash_password(password)
    if full_name is not None:
        user.full_name = full_name
    db.add(user)
    db.commit()
    db.refresh(user)
    return {"message": "Password set successfully"}


def update_profile(db: Session, user: User, full_name: str | None) -> dict[str, Any]:
    """Update the current user's display name."""
    if full_name is not None:
        user.full_name = full_name.strip() or None
        db.add(user)
        db.commit()
        db.refresh(user)
    return {
        "id": user.id,
        "phone": user.phone,
        "full_name": user.full_name,
        "role": user.role,
        "no_show_count": getattr(user, "no_show_count", 0) or 0,
    }


def reset_password(db: Session, phone: str, code: str, new_password: str) -> dict[str, Any]:
    """Consume a forgot-password OTP, set the new password, and log the user in."""
    phone = normalize_phone(phone)
    user = db.execute(
        select(User).where(User.phone == phone, User.is_verified.is_(True))
    ).scalars().first()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No verified account found for this phone number.",
        )

    stmt = (
        select(OTPCode)
        .where(
            OTPCode.phone == phone,
            OTPCode.code == code,
            OTPCode.purpose == "reset_password",
            OTPCode.is_used.is_(False),
            OTPCode.expires_at >= _utc_now(),
        )
        .order_by(OTPCode.id.desc())
    )
    otp = db.execute(stmt).scalars().first()
    if otp is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired OTP")

    otp.is_used = True
    user.hashed_password = hash_password(new_password)
    db.add(user)
    db.commit()
    db.refresh(user)
    return _token_response(user)


def login_with_password(db: Session, phone: str, password: str) -> dict[str, Any]:
    phone = normalize_phone(phone)
    user = db.execute(select(User).where(User.phone == phone)).scalars().first()
    if user is None or user.hashed_password is None or not verify_password(password, user.hashed_password):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid phone or password")

    return _token_response(user)
