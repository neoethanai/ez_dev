from datetime import date, datetime

from pydantic import BaseModel, Field

from app.schemas.pricing import PricingPlanOut


class SubscriptionOut(BaseModel):
    """Owner subscription snapshot (pay-per-venue with a Super-Admin venue cap)."""

    owner_id: int
    plan_code: str
    effective_plan: str
    price_paise: int
    max_venues: int
    max_facilities_per_venue: int
    trial_days: int | None = None
    trial_ends_at: datetime | None = None
    message: str


class OwnerSubscriptionStatusOut(BaseModel):
    """Renewal state shown on /owner -> Billing & GST."""

    plan_name: str
    plan_id: int
    amount_due_paise: int
    period_end: datetime | None = None
    days_remaining: int | None = None
    status: str = "Active"
    addon_due_paise: int = 0
    gstin: str | None = None
    accepted_pricing_plan_id: int | None = None
    needs_pricing_consent: bool = False
    autopay_enabled: bool = False
    autopay_supported: bool = True
    pending_verification: bool = False
    # Next scheduled price revision so the owner sees it before renewal.
    upcoming_plan: PricingPlanOut | None = None
    upcoming_notice: str | None = None
    last_reminder_stage: str | None = None
    last_reminder_sent_at: datetime | None = None


class SubscriptionConsentIn(BaseModel):
    accepted_pricing_plan_id: int | None = None
    autopay_enabled: bool | None = None
    gstin: str | None = Field(default=None, max_length=15)


class SubscriptionPaymentOut(BaseModel):
    gateway_order_id: str
    amount_paise: int
    status: str
    plan_id: int | None = None
    period_end: datetime | None = None
    # Optional real-gateway checkout fields (sandbox/prod); absent in offline/test mode.
    gateway: str | None = None
    gateway_mode: str | None = None  # cashfree: "sandbox" | "production"
    payment_session_id: str | None = None  # cashfree order token
    razorpay_order_id: str | None = None
    razorpay_key_id: str | None = None
    currency: str = "INR"


class SubscriptionPaymentVerifyIn(BaseModel):
    gateway_order_id: str = Field(min_length=1, max_length=120)
    gateway_payment_id: str | None = Field(default=None, max_length=120)
    status: str = "paid"
    failure_reason: str | None = Field(default=None, max_length=300)
    # Optional Razorpay checkout proof (when platform Razorpay is used)
    razorpay_order_id: str | None = Field(default=None, max_length=120)
    razorpay_payment_id: str | None = Field(default=None, max_length=120)
    razorpay_signature: str | None = Field(default=None, max_length=200)


class OwnerInvoiceHistoryItem(BaseModel):
    kind: str
    reference: str
    invoice_date: date
    plan: str
    amount_paise: int
    taxable_value_paise: int = 0
    cgst_amount_paise: int = 0
    sgst_amount_paise: int = 0
    igst_amount_paise: int = 0
    status: str
    invoice_id: int | None = None
    payment_mode: str | None = None
    transaction_id: str | None = None
    failure_reason: str | None = None
