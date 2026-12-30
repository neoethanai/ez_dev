from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    phone: Mapped[str] = mapped_column(String(20), unique=True, index=True, nullable=False)
    full_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    hashed_password: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    consent_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    privacy_policy_version: Mapped[str] = mapped_column(String(20), default="v1.0", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    no_show_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    # Venue cap: how many venues this owner may run under the pay-per-venue plan.
    max_venues: Mapped[int] = mapped_column(
        Integer, default=3, server_default="3", nullable=False
    )
    plan_code: Mapped[str] = mapped_column(
        String(20), default="STANDARD", server_default="STANDARD", nullable=False, index=True
    )
    trial_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Billing cycle: end of the paid period used by renewal reminders.
    subscription_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The plan snapshot the owner consented to; a newer price forces re-consent.
    accepted_pricing_plan_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    autopay_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    # Cashfree subscription mandate for AutoPay renewals (NULL = no mandate yet).
    cashfree_subscription_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cashfree_mandate_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # AutoPay renewal debit bookkeeping: last attempt + 3-day low-balance grace deadline.
    last_autopay_debit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    autopay_grace_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Owner's business GSTIN, printed as the recipient on EzziBook tax invoices.
    gstin: Mapped[str | None] = mapped_column(String(15), nullable=True)
    # Idempotency guard for the T-10d / T-3d / T-1d WhatsApp reminders.
    last_reminder_stage: Mapped[str | None] = mapped_column(String(8), nullable=True)
    last_reminder_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_reminder_period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class OTPCode(Base):
    __tablename__ = "otp_codes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    phone: Mapped[str] = mapped_column(String(20), index=True, nullable=False)
    code: Mapped[str] = mapped_column(String(6), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    purpose: Mapped[str] = mapped_column(
        String(20), default="register", server_default="register", nullable=False
    )
    client_ip: Mapped[str] = mapped_column(
        String(64), default="", server_default="", nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    is_used: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, server_default=func.now(), nullable=False
    )
