from pydantic import BaseModel, Field, field_validator



class PublicPaymentOptionsOut(BaseModel):
    """Payment capabilities that are safe to return to any customer browser."""

    has_razorpay: bool = False
    razorpay_key_id: str | None = None
    upi_id: str | None = None
    upi_payee_name: str | None = None
    allow_pay_at_venue: bool = False
    # Gateway-aware fields (backward compatible). has_razorpay kept for existing clients.
    payment_gateway: str = "razorpay"
    gateway_mode: str | None = None  # cashfree: sandbox|production
    has_online_gateway: bool = False


class RazorpayOrderOut(BaseModel):
    """Order details the customer browser needs to open Razorpay/Cashfree Checkout."""

    booking_code: str
    order_id: str
    razorpay_key_id: str | None = None
    amount_paise: int
    currency: str = "INR"
    ticket_url: str | None = None
    # Gateway-aware optional fields (backward compatible)
    gateway: str = "razorpay"
    gateway_mode: str | None = None
    payment_session_id: str | None = None
    redirect_url: str | None = None


class RazorpayVerifyIn(BaseModel):
    razorpay_order_id: str = Field(min_length=1, max_length=120)
    razorpay_payment_id: str = Field(min_length=1, max_length=120)
    razorpay_signature: str = Field(min_length=1, max_length=200)


class ClaimUpiIn(BaseModel):
    """UTR is optional: a customer may not have a reference for every UPI app."""

    utr: str | None = Field(default=None, max_length=12)
    customer_refund_upi: str | None = Field(default=None, max_length=100)

    @field_validator("utr")
    @classmethod
    def normalize_utr(cls, value: str | None) -> str | None:
        cleaned = (value or "").strip().upper()
        if not cleaned:
            return None
        if len(cleaned) != 12 or not cleaned.isalnum():
            raise ValueError("UTR must be 12 alphanumeric characters")
        return cleaned

    @field_validator("customer_refund_upi")
    @classmethod
    def normalize_customer_refund_upi(cls, value: str | None) -> str | None:
        cleaned = (value or "").strip()
        return cleaned or None


class PaymentVerificationOut(BaseModel):
    booking_code: str
    status: str
    approved: bool
    ticket_url: str | None = None
    message: str


class OwnerPaymentVerifyIn(BaseModel):
    approve: bool
