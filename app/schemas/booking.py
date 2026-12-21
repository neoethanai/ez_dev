from datetime import date, datetime, time
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.schemas.payment import PublicPaymentOptionsOut

SkillLevel = Literal["Beginner", "Intermediate", "Advanced"]


class BookingCreateRequest(BaseModel):
    slot_id: int
    duration_minutes: int = Field(default=60, ge=15, le=1440)
    booking_source: Literal["web", "whatsapp"] = "web"
    payment_method: Literal["ONLINE", "PAY_AT_VENUE"] | None = None
    # Signed WhatsApp link token; burned on the first successful booking.
    wa_token: str | None = Field(default=None, max_length=4096)


class BookingOut(PublicPaymentOptionsOut):
    id: int
    booking_code: str
    cart_group_code: str | None = None
    slot_id: int
    duration_minutes: int | None = None
    facility_id: int
    venue_id: int
    venue_name: str | None = None
    venue_code: str | None = None
    facility_name: str | None = None
    slot_date: date | None = None
    start_time: time | None = None
    end_time: time | None = None
    is_upcoming: bool | None = None
    booking_source: str
    amount_paise: int
    status: str
    payment_method: str = "ONLINE"
    payment_status: str = "PAID"
    upi_utr: str | None = None
    payment_claimed_at: datetime | None = None
    customer_refund_upi: str | None = None
    refund_reference: str | None = None
    refunded_at: datetime | None = None
    refund_escalated_at: datetime | None = None
    refund_escalation_note: str | None = None
    gateway_order_id: str | None = None
    confirmation_sent_via: str | None = None
    payout_mode: str | None = None
    gateway_linked_account_id: str | None = None
    upi_payment_link: str | None = None
    ticket_url: str | None = None
    checked_in_at: datetime | None = None
    cancellation_reason: str | None = None
    cancelled_by: str | None = None
    refund_amount_paise: int = 0
    can_cancel: bool = False
    can_reschedule: bool = False
    reschedule_cutoff_at: datetime | None = None
    is_open_game: bool = False
    players_needed: int = 0
    skill_level: SkillLevel | None = None


class OpenGameUpdate(BaseModel):
    """Booker controls for the 'Looking for Players' board."""

    is_open_game: bool = True
    players_needed: int = Field(default=2, ge=1, le=6)
    skill_level: SkillLevel = "Intermediate"


class OpenGameOut(BaseModel):
    booking_id: int
    booking_code: str
    venue_name: str | None = None
    city: str | None = None
    facility_name: str | None = None
    slot_date: date | None = None
    start_time: time | None = None
    end_time: time | None = None
    players_needed: int
    players_joined: int
    spots_remaining: int
    skill_level: SkillLevel | None = None
    amount_paise: int
    primary_booker_name: str | None = None
    ticket_url: str
    whatsapp_invite_url: str


class OpenGameActionOut(BaseModel):
    message: str
    booking_id: int
    players_joined: int
    spots_remaining: int
    status: str


class TicketItemOut(BaseModel):
    """One unit/date/time line on a combined ENTRY PASS."""

    booking_code: str
    facility_id: int
    facility_name: str
    slot_date: date
    start_time: time
    end_time: time
    amount_paise: int


class TicketParticipantOut(BaseModel):
    """A joined player shown in the host's Open Game roster."""

    player_name: str


class TicketOut(BaseModel):
    """Mobile pass data; secret pass fields are omitted for unauthorized viewers."""

    booking_code: str | None = None
    venue_code: str | None = None
    pass_style: str = "standard"
    status: str
    venue_name: str
    venue_address: str
    venue_city: str
    venue_latitude: float | None = None
    venue_longitude: float | None = None
    google_maps_url: str | None = None
    is_verified: bool = False
    facility_name: str
    slot_date: date
    start_time: time
    end_time: time
    amount_paise: int
    payment_status: str = "PAID"
    refund_status: str | None = None
    payment_method: str = "ONLINE"
    customer_refund_upi: str | None = None
    refund_reference: str | None = None
    refunded_at: datetime | None = None
    refund_escalated_at: datetime | None = None
    refund_escalation_note: str | None = None
    qr_payload: str | None = None
    ticket_url: str | None = None
    checked_in_at: datetime | None = None
    venue_id: int
    facility_id: int
    slot_id: int
    booking_id: int | None = None
    primary_booker_phone: str | None = None
    host_name: str | None = None
    can_view_entry_pass: bool = False
    viewer_is_joined: bool = False
    is_open_game: bool = False
    players_needed: int = 0
    skill_level: SkillLevel | None = None
    players_joined: int = 0
    spots_remaining: int = 0
    allow_player_joins: bool = True
    participants: list[TicketParticipantOut] = Field(default_factory=list)
    can_cancel: bool = False
    can_reschedule: bool = False
    reschedule_cutoff_at: datetime | None = None
    refund_amount_paise: int = 0
    combined: bool = False
    cart_group_code: str | None = None
    items: list[TicketItemOut] = Field(default_factory=list)
    total_paise: int | None = None


class VenueContactOut(BaseModel):
    """Venue contact revealed on request from a valid booking pass."""

    venue_contact_phone: str | None = None


class TicketQrOut(BaseModel):
    """High-resolution QR payload; omitted unless the viewer owns the pass."""

    booking_code: str | None = None
    qr_payload: str | None = None
    ticket_url: str | None = None
    status: str
    checked_in_at: datetime | None = None
    can_view_entry_pass: bool = False


class CheckInResponse(BaseModel):
    message: str
    booking_code: str
    status: str
    checked_in_at: datetime
    payment_status: str = "PAID"


class BookingFollowUpUpdate(BaseModel):
    """One-tap per-booking follow-up: set a day offset (3/5/7/14) or clear it."""

    followup_days: int | None = None

    @field_validator("followup_days")
    @classmethod
    def _validate_followup_days(cls, value: int | None) -> int | None:
        if value is not None and value not in (3, 5, 7, 14):
            raise ValueError("followup_days must be one of 3, 5, 7, 14")
        return value


class BookingFollowUpOut(BaseModel):
    booking_id: int
    followup_date: str | None = None


class OwnerBookingOut(BaseModel):
    id: int
    booking_code: str
    cart_group_code: str | None = None
    slot_id: int
    facility_id: int
    facility_name: str | None = None
    facility_category: str | None = None
    venue_id: int
    venue_name: str | None = None
    customer_name: str | None = None
    customer_phone: str | None = None
    slot_date: date | None = None
    start_time: time | None = None
    end_time: time | None = None
    booking_source: str
    amount_paise: int
    status: str
    payment_method: str
    payment_status: str
    upi_utr: str | None = None
    payment_claimed_at: datetime | None = None
    customer_refund_upi: str | None = None
    refund_reference: str | None = None
    refunded_at: datetime | None = None
    refund_escalated_at: datetime | None = None
    refund_escalation_note: str | None = None
    checked_in_at: datetime | None = None
    followup_date: str | None = None
    cancellation_reason: str | None = None
    cancelled_by: str | None = None
    # Desk grouping (backward-compatible): multi-slot cart rendered as one card.
    group_booking_ids: list[int] = Field(default_factory=list)
    group_slot_count: int = 1
    group_total_paise: int | None = None
    group_end_time: time | None = None


class OwnerBookingsSummary(BaseModel):
    online_paid_total: int = 0
    venue_paid_total: int = 0
    venue_pending_total: int = 0
    refunds_due_total: int = 0
    open_disputes_count: int = 0
    no_show_count: int = 0
    cancelled_count: int = 0


class OwnerBookingsResponse(BaseModel):
    items: list[OwnerBookingOut]
    total: int
    limit: int
    offset: int
    summary: OwnerBookingsSummary
    # Always today's cockpit headline, independent of the active ledger filter.
    today_total_paise: int = 0
    today_count: int = 0
    today_pay_at_venue_due_paise: int = 0


class OwnerBookingActionRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=300)


class MarkRefundedRequest(BaseModel):
    refund_reference: str = Field(min_length=1, max_length=100)
    utr: str | None = Field(default=None, max_length=100)
    auto_razorpay_refund: bool = False


class WalkInBookingRequest(BaseModel):
    customer_name: str = Field(min_length=1, max_length=100)
    customer_phone: str | None = Field(default=None, max_length=20)
    booking_source: Literal["WALK_IN", "PHONE", "EXTERNAL"] = "WALK_IN"
    paid_at_venue: bool = False


class UpdateWalkInCustomerRequest(BaseModel):
    customer_name: str = Field(min_length=1, max_length=100)
    customer_phone: str | None = Field(default=None, max_length=20)

    @field_validator("customer_name")
    @classmethod
    def _validate_customer_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("customer_name is required")
        return cleaned

    @field_validator("customer_phone")
    @classmethod
    def _normalize_customer_phone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class CustomerCancelRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=300)
    customer_refund_upi: str | None = Field(default=None, max_length=100)


class RescheduleRequest(BaseModel):
    slot_id: int


class RescheduleOut(BookingOut):
    refund_amount_paise: int = 0
    topup_amount_paise: int = 0
    topup_gateway_order_id: str | None = None
    refund_dispute_id: int | None = None


class CancelBookingOut(BookingOut):
    refund_amount_paise: int = 0
    refund_dispute_id: int | None = None


class RefundDisputeCreateRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=300)


class RaiseRefundDisputeRequest(BaseModel):
    note: str | None = Field(default=None, max_length=300)
    reason: str | None = Field(default=None, max_length=300)


class RefundDisputeOut(BaseModel):
    id: int
    booking_id: int
    booking_code: str
    venue_id: int
    amount_paise: int
    status: str
    reason: str | None = None
    resolution_note: str | None = None
    created_at: datetime
    resolved_at: datetime | None = None


class AdminRefundDisputeOut(BaseModel):
    booking_id: int
    booking_code: str
    venue_id: int
    venue_name: str | None = None
    customer_name: str | None = None
    customer_phone: str | None = None
    amount_paise: int
    payment_status: str
    refund_status: str
    upi_utr: str | None = None
    customer_refund_upi: str | None = None
    refund_reference: str | None = None
    refunded_at: datetime | None = None
    refund_escalated_at: datetime | None = None
    refund_escalation_note: str | None = None
    resolution_note: str | None = None
    created_at: datetime | None = None
    resolved_at: datetime | None = None


class RefundDisputeResolveRequest(BaseModel):
    resolution_note: str | None = Field(default=None, max_length=300)


class AdminRefundDisputeResolveRequest(BaseModel):
    resolution_note: str | None = Field(default=None, max_length=300)
    mark_refunded: bool = False
    refund_reference: str | None = Field(default=None, max_length=100)
