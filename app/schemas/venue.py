import json
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, Field, field_validator, model_validator

from app.schemas.payment import PublicPaymentOptionsOut

PayoutMode = Literal["gateway_direct", "owner_upi_manual"]
PaymentMode = Literal["ONLINE_ONLY", "PAY_AT_VENUE", "BOTH"]
BookingMode = Literal["ONLINE", "WALK_IN", "BOTH"]
VenueType = Literal["sports", "salon", "clinic", "fitness", "coworking", "custom"]
PassStyle = Literal["standard", "qr_pass"]
PaymentGateway = Literal["razorpay", "cashfree", "phonepe"]


def _decode_venue_photos(value: Any) -> list[str] | None:
    """Accept the Text JSON column from SQLAlchemy and API lists from clients."""
    if value is None:
        return None
    decoded: Any = json.loads(value) if isinstance(value, str) else value
    if not isinstance(decoded, list):
        raise ValueError("photos_json must be a JSON list of URLs")
    cleaned = [str(item).strip() for item in decoded if str(item).strip()]
    if len(cleaned) > 5:
        raise ValueError("A venue can have at most 5 photos")
    return cleaned


VenuePhotos = Annotated[
    list[str] | None,
    BeforeValidator(_decode_venue_photos),
]

FollowUpTrigger = Literal[
    "first_visit", "milestone_visit", "recall_due", "no_show_recovery", "scheduled_followup"
]
FOLLOWUP_TRIGGER_KEYS: tuple[str, ...] = (
    "first_visit",
    "milestone_visit",
    "recall_due",
    "no_show_recovery",
    "scheduled_followup",
)
FOLLOWUP_PLACEHOLDERS: tuple[str, ...] = ("name", "venue", "visits", "link")


def _validate_google_maps_url(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if cleaned and not cleaned.lower().startswith(("http://", "https://")):
        raise ValueError("Google Maps Link must start with http:// or https://")
    return cleaned or None


def _validate_gstin(value: str | None) -> str | None:
    """Store a clean uppercase GSTIN; blank means 'not supplied'."""
    if value is None:
        return None
    cleaned = value.strip().upper()
    return cleaned or None


def _validate_business_reg_no(value: str | None) -> str | None:
    """Store a clean GSTIN or Udyam registration number; blank means 'not supplied'."""
    if value is None:
        return None
    cleaned = value.strip().upper()
    return cleaned or None


def _validate_razorpay_key_id(value: str | None) -> str | None:
    """Accept only a venue-owned live/test key id, never a secret."""
    cleaned = value.strip() if value is not None else ""
    if not cleaned:
        return None
    if not cleaned.startswith(("rzp_live_", "rzp_test_")):
        raise ValueError("Razorpay Key ID must start with rzp_live_ or rzp_test_")
    return cleaned


class ConsentRequest(BaseModel):
    privacy_policy_version: str = "v1.0"


class VenueCreate(BaseModel):
    name: str
    address: str
    city: str
    latitude: float | None = None
    longitude: float | None = None
    google_maps_url: str | None = Field(default=None, max_length=500)
    business_category: str | None = Field(default=None, max_length=50)
    registration_number: str | None = Field(default=None, max_length=100)
    about_text: str | None = Field(default=None, max_length=5000)
    gstin: str | None = Field(default=None, max_length=20)
    venue_type: VenueType | None = None
    photos_json: VenuePhotos = None
    house_rules: str | None = Field(default=None, max_length=5000)
    contact_phone: str | None = Field(default=None, max_length=20)
    payout_mode: PayoutMode = "gateway_direct"
    gateway_linked_account_id: str | None = Field(default=None, max_length=100)
    owner_upi_id: str | None = Field(default=None, max_length=100)
    razorpay_account_id: str | None = Field(default=None, max_length=100)
    razorpay_key_id: str | None = Field(default=None, max_length=100)
    razorpay_key_secret: str | None = Field(default=None, max_length=200)
    upi_id: str | None = Field(default=None, max_length=100)
    upi_payee_name: str | None = Field(default=None, max_length=100)
    payment_mode: PaymentMode = "BOTH"
    pass_style: PassStyle = "standard"
    business_reg_no: str | None = Field(default=None, max_length=32)
    payment_gateway: PaymentGateway = "razorpay"
    gateway_merchant_id: str | None = Field(default=None, max_length=120)
    gateway_secret_key: str | None = Field(default=None, max_length=200)
    cancellation_cutoff_hours: int = Field(default=12, ge=-1, le=168)
    max_free_bookings_per_day: int = Field(default=1, ge=0, le=50)
    auto_extend_days: int = Field(default=14, ge=0, le=90)

    @field_validator("google_maps_url")
    def validate_maps_url(cls, value: str | None) -> str | None:
        return _validate_google_maps_url(value)

    @field_validator("gstin")
    def validate_gstin(cls, value: str | None) -> str | None:
        return _validate_gstin(value)

    @field_validator("business_reg_no")
    def validate_business_reg_no(cls, value: str | None) -> str | None:
        return _validate_business_reg_no(value)

    @field_validator("razorpay_key_id")
    def validate_key_id(cls, value: str | None) -> str | None:
        return _validate_razorpay_key_id(value)


class ContactOTPRequest(BaseModel):
    phone: str = Field(min_length=8, max_length=20)


class VenueUpdate(BaseModel):
    name: str | None = None
    address: str | None = None
    city: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    google_maps_url: str | None = Field(default=None, max_length=500)
    business_category: str | None = Field(default=None, max_length=50)
    registration_number: str | None = Field(default=None, max_length=100)
    about_text: str | None = Field(default=None, max_length=5000)
    gstin: str | None = Field(default=None, max_length=20)
    venue_type: VenueType | None = None
    photos_json: VenuePhotos = None
    house_rules: str | None = Field(default=None, max_length=5000)
    contact_phone: str | None = Field(default=None, max_length=20)
    contact_phone_otp: str | None = Field(default=None, min_length=6, max_length=6)
    payout_mode: PayoutMode | None = None
    gateway_linked_account_id: str | None = Field(default=None, max_length=100)
    owner_upi_id: str | None = Field(default=None, max_length=100)
    razorpay_account_id: str | None = Field(default=None, max_length=100)
    razorpay_key_id: str | None = Field(default=None, max_length=100)
    # Blank keeps the stored secret; only a non-empty value replaces it.
    razorpay_key_secret: str | None = Field(default=None, max_length=200)
    upi_id: str | None = Field(default=None, max_length=100)
    upi_payee_name: str | None = Field(default=None, max_length=100)
    payment_mode: PaymentMode | None = None
    pass_style: PassStyle | None = None
    business_reg_no: str | None = Field(default=None, max_length=32)
    payment_gateway: PaymentGateway | None = None
    gateway_merchant_id: str | None = Field(default=None, max_length=120)
    gateway_secret_key: str | None = Field(default=None, max_length=200)
    cancellation_cutoff_hours: int | None = Field(default=None, ge=-1, le=168)
    max_free_bookings_per_day: int | None = Field(default=None, ge=0, le=50)
    auto_extend_days: int | None = Field(default=None, ge=0, le=90)

    @field_validator("google_maps_url")
    def validate_maps_url(cls, value: str | None) -> str | None:
        return _validate_google_maps_url(value)

    @field_validator("gstin")
    def validate_gstin(cls, value: str | None) -> str | None:
        return _validate_gstin(value)

    @field_validator("business_reg_no")
    def validate_business_reg_no(cls, value: str | None) -> str | None:
        return _validate_business_reg_no(value)

    @field_validator("razorpay_key_id")
    def validate_key_id(cls, value: str | None) -> str | None:
        return _validate_razorpay_key_id(value)


class VenueOut(BaseModel):
    id: int
    name: str
    venue_code: str
    address: str
    city: str
    latitude: float | None = None
    longitude: float | None = None
    google_maps_url: str | None = None
    business_category: str | None = None
    registration_number: str | None = None
    about_text: str | None = None
    gstin: str | None = None
    venue_type: str | None = Field(default=None, max_length=40)
    photos_json: VenuePhotos = None
    house_rules: str | None = None
    is_verified: bool = False
    business_reg_no: str | None = None
    payment_gateway: str = "razorpay"
    gateway_merchant_id: str | None = None
    contact_phone: str | None = None
    contact_phone_updated_at: datetime | None = None
    is_paid_active: bool
    included_facilities_quota: int
    paid_extra_facilities: int
    max_facilities: int = 3
    payout_mode: str
    gateway_linked_account_id: str | None
    owner_upi_id: str | None
    razorpay_account_id: str | None = None
    razorpay_key_id: str | None = None
    # Never expose the secret itself; this boolean is safe for owner GETs.
    has_razorpay_secret: bool = False
    has_gateway_secret: bool = False
    upi_id: str | None = None
    upi_payee_name: str | None = None
    allow_manual_upi: bool = False
    payment_mode: str = "BOTH"
    pass_style: str = "standard"
    owner_cancellation_count: int = 0
    cancellation_cutoff_hours: int = 12
    max_free_bookings_per_day: int = 1
    auto_extend_days: int = 14


class VenuePaymentSettingsUpdate(BaseModel):
    """Direct-to-venue payment settings, optionally copied to every owned venue.

    A blank/null `razorpay_key_secret` preserves the stored secret; credentials
    are only ever replaced by a non-empty value.
    """

    venue_id: int
    razorpay_account_id: str | None = Field(default=None, max_length=100)
    razorpay_key_id: str | None = Field(default=None, max_length=100)
    razorpay_key_secret: str | None = Field(default=None, max_length=200)
    upi_id: str | None = Field(default=None, max_length=100)
    upi_payee_name: str | None = Field(default=None, max_length=100)
    payment_mode: PaymentMode = "BOTH"
    business_reg_no: str | None = Field(default=None, max_length=32)
    payment_gateway: PaymentGateway = "razorpay"
    gateway_merchant_id: str | None = Field(default=None, max_length=120)
    gateway_secret_key: str | None = Field(default=None, max_length=200)
    apply_to_all_venues: bool = False

    @field_validator("razorpay_key_id")
    def validate_key_id(cls, value: str | None) -> str | None:
        return _validate_razorpay_key_id(value)

    @field_validator("business_reg_no")
    def validate_business_reg_no(cls, value: str | None) -> str | None:
        return _validate_business_reg_no(value)


class PaymentSettingsUpdateOut(BaseModel):
    updated_count: int
    venues: list[VenueOut] = Field(default_factory=list)


class FacilityCreate(BaseModel):
    name: str
    sport_or_category: str
    category: str | None = Field(default=None, max_length=80)
    is_paid_booking: bool
    price_per_slot_paise: int = 0
    slot_duration_minutes: int = 60
    payment_mode: PaymentMode = "BOTH"
    weekend_price: Decimal | None = None
    duration_prices_json: str | None = None
    allow_player_joins: bool | None = None
    allow_duration_extend: bool | None = None
    extension_step_minutes: int | None = Field(default=None, ge=5, le=1440)


class FacilityUpdate(BaseModel):
    name: str | None = None
    sport_or_category: str | None = None
    category: str | None = Field(default=None, max_length=80)
    is_paid_booking: bool | None = None
    price_per_slot_paise: int | None = None
    slot_duration_minutes: int | None = None
    payment_mode: PaymentMode | None = None
    weekend_price: Decimal | None = None
    duration_prices_json: str | None = None
    is_active: bool | None = None
    allow_player_joins: bool | None = None
    allow_duration_extend: bool | None = None
    extension_step_minutes: int | None = Field(default=None, ge=5, le=1440)


class FacilityOut(BaseModel):
    id: int
    venue_id: int
    name: str
    sport_or_category: str
    category: str | None = Field(default=None, max_length=80)
    is_paid_booking: bool
    price_per_slot_paise: int
    slot_duration_minutes: int
    payment_mode: str = "BOTH"
    booking_mode: BookingMode = "BOTH"
    weekend_price: Decimal | None = None
    duration_prices_json: str | None = None
    is_active: bool
    allow_player_joins: bool = True
    allow_duration_extend: bool = True
    extension_step_minutes: int | None = None


class CategoryBulkUpdate(BaseModel):
    """Category-wide pricing/rules change applied to every active unit.

    Money fields are integer paise. Leave a field out to keep its current value;
    send an explicit `null` for `weekend_price_per_slot` to clear it.
    """

    category: str = Field(min_length=1, max_length=80)
    price_per_slot: int | None = Field(default=None, ge=0)
    weekend_price_per_slot: int | None = Field(default=None, ge=0)
    slot_duration_minutes: int | None = Field(default=None, ge=15, le=1440)
    booking_mode: BookingMode | None = None
    is_paid_booking: bool | None = None
    allow_player_joins: bool | None = None
    allow_duration_extend: bool | None = None
    extension_step_minutes: int | None = Field(default=None, ge=5, le=1440)
    update_existing_available_slots: bool = True

    @field_validator("category")
    def validate_category(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("category must not be blank")
        return cleaned


class CategoryBulkUpdateOut(BaseModel):
    """Number of units and future available slots changed by a category edit."""

    updated_unit_count: int
    updated_available_slot_count: int


class VenuePresetCategoryOut(BaseModel):
    """One selectable service category with its default unit naming."""

    name: str
    unit_prefix: str
    suggested_slot_duration_minutes: int


class VenuePresetOut(BaseModel):
    """A guided-onboarding venue type and its predefined categories."""

    key: str
    label: str
    categories: list[VenuePresetCategoryOut] = Field(default_factory=list)
    free_text: bool = False


class FacilityBulkCreate(BaseModel):
    """Generate `count` numbered units in one transaction.

    `price_per_slot` follows the project convention and is an integer in paise.
    Extension settings mirror single-unit creation and apply to every unit.
    """

    category: str = Field(min_length=1, max_length=80)
    unit_prefix: str = Field(min_length=1, max_length=80)
    start_number: int = Field(default=1, ge=1, le=9999)
    count: int = Field(default=1, ge=1, le=8)
    price_per_slot: int = Field(default=0, ge=0)
    is_paid: bool = True
    slot_duration_minutes: int = Field(default=60, ge=15, le=1440)
    allow_extension: bool = False
    extension_increment_mins: int | None = Field(default=None, ge=5, le=1440)


class VenuePhotoOut(BaseModel):
    photos: list[str]


class QuotaUnlockVerify(BaseModel):
    """Razorpay callback fields; manual UPI verification requires a valid UTR."""

    razorpay_order_id: str | None = None
    razorpay_payment_id: str | None = None
    razorpay_signature: str | None = None
    order_id: str | None = None
    confirm_manual: bool = False
    # 12-35 alphanumeric characters; short, blank or punctuated references are rejected.
    utr: str | None = Field(default=None, pattern=r"^[A-Za-z0-9]{12,35}$")


class PaymentOrderOut(BaseModel):
    gateway_order_id: str
    amount_paise: int
    status: str
    purpose: str


class VenueStaffCreate(BaseModel):
    staff_name: str = Field(min_length=1, max_length=100)
    staff_phone: str = Field(min_length=8, max_length=20)
    staff_role: Literal["manager", "desk"] = "desk"


class VenueStaffOut(BaseModel):
    id: int
    venue_id: int
    user_id: int
    staff_name: str
    staff_phone: str
    staff_role: Literal["manager", "desk"] = "desk"
    is_active: bool
    created_at: datetime


class CounterFacilityOut(BaseModel):
    id: int
    venue_id: int
    venue_name: str
    name: str
    sport_or_category: str
    category: str | None = Field(default=None, max_length=80)
    is_paid_booking: bool
    price_per_slot_paise: int
    slot_duration_minutes: int
    payment_mode: str = "BOTH"
    booking_mode: BookingMode = "BOTH"
    weekend_price: Decimal | None = None
    duration_prices_json: str | None = None
    is_active: bool
    allow_player_joins: bool = True
    allow_duration_extend: bool = True
    extension_step_minutes: int | None = None


class WhatsAppLinkOut(BaseModel):
    """Digits used by wa.me plus the encoded standee link for an owner's venue."""

    whatsapp_number: str | None
    whatsapp_link: str | None


class FollowUpSettingsUpdate(BaseModel):
    followup_recall_days: int = Field(default=15, ge=1, le=365)
    # Partial overrides are allowed; missing keys keep their defaults.
    followup_templates: dict[str, str] | None = None

    @field_validator("followup_templates")
    def validate_templates(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        if value is None:
            return None
        cleaned: dict[str, str] = {}
        for key, template in value.items():
            if key not in FOLLOWUP_TRIGGER_KEYS:
                raise ValueError(f"Unknown follow-up template key: {key}")
            cleaned[key] = template.strip()[:1000]
        return cleaned


class FollowUpLogCreate(BaseModel):
    customer_phone: str = Field(min_length=8, max_length=32)
    trigger_type: FollowUpTrigger
    status: Literal["sent", "snoozed"] = "sent"
    snooze_days: int = Field(default=7, ge=1, le=90)


class FollowUpLogOut(BaseModel):
    id: int
    venue_id: int
    customer_phone: str
    trigger_type: FollowUpTrigger
    status: Literal["sent", "snoozed"]
    snooze_until: datetime | None = None
    created_at: datetime


class FollowUpItemOut(BaseModel):
    customer_name: str
    customer_phone: str
    trigger_type: FollowUpTrigger
    trigger_reason: str
    milestone_label: str
    total_completed_visits: int
    last_visit_date: date | None = None
    has_upcoming_booking: bool
    message: str
    whatsapp_link: str


class FollowUpLogHistoryOut(BaseModel):
    """A follow-up logged today (IST), shown with an Undo action in the owner UI."""

    id: int
    customer_name: str
    customer_phone: str
    trigger_type: FollowUpTrigger
    status: Literal["sent", "snoozed"]
    snooze_until: datetime | None = None
    created_at: datetime


class FollowUpsOut(BaseModel):
    venue_id: int
    venue_name: str
    followup_recall_days: int
    followup_templates: dict[str, str]
    due_count: int
    items: list[FollowUpItemOut]
    completed_today: list[FollowUpLogHistoryOut] = Field(default_factory=list)


ScheduleActionType = Literal[
    "SLOTS_GENERATED", "PRICE_UPDATED", "HOLIDAY_BLOCKED", "HOLIDAY_UNBLOCKED"
]
ExpiryAlertLevel = Literal["expired", "urgent", "warning", "ok"]


class FacilityScheduleLogOut(BaseModel):
    """One entry from the facility's schedule audit trail."""

    id: int
    venue_id: int
    facility_id: int
    actor_name: str | None = None
    action_type: str
    date_from: date | None = None
    date_to: date | None = None
    summary: str
    created_at: datetime


class FacilityDailyStatusOut(BaseModel):
    """Slot coverage and price range for one calendar day."""

    date: date
    available_count: int = 0
    booked_count: int = 0
    blocked_count: int = 0
    min_price_paise: int | None = None
    max_price_paise: int | None = None
    block_reason: str | None = None


class UpcomingHolidayOut(BaseModel):
    """A contiguous run of BLOCKED dates sharing the same reason."""

    date_from: date
    date_to: date
    reason: str
    blocked_slots_count: int


class ScheduleOverviewOut(BaseModel):
    """Coverage visibility for one facility, computed from real Slot rows."""

    venue_id: int
    facility_id: int
    facility_name: str
    coverage_start: date | None = None
    coverage_end: date | None = None
    days_remaining: int
    expiry_alert_level: ExpiryAlertLevel
    daily_status: list[FacilityDailyStatusOut] = Field(default_factory=list)
    upcoming_holidays: list[UpcomingHolidayOut] = Field(default_factory=list)
    recent_logs: list[FacilityScheduleLogOut] = Field(default_factory=list)


class ScheduleAlertOut(BaseModel):
    """A facility whose generated slots are close to running out."""

    venue_id: int
    facility_id: int
    facility_name: str
    category: str | None = None
    coverage_start: date | None = None
    coverage_end: date | None = None
    days_remaining: int
    expiry_alert_level: ExpiryAlertLevel


class UnblockRangeRequest(BaseModel):
    date_from: date
    date_to: date

    @model_validator(mode="after")
    def validate_range(self) -> "UnblockRangeRequest":
        if self.date_to < self.date_from:
            raise ValueError("date_to must be on or after date_from")
        return self


class UnblockRangeOut(BaseModel):
    venue_id: int
    facility_id: int
    date_from: date
    date_to: date
    updated_count: int


class SupportTicketCreate(BaseModel):
    """Owner-grievance form payload; the venue must belong to the signed-in owner."""

    venue_id: int = Field(ge=1)
    subject: str = Field(min_length=3, max_length=150)
    message: str = Field(min_length=5, max_length=5000)

    @field_validator("subject", "message")
    @classmethod
    def _clean_text(cls, value: str) -> str:
        cleaned = " ".join(value.split()) if value is not None else ""
        if not cleaned:
            raise ValueError("text must not be blank")
        return cleaned


class SupportTicketUpdate(BaseModel):
    """Super-Admin reply and/or resolution state for an owner support issue."""

    status: Literal["OPEN", "RESOLVED"] | None = None
    admin_reply: str | None = Field(default=None, max_length=5000)


class SupportTicketOut(BaseModel):
    id: int
    venue_id: int
    owner_id: int
    subject: str
    message: str
    status: Literal["OPEN", "RESOLVED"] = "OPEN"
    admin_reply: str | None = None
    created_at: datetime
    venue_name: str | None = None
    owner_name: str | None = None


class PublicVenueDiscoveryOut(BaseModel):
    """Lightweight storefront card for the public venue-discovery feed.

    `slug` is the token used by `/book/{slug}` (the immutable venue code), so a
    card can open live booking without knowing an internal database id.
    """

    slug: str
    venue_code: str
    name: str
    city: str
    address: str
    about_text: str | None = None
    is_verified: bool = False
    cover_photo_url: str | None = None
    categories: list[str] = Field(default_factory=list)
    starting_price_paise: int = 0


class PublicVenueOut(PublicPaymentOptionsOut):
    """Active venue details plus the facilities a customer can book.

    Payout credentials stay private; only the public key id and UPI VPA are exposed.
    """

    id: int
    name: str
    venue_code: str
    address: str
    city: str
    latitude: float | None = None
    longitude: float | None = None
    google_maps_url: str | None = None
    is_verified: bool = False
    payment_gateway: str = "razorpay"
    is_paid_active: bool
    included_facilities_quota: int
    paid_extra_facilities: int
    max_facilities: int = 3
    payout_mode: str
    venue_type: str | None = None
    photos_json: VenuePhotos = None
    house_rules: str | None = None
    about_text: str | None = None
    facilities: list[FacilityOut]
    whatsapp_deep_link: str | None
    pass_style: str = "standard"
    cancellation_cutoff_hours: int = 12
    max_free_bookings_per_day: int = 1
