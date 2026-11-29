from typing import Literal

from pydantic import BaseModel, Field, model_validator


class OTPRequest(BaseModel):
    phone: str
    role: Literal["owner", "user"] | None = None
    purpose: Literal["register", "reset_password", "venue_contact_phone"] = "register"

    @model_validator(mode="after")
    def role_required_for_registration(self) -> "OTPRequest":
        if self.purpose == "register" and self.role is None:
            raise ValueError("Role is required for registration.")
        return self


class OTPVerifyRequest(BaseModel):
    phone: str
    code: str
    full_name: str | None = Field(default=None, max_length=100)


class RegistrationRequest(BaseModel):
    phone: str
    code: str
    password: str = Field(min_length=6)
    full_name: str | None = Field(default=None, max_length=100)


class ProfileUpdate(BaseModel):
    full_name: str | None = Field(default=None, max_length=100)


class PhoneCheckRequest(BaseModel):
    phone: str


class PhoneStatusResponse(BaseModel):
    exists: bool
    has_password: bool


class WhatsAppSessionRequest(BaseModel):
    wa_token: str
    consent_accepted: bool = False


class SetPasswordRequest(BaseModel):
    password: str = Field(min_length=6)
    full_name: str | None = None


class PasswordLoginRequest(BaseModel):
    phone: str
    password: str


class ResetPasswordRequest(BaseModel):
    phone: str
    code: str
    new_password: str = Field(min_length=6)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: str
    requires_password_setup: bool
