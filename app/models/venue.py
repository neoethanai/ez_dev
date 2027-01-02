from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Index, Integer, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.user import utc_now


class Venue(Base):
    __tablename__ = "venues"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    owner_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    venue_code: Mapped[str] = mapped_column(String(20), unique=True, index=True, nullable=False)
    address: Mapped[str] = mapped_column(String(300), nullable=False)
    city: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    latitude: Mapped[float | None] = mapped_column(Float, index=True, nullable=True)
    longitude: Mapped[float | None] = mapped_column(Float, index=True, nullable=True)
    google_maps_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    business_category: Mapped[str | None] = mapped_column(String(50), nullable=True)
    registration_number: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Owner-supplied verification details, reviewed inside the admin portal.
    about_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    gstin: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # Guided onboarding: venue kind, up to 5 relative photo URLs, and house rules.
    venue_type: Mapped[str | None] = mapped_column(String(40), nullable=True)
    photos_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    house_rules: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Entry pass presentation: "standard" (bright confirmation card) or "qr_pass"
    # (dark QR gate pass). Migrated safely and non-destructively in ensure_schema().
    pass_style: Mapped[str] = mapped_column(
        String(20), default="standard", server_default="standard", nullable=False
    )
    is_verified: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    # GSTIN or Udyam registration number used for trade-name verification.
    business_reg_no: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Zero-waste two-gate verification: paid KYC attempt counter + confirmed name.
    verification_attempts: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    verified_trade_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    contact_phone: Mapped[str | None] = mapped_column(String(20), nullable=True)
    contact_phone_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    payout_mode: Mapped[str] = mapped_column(
        String(30), default="gateway_direct", server_default="gateway_direct", nullable=False
    )
    gateway_linked_account_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    owner_upi_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Direct-to-venue payments: customer money settles into the venue's own account.
    razorpay_account_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    razorpay_key_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Secret is stored for gateway signature verification but never serialized on GET.
    razorpay_key_secret: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # Plug-and-play gateway: "razorpay" | "cashfree" | "phonepe".
    payment_gateway: Mapped[str] = mapped_column(
        String(24), default="razorpay", server_default="razorpay", nullable=False
    )
    # Cashfree App ID or PhonePe Merchant ID (Razorpay keeps using razorpay_key_id).
    gateway_merchant_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    # Cashfree Secret Key or PhonePe Salt Key; never serialized on GET.
    gateway_secret_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    upi_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    upi_payee_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Admin-controlled switch: direct UPI / manual UTR checkout is opt-in only.
    allow_manual_upi: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    payment_mode: Mapped[str] = mapped_column(
        String(20), default="BOTH", server_default="BOTH", nullable=False
    )
    is_paid_active: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    suspension_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    included_facilities_quota: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False
    )
    paid_extra_facilities: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    # Number of distinct active facility categories included in the plan.
    # New venues start with 1 included category; 2nd+ requires paid quota unlock.
    max_facilities: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False
    )
    owner_cancellation_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    # Customer-facing booking policy. -1 means paid bookings are non-cancellable;
    # 0 means any time before the slot. Free bookings ignore the cutoff.
    cancellation_cutoff_hours: Mapped[int] = mapped_column(
        Integer, default=12, server_default="12", nullable=False
    )
    # 0 means unlimited. Only free bookings from /book are counted.
    max_free_bookings_per_day: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False
    )
    # Automatically keep future slots generated this many days ahead; 0 disables.
    auto_extend_days: Mapped[int] = mapped_column(
        Integer, default=14, server_default="14", nullable=False
    )
    followup_recall_days: Mapped[int] = mapped_column(
        Integer, default=15, server_default="15", nullable=False
    )
    # JSON-encoded overrides for the four follow-up message templates. NULL means defaults.
    followup_templates_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Per-venue booking/trust threshold overrides. NULL inherits the platform
    # default stored in ``platform_settings`` (see booking_service resolvers).
    override_cart_hold_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    override_checkout_hold_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    override_no_show_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    override_auto_unverify_threshold: Mapped[int | None] = mapped_column(Integer, nullable=True)
    override_auto_unverify_window_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)

    @property
    def has_razorpay_secret(self) -> bool:
        """Expose only the presence of the secret, never its plaintext value."""
        return bool((self.razorpay_key_secret or "").strip())

    @property
    def has_gateway_secret(self) -> bool:
        """Expose only the presence of the gateway secret, never its plaintext."""
        return bool((self.gateway_secret_key or "").strip())


class Facility(Base):
    __tablename__ = "facilities"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    venue_id: Mapped[int] = mapped_column(Integer, ForeignKey("venues.id"), index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    sport_or_category: Mapped[str] = mapped_column(String(80), nullable=False)
    # Sport/department/service group used for WhatsApp category selection and UI grouping.
    category: Mapped[str | None] = mapped_column(String(80), nullable=True)
    is_paid_booking: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    price_per_slot_paise: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    slot_duration_minutes: Mapped[int] = mapped_column(Integer, default=60, nullable=False)
    payment_mode: Mapped[str] = mapped_column(
        String(20), default="BOTH", server_default="BOTH", nullable=False
    )
    weekend_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    # Optional duration-tier map: {"30": paise, "60": paise, "90": paise, ...}.
    # NULL keeps the default sum-of-consecutive-slots pricing.
    duration_prices_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Sports/recreation units can host Open Games; private appointments cannot.
    allow_player_joins: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    # Duration extension: turf/court categories extend by default; fixed/appointment modes do not.
    allow_duration_extend: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    extension_step_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)

    @property
    def booking_mode(self) -> str:
        mode = (self.payment_mode or "BOTH").strip().upper()
        if mode == "ONLINE_ONLY":
            return "ONLINE"
        if mode == "PAY_AT_VENUE":
            return "WALK_IN"
        return "BOTH"


class FacilityScheduleLog(Base):
    """Audit trail for schedule changes made through the bulk facility actions."""

    __tablename__ = "facility_schedule_logs"
    __table_args__ = (
        Index("ix_facility_schedule_logs_venue_id", "venue_id"),
        Index("ix_facility_schedule_logs_facility_id", "facility_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    venue_id: Mapped[int] = mapped_column(Integer, ForeignKey("venues.id"), nullable=False)
    facility_id: Mapped[int] = mapped_column(Integer, ForeignKey("facilities.id"), nullable=False)
    actor_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    action_type: Mapped[str] = mapped_column(String(40), index=True, nullable=False)
    date_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    date_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    summary: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class VenueStaff(Base):
    __tablename__ = "venue_staff"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    venue_id: Mapped[int] = mapped_column(Integer, ForeignKey("venues.id"), index=True, nullable=False)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    staff_name: Mapped[str] = mapped_column(String(255), nullable=False)
    staff_phone: Mapped[str] = mapped_column(String(20), nullable=False)
    # RBAC sub-role: "manager" (edit pricing/cancel) or "desk" (reception-only).
    staff_role: Mapped[str] = mapped_column(
        String(10), default="desk", server_default="desk", nullable=False
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class SupportTicket(Base):
    """A portal-only owner grievance; no personal support channel is exposed."""

    __tablename__ = "support_tickets"
    __table_args__ = (
        Index("ix_support_tickets_venue_id", "venue_id"),
        Index("ix_support_tickets_owner_id", "owner_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    venue_id: Mapped[int] = mapped_column(Integer, ForeignKey("venues.id"), nullable=False)
    owner_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False)
    subject: Mapped[str] = mapped_column(String(150), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        String(10), default="OPEN", server_default="OPEN", nullable=False
    )
    admin_reply: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class PlatformPricingPlan(Base):
    __tablename__ = "platform_pricing_plans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    first_venue_paise: Mapped[int] = mapped_column(Integer, default=249900, nullable=False)
    first_venue_included_facilities: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    additional_venue_paise: Mapped[int] = mapped_column(Integer, default=199900, nullable=False)
    additional_venue_included_facilities: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    extra_facility_paise: Mapped[int] = mapped_column(Integer, default=99900, nullable=False)
    # Transparent pay-per-venue / pay-per-category monthly rates (integer paise).
    first_venue_price: Mapped[int] = mapped_column(
        Integer, default=249_900, server_default="249900", nullable=False
    )
    additional_venue_price: Mapped[int] = mapped_column(
        Integer, default=199_900, server_default="199900", nullable=False
    )
    additional_category_price: Mapped[int] = mapped_column(
        Integer, default=99_900, server_default="99900", nullable=False
    )
    effective_from: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, index=True, nullable=False
    )
    notice_message: Mapped[str | None] = mapped_column(String(300), nullable=True)
    # Super-Admin editable platform VPA for manual quota unlocks; falls back to env config.
    platform_upi_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)

    # Rule 46 GST configuration. Every value is Super-Admin editable; invoice
    # rendering and tax maths read these columns instead of hardcoded constants.
    gst_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    supplier_legal_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    supplier_trade_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    supplier_gstin: Mapped[str | None] = mapped_column(String(15), nullable=True)
    supplier_address: Mapped[str | None] = mapped_column(String(500), nullable=True)
    supplier_state_code: Mapped[str] = mapped_column(
        String(2), default="24", server_default="24", nullable=False
    )
    sac_code: Mapped[str] = mapped_column(
        String(20), default="998315", server_default="998315", nullable=False
    )
    gst_rate_percent: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("18.00"), server_default="18.00", nullable=False
    )
    gst_inclusive: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    invoice_prefix: Mapped[str] = mapped_column(
        String(5), default="EZB", server_default="EZB", nullable=False
    )
    assisted_setup_fee_inr: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("1000.00"), server_default="1000.00", nullable=False
    )


class PaymentTransaction(Base):
    __tablename__ = "payment_transactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    venue_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("venues.id"), nullable=True)
    purpose: Mapped[str] = mapped_column(String(50), nullable=False)
    gateway_order_id: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    gateway_payment_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Manual quota unlocks must persist the UTR supplied by the owner.
    manual_utr: Mapped[str | None] = mapped_column(String(35), nullable=True)
    gateway_linked_account_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    amount_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    included_facilities_quota: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="created", nullable=False)
    # Subscription renewals remember the quoted plan and why a charge failed.
    plan_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class CustomerFollowUpLog(Base):
    """A follow-up already sent or snoozed for a venue customer."""

    __tablename__ = "customer_followup_logs"
    __table_args__ = (
        Index("ix_customer_followup_logs_venue_phone", "venue_id", "customer_phone"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    venue_id: Mapped[int] = mapped_column(Integer, ForeignKey("venues.id"), index=True, nullable=False)
    customer_phone: Mapped[str] = mapped_column(String(32), nullable=False)
    trigger_type: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False)
    snooze_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class AdminAuditLog(Base):
    __tablename__ = "admin_audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    admin_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    target_type: Mapped[str] = mapped_column(String(20), index=True, nullable=False)
    target_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    action: Mapped[str] = mapped_column(String(20), nullable=False)
    reason: Mapped[str] = mapped_column(String(300), nullable=False)
    before_state: Mapped[str | None] = mapped_column(Text, nullable=True)
    after_state: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
