from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    APP_ENV: str = "dev"
    DATABASE_URL: str
    TEST_DATABASE_URL: str
    SECRET_KEY: str
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440
    WHATSAPP_API_VERSION: str = "v21.0"
    WHATSAPP_PHONE_NUMBER_ID: str = ""
    WHATSAPP_ACCESS_TOKEN: str = ""
    WHATSAPP_VERIFY_TOKEN: str = "venue_verify_token_123"
    WHATSAPP_OTP_TEMPLATE_NAME: str = "auth_otp"
    # Business number used in wa.me deep links; digits with country code, no "+".
    WHATSAPP_BUSINESS_NUMBER: str = ""
    FRONTEND_BASE_URL: str = "http://localhost:8000"
    # Optional public origin for customer-facing WhatsApp links; defaults to FRONTEND_BASE_URL.
    PUBLIC_BASE_URL: str = ""
    # Phone number that is automatically granted the super-admin role on OTP verify.
    ADMIN_PHONE: str = ""
    # Persistent venue photo directory (mounted as a volume in docker-compose.yml).
    UPLOAD_DIR: str = "uploads"
    # Category-quota unlock uses the live platform price; manual UPI is the fallback.
    RAZORPAY_KEY_ID: str = ""
    RAZORPAY_KEY_SECRET: str = ""
    RAZORPAY_API_URL: str = "https://api.razorpay.com/v1"
    UPI_ID: str = ""
    # Public platform VPA for the manual category-quota unlock fallback.
    # Never an owner/venue UPI ID; the owner UI shows this as Platform UPI.
    PLATFORM_UPI_ID: str = ""
    WHATSAPP_SUPPORT_URL: str = ""
    # Digits (with country code) used by public pricing for owner support links.
    WHATSAPP_SUPPORT_NUMBER: str = ""
    # Optional paid GSTIN/Udyam KYC verification endpoint (two-gate zero-waste flow).
    KYC_API_KEY: str = ""
    KYC_API_URL: str = ""


settings = Settings()


def uploads_root() -> Path:
    """Absolute path to the persistent venue photo directory."""
    path = Path(settings.UPLOAD_DIR)
    return path if path.is_absolute() else Path(__file__).resolve().parents[1] / path
