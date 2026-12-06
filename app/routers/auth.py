from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import get_current_user
from app.models.user import User
from app.schemas.auth import (
    OTPRequest,
    OTPVerifyRequest,
    PasswordLoginRequest,
    PhoneCheckRequest,
    PhoneStatusResponse,
    ProfileUpdate,
    RegistrationRequest,
    ResetPasswordRequest,
    SetPasswordRequest,
    TokenResponse,
    WhatsAppSessionRequest,
)
from app.services import auth_service

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/whatsapp-session", response_model=TokenResponse)
def whatsapp_session(
    payload: WhatsAppSessionRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return auth_service.create_session_from_whatsapp(
        db=db,
        wa_token=payload.wa_token,
        consent_accepted=payload.consent_accepted,
    )


@router.post("/whatsapp-session/validate")
def validate_whatsapp_session(payload: WhatsAppSessionRequest) -> dict[str, Any]:
    return auth_service.validate_whatsapp_booking_link(payload.wa_token)


@router.post("/phone-status", response_model=PhoneStatusResponse)
def phone_status(payload: PhoneCheckRequest, db: Session = Depends(get_db)) -> dict[str, bool]:
    return auth_service.phone_status(db=db, phone=payload.phone)


def _client_ip(request: Request) -> str:
    """Read the client IP for rate limiting, honouring the first forwarded hop."""
    forwarded = request.headers.get("x-forwarded-for", "").split(",", 1)[0].strip()
    return forwarded or (request.client.host if request.client else "unknown")


@router.post("/otp/request")
@router.post("/request-otp", include_in_schema=False)
def request_otp(
    payload: OTPRequest, request: Request, db: Session = Depends(get_db)
) -> dict[str, Any]:
    return auth_service.request_otp(
        db=db,
        phone=payload.phone,
        role=payload.role,
        purpose=payload.purpose,
        client_ip=_client_ip(request),
    )


@router.post("/otp/verify", response_model=TokenResponse)
def verify_otp(payload: OTPVerifyRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    return auth_service.verify_otp(
        db=db, phone=payload.phone, code=payload.code, full_name=payload.full_name
    )


@router.post("/register", response_model=TokenResponse)
def register(payload: RegistrationRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    return auth_service.register_with_otp(
        db=db,
        phone=payload.phone,
        code=payload.code,
        password=payload.password,
        full_name=payload.full_name,
    )


@router.post("/set-password")
def set_password(
    payload: SetPasswordRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    return auth_service.set_password(
        db=db,
        user=current_user,
        password=payload.password,
        full_name=payload.full_name,
    )


@router.post("/login", response_model=TokenResponse)
def login(payload: PasswordLoginRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    return auth_service.login_with_password(db=db, phone=payload.phone, password=payload.password)


@router.get("/me")
def me(current_user: User = Depends(get_current_user)) -> dict[str, Any]:
    return {
        "id": current_user.id,
        "phone": current_user.phone,
        "full_name": current_user.full_name,
        "role": current_user.role,
        "no_show_count": getattr(current_user, "no_show_count", 0) or 0,
    }


@router.post("/me")
@router.patch("/me")
@router.put("/me")
def update_profile_name(
    payload: ProfileUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return auth_service.update_profile(
        db=db, user=current_user, full_name=payload.full_name
    )


@router.post("/reset-password", response_model=TokenResponse)
def reset_password(payload: ResetPasswordRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    return auth_service.reset_password(
        db=db,
        phone=payload.phone,
        code=payload.code,
        new_password=payload.new_password,
    )
