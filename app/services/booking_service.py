import hashlib
import hmac
import logging
import re
import secrets
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from fastapi import HTTPException, status
from sqlalchemy import and_, case, exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.sql import Select

from app.core.config import settings
from app.core.security import normalize_phone
from app.models.booking import Booking, BookingParticipant, RefundDispute
from app.models.slot import Slot
from app.models.user import User, utc_now
from app.models.venue import Facility, PaymentTransaction, Venue
from app.schemas.booking import (
    AdminRefundDisputeOut,
    AdminRefundDisputeResolveRequest,
    BookingCreateRequest,
    BookingFollowUpOut,
    BookingFollowUpUpdate,
    BookingOut,
    CancelBookingOut,
    CheckInResponse,
    CustomerCancelRequest,
    MarkRefundedRequest,
    OpenGameActionOut,
    OpenGameOut,
    OpenGameUpdate,
    OwnerBookingActionRequest,
    OwnerBookingOut,
    OwnerBookingsResponse,
    OwnerBookingsSummary,
    RaiseRefundDisputeRequest,
    RefundDisputeCreateRequest,
    RefundDisputeOut,
    RefundDisputeResolveRequest,
    RescheduleOut,
    RescheduleRequest,
    TicketItemOut,
    TicketOut,
    TicketParticipantOut,
    TicketQrOut,
    VenueContactOut,
    WalkInBookingRequest,
)
from app.schemas.cart import (
    CartBookingCreate,
    CartBookingOut,
    CartHoldCreate,
    CartHoldItemOut,
    CartHoldListOut,
    CartHoldRelease,
)
from app.schemas.payment import (
    ClaimUpiIn,
    OwnerPaymentVerifyIn,
    PaymentVerificationOut,
    RazorpayOrderOut,
    RazorpayVerifyIn,
)
from app.services import staff_service, whatsapp_service

SLOT_BOOKING_PURPOSE = "slot_booking"
RESCHEDULE_TOPUP_PURPOSE = "slot_reschedule_topup"
IST_TIMEZONE = ZoneInfo("Asia/Kolkata")
CUSTOMER_ACTION_CUTOFF_HOURS = 2
RESERVATION_HOLD_MINUTES = 10
UPI_CLAIM_HOLD_MINUTES = 30
PAYMENT_CLAIMED_STATUS = "PAYMENT_CLAIMED"
PAYOUT_MODE_GATEWAY_DIRECT = "gateway_direct"
PAYOUT_MODE_OWNER_UPI = "owner_upi_manual"
ONLINE_PAYMENT_METHODS = ("ONLINE", "RAZORPAY", "UPI")
QR_PAYLOAD_PREFIX = "EZZIBOOK"
REFUND_DUE_STATUSES = ("REFUND_DUE", "PARTIAL_REFUND_DUE", "REFUND_DISPUTED")
OPEN_DISPUTE_STATUSES = ("PENDING", "DISPUTED")
REFUND_CONTACT_VISIBLE_STATUSES = ("REFUND_DUE", "PARTIAL_REFUND_DUE", "REFUND_DISPUTED")
RAZORPAY_REFUND_REFERENCE_RE = re.compile(r"^rfnd_[A-Za-z0-9]+$")
UTR_REFERENCE_RE = re.compile(r"^[A-Za-z0-9]{12}$")
logger = logging.getLogger(__name__)


def _same_phone(left: str | None, right: str | None) -> bool:
    """Compare two phone numbers in a format-tolerant, safe way."""
    if not left or not right:
        return False
    try:
        return normalize_phone(str(left)) == normalize_phone(str(right))
    except HTTPException:
        return str(left).strip() == str(right).strip()


def _as_utc(value: datetime | None) -> datetime | None:
    """Normalise a stored timestamp before comparing it with ``utc_now()``.

    PostgreSQL returns timezone-aware values for ``DateTime(timezone=True)``
    columns, while SQLite returns naive ones for the same model. Comparing a
    naive value with an aware ``utc_now()`` raises ``TypeError`` (HTTP 500), so
    naive values are treated as UTC.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


ACTIVE_FREE_BOOKING_STATUSES = ("confirmed", "checked_in", "pending", "pending_payment")
FREE_BOOKING_LIMIT_DETAIL = (
    "You already have an active free booking for this date. "
    "Cancel or complete it before booking another free slot."
)


def _active_free_booking_count(
    db: Session, *, phone: str | None, venue_id: int, slot_date: date
) -> int:
    """Count this mobile's active free bookings at a venue on one date."""
    if not phone:
        return 0
    rows = db.execute(
        select(Booking.customer_phone, User.phone)
        .outerjoin(User, Booking.user_id == User.id)
        .where(
            Booking.venue_id == venue_id,
            Booking.slot_date == slot_date,
            Booking.amount_paise == 0,
            Booking.status.in_(ACTIVE_FREE_BOOKING_STATUSES),
            or_(
                Booking.status != "pending_payment",
                Booking.created_at
                > utc_now() - timedelta(minutes=RESERVATION_HOLD_MINUTES),
            ),
        )
    ).all()
    return sum(
        1
        for customer_phone, account_phone in rows
        if _same_phone(phone, customer_phone) or _same_phone(phone, account_phone)
    )


def _assert_free_booking_daily_limit(
    db: Session,
    *,
    phone: str | None,
    venue: Venue,
    slot_date: date,
    requested_count: int = 1,
) -> None:
    """Enforce the venue's per-day free booking cap (0 means unlimited)."""
    if not phone:
        return
    raw_limit = getattr(venue, "max_free_bookings_per_day", 1)
    try:
        max_free = int(raw_limit) if raw_limit is not None else 1
    except (TypeError, ValueError):
        max_free = 1
    if max_free <= 0:
        return
    existing = _active_free_booking_count(
        db, phone=phone, venue_id=venue.id, slot_date=slot_date
    )
    if existing + requested_count > max_free:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Free booking limit reached ({max_free} per day per mobile number at this venue). "
                "Cancel or reschedule your existing free booking in My Bookings and try again."
            ),
        )


def _assert_no_active_free_booking(
    db: Session,
    *,
    phone: str | None,
    venue_id: int,
    facility_id: int,
    slot_date: date,
    detail: str = FREE_BOOKING_LIMIT_DETAIL,
) -> None:
    """Anti-hoarding: one active free booking per mobile number, unit and date."""
    if not phone:
        return
    rows = db.execute(
        select(Booking.customer_phone, User.phone)
        .outerjoin(User, Booking.user_id == User.id)
        .where(
            Booking.venue_id == venue_id,
            Booking.facility_id == facility_id,
            Booking.slot_date == slot_date,
            Booking.amount_paise == 0,
            Booking.status.in_(ACTIVE_FREE_BOOKING_STATUSES),
            or_(
                Booking.status != "pending_payment",
                Booking.created_at
                > utc_now() - timedelta(minutes=RESERVATION_HOLD_MINUTES),
            ),
        )
    ).all()
    if any(
        _same_phone(phone, customer_phone) or _same_phone(phone, account_phone)
        for customer_phone, account_phone in rows
    ):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


def _active_participants(db: Session, booking_id: int) -> list[BookingParticipant]:
    """Return the players who currently hold a JOINED seat in an open game."""
    return db.execute(
        select(BookingParticipant).where(
            BookingParticipant.booking_id == booking_id,
            BookingParticipant.status == "JOINED",
        )
    ).scalars().all()


def _allow_player_joins(facility: Facility | None) -> bool:
    """Private appointment units never expose Open Game controls."""
    return bool(getattr(facility, "allow_player_joins", True)) if facility is not None else True


def _ticket_roster(db: Session, booking: Booking, allowed: bool) -> list[TicketParticipantOut]:
    """Public player names for the Open Game roster (never phone numbers)."""
    if not allowed:
        return []
    return [
        TicketParticipantOut(player_name=item.player_name)
        for item in _active_participants(db, booking.id)
    ]


def _notify_open_game_participants(
    participants: list[BookingParticipant], text: str
) -> None:
    """Send a participant update without letting WhatsApp failures break bookings."""
    for participant in participants:
        try:
            whatsapp_service.send_whatsapp_text(phone=participant.player_phone, text=text)
        except Exception as exc:  # pragma: no cover - defensive delivery guard
            logger.warning(
                "Open Game WhatsApp notification failed for participant %s: %s",
                participant.id,
                exc,
            )


def _slot_start_ist(slot: Slot) -> datetime:
    if slot.slot_date is None or slot.start_time is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Slot timing is unavailable",
        )
    return datetime.combine(slot.slot_date, slot.start_time, tzinfo=IST_TIMEZONE)


def _venue_cancellation_cutoff_hours(venue: Venue | None) -> int:
    """Read a venue's paid-booking cutoff with a safe fallback for old rows."""
    raw = getattr(venue, "cancellation_cutoff_hours", CUSTOMER_ACTION_CUTOFF_HOURS)
    try:
        return int(raw) if raw is not None else CUSTOMER_ACTION_CUTOFF_HOURS
    except (TypeError, ValueError):
        return CUSTOMER_ACTION_CUTOFF_HOURS


def _customer_action_cutoff(
    slot: Slot, venue: Venue | None = None, *, is_free: bool = False
) -> datetime:
    start = _slot_start_ist(slot)
    if is_free:
        return start
    hours = _venue_cancellation_cutoff_hours(venue)
    return start if hours < 0 else start - timedelta(hours=hours)


def _customer_can_manage_slot(
    slot: Slot, venue: Venue | None = None, *, is_free: bool = False
) -> bool:
    try:
        start = _slot_start_ist(slot)
        now = datetime.now(IST_TIMEZONE)
        if start <= now:
            return False
        if is_free:
            return True
        hours = _venue_cancellation_cutoff_hours(venue)
        return hours >= 0 and now <= start - timedelta(hours=hours)
    except HTTPException:
        return False


def _require_customer_action(
    db: Session,
    booking: Booking,
    slot: Slot,
    action: str,
    *,
    venue: Venue | None = None,
    is_free: bool | None = None,
) -> None:
    if venue is None:
        venue = db.get(Venue, booking.venue_id)
    free = int(booking.amount_paise or 0) == 0 if is_free is None else is_free
    start = _slot_start_ist(slot)
    now = datetime.now(IST_TIMEZONE)
    if start <= now:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{action} is closed once the slot has started",
        )
    if free:
        return
    hours = _venue_cancellation_cutoff_hours(venue)
    if hours < 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{action} is not available for paid bookings at this venue. Contact the venue.",
        )
    if now > start - timedelta(hours=hours):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{action} closed {hours} hours before the slot. Contact the venue.",
        )


def _slot_amount(db: Session, slot: Slot) -> tuple[Facility, Venue, int]:
    facility = db.get(Facility, slot.facility_id)
    if facility is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Facility not found")
    venue = db.get(Venue, facility.venue_id)
    if venue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found")
    effective_price = (
        slot.custom_price_paise
        if slot.custom_price_paise is not None
        else facility.price_per_slot_paise
    )
    amount_paise = 0 if (not facility.is_paid_booking or effective_price == 0) else effective_price
    return facility, venue, amount_paise


def _require_owner(owner: User) -> None:
    if owner.role != "owner":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only owners can verify entry tickets",
        )


def _generate_booking_code(db: Session) -> str:
    for _ in range(10):
        code = f"BK{secrets.randbelow(90000) + 10000}"
        exists = db.execute(select(Booking.id).where(Booking.booking_code == code)).first()
        if exists is None:
            return code
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Unable to generate a unique booking code",
    )


def _generate_gateway_order_id(db: Session) -> str:
    for _ in range(10):
        # Local reservation ids are deliberately distinct from Razorpay order ids
        # so checkout can tell whether a gateway order has already been created.
        order_id = f"ezbkorder_{secrets.token_hex(8)}"
        exists = db.execute(
            select(PaymentTransaction.id).where(PaymentTransaction.gateway_order_id == order_id)
        ).first()
        if exists is None:
            return order_id
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Unable to generate a unique gateway order id",
    )


def build_ticket_url(booking_code: str) -> str:
    """Public ENTRY PASS URL; always the public origin, never localhost."""
    base_url = whatsapp_service.public_base_url()
    return f"{base_url}/ticket/{booking_code}"


def build_qr_payload(booking_code: str) -> str:
    return f"{QR_PAYLOAD_PREFIX}:{booking_code}"


def build_owner_upi_link(venue: Venue, amount_paise: int, booking_code: str) -> str | None:
    """Return a zero-fee direct-to-owner UPI deep link when the venue uses UPI mode."""
    if not (getattr(venue, "allow_manual_upi", False) and getattr(venue, "is_verified", False)):
        return None
    if venue.payout_mode != PAYOUT_MODE_OWNER_UPI or not venue.owner_upi_id:
        return None
    amount_rupees = f"{amount_paise / 100:.2f}"
    return (
        f"upi://pay?pa={quote(venue.owner_upi_id, safe='@')}"
        f"&pn={quote(venue.name, safe='')}"
        f"&am={amount_rupees}"
        f"&cu=INR"
        f"&tn={quote(booking_code, safe='')}"
    )


def _normalized_payment_mode(value: str | None) -> str:
    mode = (value or "BOTH").strip().upper()
    return mode if mode in {"ONLINE_ONLY", "PAY_AT_VENUE", "BOTH"} else "BOTH"


def _venue_has_online_payment(venue: Venue | None) -> bool:
    if venue is None:
        return False
    has_razorpay = bool(
        (venue.razorpay_key_id or "").strip()
        and (venue.razorpay_key_secret or "").strip()
    )
    has_manual_upi = bool(
        getattr(venue, "allow_manual_upi", False)
        and getattr(venue, "is_verified", False)
        and (venue.upi_id or "").strip()
    )
    return has_razorpay or has_manual_upi


def public_payment_options(
    venue: Venue | None, facilities: list[Facility] | None = None
) -> dict[str, Any]:
    """Return only customer-safe payment capabilities; never return a secret."""
    if venue is None:
        return {
            "has_razorpay": False,
            "razorpay_key_id": None,
            "upi_id": None,
            "upi_payee_name": None,
            "allow_pay_at_venue": False,
        }
    has_razorpay = bool(
        (venue.razorpay_key_id or "").strip() and (venue.razorpay_key_secret or "").strip()
    )
    # Direct UPI / manual UTR checkout is opt-in and requires admin verification.
    allow_manual_upi = bool(
        getattr(venue, "allow_manual_upi", False) and getattr(venue, "is_verified", False)
    )
    modes = (
        {_normalized_payment_mode(getattr(item, "payment_mode", None)) for item in facilities}
        if facilities
        else {_normalized_payment_mode(getattr(venue, "payment_mode", None))}
    )
    pay_at_venue_modes = modes & {"BOTH", "PAY_AT_VENUE"}
    venue_mode = _normalized_payment_mode(getattr(venue, "payment_mode", None))
    if not pay_at_venue_modes and (
        venue_mode == "PAY_AT_VENUE"
        or (venue_mode == "BOTH" and not (has_razorpay or allow_manual_upi))
    ):
        # The venue-level Pay at Venue switch must not be defeated by a stale
        # unit-level ONLINE_ONLY flag, especially when no online route exists.
        pay_at_venue_modes = {venue_mode}
    return {
        "has_razorpay": has_razorpay,
        "razorpay_key_id": venue.razorpay_key_id if has_razorpay else None,
        "upi_id": ((venue.upi_id or "").strip() or None) if allow_manual_upi else None,
        "upi_payee_name": ((venue.upi_payee_name or "").strip() or None)
        if allow_manual_upi
        else None,
        "allow_pay_at_venue": bool(pay_at_venue_modes),
    }


def verify_razorpay_signature(
    key_secret: str, order_id: str, payment_id: str, signature: str
) -> bool:
    """Compare the gateway's HMAC-SHA256 signature in constant time (mockable)."""
    expected = hmac.new(
        key_secret.encode("utf-8"),
        f"{order_id}|{payment_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


def _normalize_refund_upi(value: str | None) -> str | None:
    cleaned = (value or "").strip()
    return cleaned or None


def _refund_status(booking: Booking) -> str:
    return (getattr(booking, "payment_status", "PAID") or "PAID").upper()


def _venue_support_phone(db: Session, venue: Venue | None) -> str | None:
    if venue is None:
        return None
    contact = (getattr(venue, "contact_phone", None) or "").strip()
    if contact:
        return contact
    owner = db.get(User, venue.owner_id)
    return (owner.phone or "").strip() or None if owner is not None else None


def _to_out(db: Session, booking: Booking) -> BookingOut:
    gateway_order_id: str | None = None
    linked_account_id: str | None = None
    if booking.payment_transaction_id is not None:
        payment = db.get(PaymentTransaction, booking.payment_transaction_id)
        if payment is not None:
            gateway_order_id = payment.gateway_order_id
            linked_account_id = payment.gateway_linked_account_id

    venue = db.get(Venue, booking.venue_id)
    facility = db.get(Facility, booking.facility_id)
    slot = db.get(Slot, booking.slot_id)
    payout_mode = venue.payout_mode if venue is not None else None
    upi_payment_link: str | None = None
    if (
        venue is not None
        and booking.status == "pending_payment"
        and booking.booking_source in {"web", "whatsapp"}
    ):
        upi_payment_link = build_owner_upi_link(venue, booking.amount_paise, booking.booking_code)

    latest_refund = db.execute(
        select(RefundDispute)
        .where(RefundDispute.booking_id == booking.id)
        .order_by(RefundDispute.id.desc())
    ).scalars().first()
    refund_amount_paise = (
        latest_refund.amount_paise
        if latest_refund is not None and latest_refund.status != "RESOLVED"
        else 0
    )
    booking_is_free = int(booking.amount_paise or 0) == 0
    can_manage = (
        slot is not None
        and booking.status == "confirmed"
        and booking.checked_in_at is None
        and _customer_can_manage_slot(slot, venue, is_free=booking_is_free)
    )
    reschedule_cutoff_at = (
        _customer_action_cutoff(slot, venue, is_free=booking_is_free)
        if slot is not None
        else None
    )

    return BookingOut(
        id=booking.id,
        booking_code=booking.booking_code,
        cart_group_code=getattr(booking, "cart_group_code", None),
        slot_id=booking.slot_id,
        facility_id=booking.facility_id,
        venue_id=booking.venue_id,
        venue_name=venue.name if venue is not None else None,
        venue_code=venue.venue_code if venue is not None else None,
        facility_name=facility.name if facility is not None else None,
        slot_date=slot.slot_date if slot is not None else None,
        start_time=slot.start_time if slot is not None else None,
        end_time=slot.end_time if slot is not None else None,
        booking_source=booking.booking_source,
        amount_paise=booking.amount_paise,
        status=booking.status,
        payment_method=getattr(booking, "payment_method", "ONLINE") or "ONLINE",
        payment_status=getattr(booking, "payment_status", "PAID") or "PAID",
        upi_utr=getattr(booking, "upi_utr", None),
        payment_claimed_at=getattr(booking, "payment_claimed_at", None),
        customer_refund_upi=getattr(booking, "customer_refund_upi", None),
        refund_reference=getattr(booking, "refund_reference", None),
        refunded_at=getattr(booking, "refunded_at", None),
        refund_escalated_at=getattr(booking, "refund_escalated_at", None),
        refund_escalation_note=getattr(booking, "refund_escalation_note", None),
        **public_payment_options(venue),
        gateway_order_id=gateway_order_id,
        confirmation_sent_via=booking.confirmation_sent_via,
        payout_mode=payout_mode,
        gateway_linked_account_id=linked_account_id,
        upi_payment_link=upi_payment_link,
        ticket_url=build_ticket_url(booking.booking_code),
        checked_in_at=booking.checked_in_at,
        cancellation_reason=getattr(booking, "cancellation_reason", None),
        cancelled_by=getattr(booking, "cancelled_by", None),
        refund_amount_paise=refund_amount_paise,
        can_cancel=can_manage,
        can_reschedule=can_manage,
        reschedule_cutoff_at=reschedule_cutoff_at,
        is_open_game=bool(getattr(booking, "is_open_game", False)),
        players_needed=int(getattr(booking, "players_needed", 0) or 0),
        skill_level=getattr(booking, "skill_level", None),
    )


def release_expired_reservations(db: Session) -> int:
    """Release slots whose payment/cart hold has elapsed.

    - ONLINE pending_payment rows: 10-minute reservation (RESERVATION_HOLD_MINUTES).
    - Cart HOLD rows: 5-minute cart window (STALE_HOLD_MINUTES).
    - Orphaned active unpaid rows on an "available" slot are cancelled defensively.

    This prevents abandoned holds from blocking later bookings and keeps the
    partial unique index ``uq_bookings_active_slot`` free for real bookings.
    """
    now = utc_now()
    stale_checkout_cutoff = now - timedelta(minutes=RESERVATION_HOLD_MINUTES)
    stale_cart_cutoff = now - timedelta(minutes=STALE_HOLD_MINUTES)
    expired_slots = db.execute(
        select(Slot)
        .where(
            or_(
                # Expired/abandoned online checkout (slot marked booked).
                and_(
                    Slot.status == "booked",
                    or_(
                        and_(
                            Slot.reserved_until.is_not(None),
                            Slot.reserved_until < now,
                        ),
                        exists(
                            select(Booking.id).where(
                                Booking.slot_id == Slot.id,
                                Booking.status == "pending_payment",
                                Booking.payment_status != "PAID",
                                Booking.created_at <= stale_checkout_cutoff,
                            )
                        ),
                    ),
                ),
                # Expired cart hold (slot marked hold).
                and_(
                    Slot.status == "hold",
                    or_(
                        and_(
                            Slot.reserved_until.is_not(None),
                            Slot.reserved_until < now,
                        ),
                        exists(
                            select(Booking.id).where(
                                Booking.slot_id == Slot.id,
                                func.upper(Booking.status) == CART_HOLD_STATUS,
                                or_(
                                    Booking.payment_status.is_(None),
                                    func.upper(Booking.payment_status) != "PAID",
                                ),
                                Booking.created_at <= stale_cart_cutoff,
                            )
                        ),
                    ),
                ),
                # Defensive: slot says available but an orphan unpaid active row remains.
                and_(
                    Slot.status == "available",
                    exists(
                        select(Booking.id).where(
                            Booking.slot_id == Slot.id,
                            func.upper(func.coalesce(Booking.status, "")).notin_(
                                ("CANCELLED", "NO_SHOW", "EXPIRED")
                            ),
                            or_(
                                Booking.payment_status.is_(None),
                                func.upper(Booking.payment_status) != "PAID",
                            ),
                            Booking.created_at <= stale_cart_cutoff,
                        )
                    ),
                ),
            )
        )
        .with_for_update()
    ).scalars().all()
    if not expired_slots:
        return 0

    released = 0
    for slot in expired_slots:
        pending = db.execute(
            select(Booking)
            .where(
                Booking.slot_id == slot.id,
                func.upper(func.coalesce(Booking.status, "")).notin_(
                    ("CANCELLED", "NO_SHOW", "EXPIRED")
                ),
                or_(
                    Booking.payment_status.is_(None),
                    func.upper(Booking.payment_status) != "PAID",
                ),
            )
            .with_for_update()
        ).scalars().all()
        for booking in pending:
            if booking.payment_transaction_id is not None:
                payment = db.get(PaymentTransaction, booking.payment_transaction_id)
                if payment is not None and payment.status == "created":
                    payment.status = "expired"
                    db.add(payment)
            if str(booking.status or "").strip().upper() in {
                "PENDING_PAYMENT",
                CART_HOLD_STATUS,
            }:
                db.delete(booking)
            else:
                booking.status = "CANCELLED"
                booking.payment_status = "CANCELLED"
                booking.cancelled_by = "SYSTEM"
                booking.cancellation_reason = (
                    "UPI payment claim expired"
                    if booking.status == PAYMENT_CLAIMED_STATUS
                    else "Cart/checkout hold expired"
                )
                db.add(booking)
        slot.status = "available"
        slot.reserved_until = None
        db.add(slot)
        released += 1

    db.commit()
    return released


def backfill_booking_slot_fields(db: Session) -> int:
    """Populate missing denormalized booking fields from their source records.

    Legacy customer bookings were created without ``slot_date``/``start_time`` or
    customer details, which made them invisible to the owner's "today" filter.
    This is safe to run on every startup because it only touches NULL columns.
    """
    rows = db.execute(
        select(Booking, Slot, User)
        .join(Slot, Booking.slot_id == Slot.id)
        .join(User, Booking.user_id == User.id)
        .where(
            or_(
                Booking.slot_date.is_(None),
                Booking.start_time.is_(None),
                Booking.customer_name.is_(None),
                Booking.customer_phone.is_(None),
            )
        )
    ).all()

    updated = 0
    for booking, slot, user in rows:
        if booking.slot_date is None:
            booking.slot_date = slot.slot_date
        if booking.start_time is None:
            booking.start_time = slot.start_time
        if booking.customer_name is None:
            booking.customer_name = user.full_name or user.phone
        if booking.customer_phone is None:
            booking.customer_phone = user.phone
        db.add(booking)
        updated += 1

    if updated:
        db.commit()
    return updated


def _send_entry_pass(db: Session, booking: Booking) -> None:
    """Send the digital ENTRY PASS with a reusable, zero-login pass link."""
    if getattr(booking, "wa_pass_sent_at", None) is not None:
        return
    # A cart shares one combined pass code across every unit, so send it once.
    if booking.cart_group_code:
        already_sent = db.execute(
            select(Booking.id).where(
                Booking.cart_group_code == booking.cart_group_code,
                Booking.wa_pass_sent_at.is_not(None),
            )
        ).first()
        if already_sent is not None:
            return
    user = db.get(User, booking.user_id)
    venue = db.get(Venue, booking.venue_id)
    facility = db.get(Facility, booking.facility_id)
    slot = db.get(Slot, booking.slot_id)
    if user is None or venue is None or facility is None or slot is None:
        return

    amount = "Free" if booking.amount_paise == 0 else f"₹{booking.amount_paise / 100:.2f}"
    pass_code = (booking.cart_group_code or booking.booking_code).strip().upper()
    body_text = "\n".join(
        [
            "🎟️ EZZIBOOK ENTRY PASS",
            f"{venue.name} · {facility.name}",
            f"{slot.slot_date.strftime('%d %b %Y')} · "
            f"{slot.start_time.strftime('%H:%M')} - {slot.end_time.strftime('%H:%M')}",
            f"Amount: {amount}",
        ]
    )
    whatsapp_service.send_whatsapp_ticket_cta(
        phone=user.phone,
        body_text=body_text,
        url=whatsapp_service.build_whatsapp_pass_url(pass_code, user.phone),
        footer_text=f"{pass_code} · Show this at the counter",
    )
    booking.wa_pass_sent_at = utc_now()
    db.add(booking)
    db.commit()


def _notify_owner_manual_upi(db: Session, booking: Booking, venue: Venue, customer: User) -> None:
    """Ask the owner to verify an incoming direct UPI payment."""
    owner = db.get(User, venue.owner_id)
    if owner is None:
        return
    text = "\n".join(
        [
            "💸 Direct UPI payment pending verification",
            f"Booking: {booking.booking_code}",
            f"Venue: {venue.name}",
            f"Amount: ₹{booking.amount_paise / 100:.2f}",
            f"Customer: {customer.phone}",
            "Confirm the payment in your UPI app, then verify the ticket in the owner dashboard.",
        ]
    )
    whatsapp_service.send_whatsapp_text(phone=owner.phone, text=text)


def _facility_payment_mode(facility: Facility, venue: Venue | None = None) -> str:
    mode = _normalized_payment_mode(getattr(facility, "payment_mode", None))
    if venue is not None and mode == "ONLINE_ONLY":
        venue_mode = _normalized_payment_mode(getattr(venue, "payment_mode", None))
        if venue_mode == "PAY_AT_VENUE" or (
            venue_mode == "BOTH" and not _venue_has_online_payment(venue)
        ):
            # A venue-level Pay at Venue switch must not be defeated by a stale
            # unit-level ONLINE_ONLY flag, especially with no online route.
            return "PAY_AT_VENUE"
    return mode


def create_booking(db: Session, user: User, payload: BookingCreateRequest) -> BookingOut:
    """Reserve an available slot and create either a confirmed free or a pending paid booking."""
    release_expired_reservations(db)

    slot = db.query(Slot).filter(Slot.id == payload.slot_id).with_for_update().first()
    if slot is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Slot not found")
    if slot.status != "available":
        stale, holding = _slot_hold_state(db, slot, phone=user.phone)
        if not stale:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Slot is not available for booking",
            )
        _release_slot_hold(db, slot, holding)

    facility = db.get(Facility, slot.facility_id)
    if facility is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Facility not found")
    venue = db.get(Venue, facility.venue_id)
    if venue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found")
    if not venue.is_paid_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Venue registration payment is not active",
        )
    if payload.wa_token:
        # Burn the signed WhatsApp link before any slot mutation. A later
        # failure rolls this consumption back with the booking transaction.
        whatsapp_service.consume_whatsapp_booking_token(
            db,
            payload.wa_token,
            expected_phone=user.phone,
            expected_venue_code=venue.venue_code,
        )

    effective_price = (
        slot.custom_price_paise if slot.custom_price_paise is not None else facility.price_per_slot_paise
    )
    is_free_booking = not facility.is_paid_booking or effective_price == 0
    facility_payment_mode = _facility_payment_mode(facility, venue)

    if is_free_booking:
        _assert_no_active_free_booking(
            db,
            phone=user.phone,
            venue_id=venue.id,
            facility_id=facility.id,
            slot_date=slot.slot_date,
        )
        _assert_free_booking_daily_limit(
            db,
            phone=user.phone,
            venue=venue,
            slot_date=slot.slot_date,
        )

    requested_method = payload.payment_method
    if is_free_booking:
        payment_method = "FREE"
    else:
        if requested_method == "PAY_AT_VENUE":
            if facility_payment_mode == "ONLINE_ONLY":
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="This facility does not accept pay-at-venue bookings",
                )
            if (getattr(user, "no_show_count", 0) or 0) >= 2:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Online prepayment is required due to prior no-shows",
                )
            payment_method = "PAY_AT_VENUE"
        else:
            # Default ONLINE; if facility is PAY_AT_VENUE only, require PAY_AT_VENUE.
            if requested_method is None and facility_payment_mode == "PAY_AT_VENUE":
                payment_method = "PAY_AT_VENUE"
            else:
                if facility_payment_mode == "PAY_AT_VENUE":
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="This facility only accepts pay-at-venue bookings",
                    )
                payment_method = "ONLINE"

    slot.status = "booked"
    slot.reserved_until = (
        None
        if payment_method in {"FREE", "PAY_AT_VENUE"}
        else utc_now() + timedelta(minutes=RESERVATION_HOLD_MINUTES)
    )
    db.add(slot)

    payment: PaymentTransaction | None = None
    if payment_method == "FREE":
        amount_paise = 0
        booking_status = "confirmed"
        payment_status = "PAID"
        confirmation_sent_via: str | None = payload.booking_source
    elif payment_method == "PAY_AT_VENUE":
        amount_paise = effective_price
        booking_status = "confirmed"
        payment_status = "PENDING"
        confirmation_sent_via = payload.booking_source
    else:
        payment = PaymentTransaction(
            user_id=user.id,
            venue_id=venue.id,
            purpose=SLOT_BOOKING_PURPOSE,
            gateway_order_id=_generate_gateway_order_id(db),
            gateway_linked_account_id=(
                venue.gateway_linked_account_id
                if venue.payout_mode == PAYOUT_MODE_GATEWAY_DIRECT
                else None
            ),
            amount_paise=effective_price,
            status="created",
        )
        db.add(payment)
        db.flush()
        amount_paise = effective_price
        booking_status = "pending_payment"
        payment_status = "PENDING"
        confirmation_sent_via = None

    booking = Booking(
        booking_code=_generate_booking_code(db),
        user_id=user.id,
        slot_id=slot.id,
        facility_id=facility.id,
        venue_id=venue.id,
        slot_date=slot.slot_date,
        start_time=slot.start_time,
        customer_name=user.full_name or user.phone,
        customer_phone=user.phone,
        booking_source=payload.booking_source,
        amount_paise=amount_paise,
        status=booking_status,
        payment_method=payment_method,
        payment_status=payment_status,
        payment_transaction_id=payment.id if payment is not None else None,
        confirmation_sent_via=confirmation_sent_via,
    )
    _cancel_unpaid_slot_holds(db, slot)
    db.add(booking)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        label = _cart_slot_label(
            facility, slot.slot_date, slot.start_time, slot.end_time
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_integrity_conflict_detail(exc, [label]),
        ) from exc
    db.refresh(booking)

    if payment_method in {"FREE", "PAY_AT_VENUE"}:
        _send_entry_pass(db, booking)
    elif payment_method == "ONLINE" and venue.payout_mode == PAYOUT_MODE_OWNER_UPI:
        _notify_owner_manual_upi(db, booking, venue, user)
    return _to_out(db, booking)



def _generate_cart_group_code(db: Session) -> str:
    for _ in range(10):
        code = f"BK{secrets.token_hex(3).upper()}"
        exists = db.execute(
            select(Booking.id).where(Booking.cart_group_code == code)
        ).first()
        if exists is None:
            return code
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Unable to generate a unique cart code",
    )


def _cart_item_price(facility: Facility, slot: Slot, slot_date: date) -> int:
    if not facility.is_paid_booking:
        return 0
    if slot.custom_price_paise is not None:
        return max(0, int(slot.custom_price_paise))
    if slot_date.weekday() >= 5 and facility.weekend_price is not None:
        return max(0, int(facility.weekend_price))
    return max(0, int(facility.price_per_slot_paise or 0))


def _cart_slot_label(
    facility: Facility, slot_date: date, start_time: time, end_time: time
) -> str:
    """Unit • date • start-end label used in cart conflict details."""
    return (
        f"{facility.name} • {slot_date.isoformat()} • "
        f"{start_time.strftime('%H:%M')}–{end_time.strftime('%H:%M')}"
    )


def _phone_digits(phone: str | None) -> str:
    """Last 10 digits so '+91 98765 43210' matches '9876543210'."""
    digits = re.sub(r"\D", "", phone or "")
    return digits[-10:]


def _slot_conflict_detail(
    facility: Facility,
    slot_date: date,
    slot: Slot,
    holding: Booking | None,
) -> str:
    """Name the unit, date, time and status that actually blocked the slot."""
    label = _cart_slot_label(facility, slot_date, slot.start_time, slot.end_time)
    booking_status = str((holding.status if holding else "") or "").strip().upper()
    payment_status = str(
        (holding.payment_status if holding else "") or ""
    ).strip().upper()
    if payment_status == "PAID" or booking_status in {"CONFIRMED", "COMPLETED"}:
        reason = "already booked by another customer"
    elif booking_status in {
        "HOLD",
        "PENDING",
        "PENDING_PAYMENT",
        PAYMENT_CLAIMED_STATUS,
    }:
        return (
            f"{label} is currently in checkout by another user — "
            "try again in a few mins or pick another slot"
        )
    elif booking_status:
        reason = f"unavailable ({booking_status.lower()})"
    else:
        reason = "no longer available"
    return (
        f"{label} • {slot.status}: {reason}. "
        "Remove it from your cart and try again."
    )


def _integrity_conflict_detail(
    exc: IntegrityError, slot_context: list[str] | None = None
) -> str:
    """Describe the real conflicting constraint instead of blaming every slot."""
    message = str(getattr(exc, "orig", exc))
    if "uq_bookings_active_slot" in message:
        slots = "; ".join(slot_context or [])
        if slots:
            return (
                f"{slots} is currently in checkout by another user — "
                "try again in a few mins or pick another slot"
            )
        return (
            "The selected slot is currently in checkout by another user — "
            "try again in a few mins or pick another slot"
        )
    constraint = re.search(r'constraint "([^"]+)"', message)
    if constraint:
        return (
            f"Booking could not be completed ({constraint.group(1)}). "
            "Refresh and try again."
        )
    return (
        "Booking could not be completed because of a database conflict. "
        "Refresh and try again."
    )


STALE_HOLD_MINUTES = 5
_HOLD_SLOT_STATUSES = {"hold", "pending", "pending_payment", "payment_claimed"}


def _slot_hold_state(
    db: Session,
    slot: Slot,
    now: datetime | None = None,
    phone: str | None = None,
    user_id: int | None = None,
) -> tuple[bool, Booking | None]:
    """Classify a slot hold.

    Returns ``(stale, holding)`` where ``stale`` means the slot should be treated
    as AVAILABLE because its booking expired, stayed unpaid or was cancelled.
    An unpaid cart hold owned by the same ``phone``/``user_id`` is always reusable,
    so one customer's multi-court checkout never collides with itself.
    """
    status = str(slot.status or "").strip().lower()
    if status == "available":
        return False, None
    now = now or utc_now()
    holding = db.execute(
        select(Booking)
        .where(Booking.slot_id == slot.id)
        .order_by(Booking.created_at.desc())
        .with_for_update()
    ).scalars().first()
    if holding is None:
        # Orphaned slot status with no booking row: treat as reusable.
        return True, None
    holding_status = str(holding.status or "").strip().upper()
    payment_status = str(holding.payment_status or "").strip().upper()
    if holding_status in {"CANCELLED", "NO_SHOW", "EXPIRED"}:
        return True, holding
    if payment_status == "PAID":
        return False, holding
    open_hold = holding_status in {
        "HOLD",
        "PENDING",
        "PENDING_PAYMENT",
        PAYMENT_CLAIMED_STATUS,
    }
    reserved_until = _as_utc(slot.reserved_until)
    holding_created_at = _as_utc(holding.created_at)
    expired = (
        open_hold
        and reserved_until is not None
        and reserved_until <= now
    )
    stale_unpaid = (
        open_hold
        and holding_created_at is not None
        and holding_created_at <= now - timedelta(minutes=STALE_HOLD_MINUTES)
    )
    phone_key = _phone_digits(phone)
    same_phone_hold = (
        bool(phone_key)
        and open_hold
        and payment_status != "PAID"
        and _phone_digits(holding.customer_phone)[-10:] == phone_key[-10:]
    )
    same_user_hold = (
        user_id is not None
        and open_hold
        and payment_status != "PAID"
        and getattr(holding, "user_id", None) == user_id
    )
    if expired or stale_unpaid or same_phone_hold or same_user_hold:
        return True, holding
    # Defensive: any unpaid, non-PAID row that is no longer an active hold is stale.
    if not open_hold and payment_status != "PAID":
        return True, holding
    return False, holding


def _cancel_unpaid_slot_holds(
    db: Session,
    slot: Slot,
    phone: str | None = None,
    user_id: int | None = None,
) -> int:
    """Cancel abandoned unpaid holds so ``uq_bookings_active_slot`` cannot collide.

    The partial unique index only ignores CANCELLED/NO_SHOW/EXPIRED rows, so any
    unpaid, non-cancelled row left behind by an abandoned checkout would block the
    next booking for this slot. Cancel ALL such rows (not just one) and flush
    immediately before a new booking insert.
    """
    rows = db.execute(
        select(Booking)
        .where(
            Booking.slot_id == slot.id,
            func.upper(func.coalesce(Booking.status, "")).notin_(
                ("CANCELLED", "NO_SHOW", "EXPIRED")
            ),
            or_(
                Booking.payment_status.is_(None),
                func.upper(Booking.payment_status) != "PAID",
            ),
        )
        .with_for_update()
    ).scalars().all()
    cancelled = 0
    for row in rows:
        if row.payment_transaction_id is not None:
            payment = db.get(PaymentTransaction, row.payment_transaction_id)
            if payment is not None and payment.status == "created":
                payment.status = "expired"
                db.add(payment)
        if str(row.status or "").strip().upper() == CART_HOLD_STATUS:
            db.delete(row)
        else:
            row.status = "CANCELLED"
            row.payment_status = "CANCELLED"
            row.cancelled_by = "SYSTEM"
            row.cancellation_reason = "Slot rebooked after an abandoned unpaid hold"
            db.add(row)
        cancelled += 1
    if cancelled:
        db.flush()
    return cancelled


def _release_slot_hold(db: Session, slot: Slot, holding: Booking | None) -> None:
    """Free a stale HOLD/PENDING slot so it can be booked again."""
    _cancel_unpaid_slot_holds(
        db,
        slot,
        holding.customer_phone if holding else None,
        getattr(holding, "user_id", None) if holding else None,
    )
    slot.status = "available"
    slot.reserved_until = None
    db.add(slot)
    # Flush the cancellations before the new booking insert; the partial unique
    # index on slot_id would otherwise still see the released row.
    db.flush()


CART_HOLD_STATUS = "HOLD"


def _cart_hold_deadline(start: datetime) -> datetime:
    return start + timedelta(minutes=STALE_HOLD_MINUTES)


def _slot_duration_minutes(slot: Slot) -> int:
    if not slot.start_time or not slot.end_time:
        return 60
    start = datetime.combine(date.min, slot.start_time)
    end = datetime.combine(date.min, slot.end_time)
    if end <= start:
        end += timedelta(days=1)
    return max(15, int((end - start).total_seconds() // 60))


def _cart_hold_owner_filter(user: User) -> Any:
    """Match a customer's cart holds by account id or verified phone number."""
    phone_key = _phone_digits(user.phone)[-10:]
    phones = [user.phone] if user.phone else []
    if phone_key:
        phones.append(phone_key)
    return or_(
        Booking.user_id == user.id,
        Booking.customer_phone.in_(phones) if phones else False,
    )


def _hold_view(
    booking: Booking, slot: Slot, facility: Facility, deadline: datetime
) -> CartHoldItemOut:
    return CartHoldItemOut(
        hold_code=str(booking.booking_code or ""),
        slot_id=slot.id,
        facility_id=facility.id,
        facility_name=facility.name,
        category=getattr(facility, "category", None),
        booking_date=slot.slot_date,
        start_time=slot.start_time,
        end_time=slot.end_time,
        duration_minutes=_slot_duration_minutes(slot),
        price_paise=int(getattr(booking, "amount_paise", 0) or 0),
        expires_at=deadline,
    )


def hold_cart_slots(db: Session, user: User, payload: CartHoldCreate) -> CartHoldListOut:
    """Lock every add-to-cart slot to this customer for STALE_HOLD_MINUTES."""
    now = utc_now()
    deadline = _cart_hold_deadline(now)
    stale_cutoff = now - timedelta(minutes=STALE_HOLD_MINUTES)
    venue = db.execute(
        select(Venue).where(
            func.upper(Venue.venue_code) == payload.venue_slug.strip().upper(),
            Venue.is_paid_active.is_(True),
        )
    ).scalars().first()
    if venue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found")
    holder_phone = (payload.customer_phone or "").strip() or (user.phone or "")
    phone_key = _phone_digits(holder_phone)[-10:]
    hold_code = _generate_cart_group_code(db)
    seen: set[tuple[int, date, time]] = set()
    holds: list[CartHoldItemOut] = []
    try:
        for item in payload.items:
            item_key = (item.facility_id, item.booking_date, item.start_time)
            if item_key in seen:
                continue
            seen.add(item_key)
            slot = db.execute(
                select(Slot)
                .where(
                    Slot.facility_id == item.facility_id,
                    Slot.slot_date == item.booking_date,
                    Slot.start_time == item.start_time,
                )
                .with_for_update()
            ).scalars().first()
            if slot is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Slot not found for facility {item.facility_id}",
                )
            facility = db.get(Facility, slot.facility_id)
            if facility is None or facility.venue_id != venue.id or not facility.is_active:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Cart contains a unit from another venue or an inactive unit",
                )
            existing: Booking | None = None
            if str(slot.status or "").strip().lower() != "available":
                holding = db.execute(
                    select(Booking)
                    .where(
                        Booking.slot_id == slot.id,
                        func.upper(Booking.status).in_(
                            (
                                CART_HOLD_STATUS,
                                "PENDING",
                                "PENDING_PAYMENT",
                                PAYMENT_CLAIMED_STATUS,
                            )
                        ),
                        or_(
                            Booking.payment_status.is_(None),
                            func.upper(Booking.payment_status) != "PAID",
                        ),
                    )
                    .order_by(Booking.created_at.desc())
                    .with_for_update()
                ).scalars().first()
                if holding is not None:
                    owned = holding.user_id == user.id or (
                        bool(phone_key)
                        and _phone_digits(holding.customer_phone)[-10:] == phone_key
                    )
                    holding_created_at = _as_utc(holding.created_at)
                    reserved_until = _as_utc(slot.reserved_until)
                    expired = (
                        holding_created_at is None
                        or holding_created_at <= stale_cutoff
                        or (
                            reserved_until is not None
                            and reserved_until <= now
                        )
                    )
                    if not owned and not expired:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail=_slot_conflict_detail(
                                facility, item.booking_date, slot, holding
                            ),
                        )
                    if owned and str(holding.status or "").upper() == CART_HOLD_STATUS:
                        existing = holding
                    else:
                        _release_slot_hold(db, slot, holding)
            price = _cart_item_price(facility, slot, item.booking_date)
            slot.status = "hold"
            slot.reserved_until = deadline
            db.add(slot)
            if existing is None:
                existing = Booking(
                    booking_code=_generate_booking_code(db),
                    cart_group_code=hold_code,
                    user_id=user.id,
                    slot_id=slot.id,
                    facility_id=facility.id,
                    venue_id=venue.id,
                    slot_date=slot.slot_date,
                    start_time=slot.start_time,
                    customer_name=user.full_name,
                    customer_phone=holder_phone or None,
                    booking_source="web",
                    amount_paise=price,
                    status=CART_HOLD_STATUS,
                    payment_method=CART_HOLD_STATUS,
                    payment_status="PENDING",
                )
                db.add(existing)
            else:
                # Re-adding the same slot refreshes the 5-minute window.
                existing.created_at = now
                existing.cart_group_code = hold_code
                existing.customer_phone = holder_phone or existing.customer_phone
                existing.amount_paise = price
                db.add(existing)
            holds.append(_hold_view(existing, slot, facility, deadline))
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError as exc:
        # A stale full-unique index (or a racing checkout) must answer 409, not 500.
        db.rollback()
        labels = [
            f"{hold.facility_name} • {hold.booking_date.isoformat()} • "
            f"{hold.start_time.strftime('%H:%M')}–{hold.end_time.strftime('%H:%M')}"
            for hold in holds
        ]
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_integrity_conflict_detail(exc, labels),
        ) from exc
    return CartHoldListOut(
        holds=holds, expires_in_seconds=STALE_HOLD_MINUTES * 60
    )


def release_cart_holds(db: Session, user: User, payload: CartHoldRelease) -> int:
    """Free cart-held slots immediately when the customer removes or cancels."""
    slot_ids = {slot_id for slot_id in payload.slot_ids if slot_id > 0}
    if not slot_ids:
        return 0
    rows = db.execute(
        select(Booking, Slot)
        .join(Slot, Slot.id == Booking.slot_id)
        .where(
            Booking.slot_id.in_(slot_ids),
            func.upper(Booking.status) == CART_HOLD_STATUS,
            or_(
                Booking.payment_status.is_(None),
                func.upper(Booking.payment_status) != "PAID",
            ),
            _cart_hold_owner_filter(user),
        )
        .with_for_update()
    ).all()
    released = 0
    for booking, slot in rows:
        db.delete(booking)
        if str(slot.status or "").strip().lower() in {"hold", "pending", "pending_payment"}:
            slot.status = "available"
            slot.reserved_until = None
            db.add(slot)
        released += 1
    if released:
        db.commit()
    return released


def active_cart_holds(
    db: Session, user: User, venue_slug: str | None = None
) -> CartHoldListOut:
    """Restore unexpired 5-minute cart holds and clear any that timed out."""
    now = utc_now()
    stale_cutoff = now - timedelta(minutes=STALE_HOLD_MINUTES)
    query = (
        select(Booking, Slot, Facility)
        .join(Slot, Slot.id == Booking.slot_id)
        .join(Facility, Facility.id == Booking.facility_id)
        .where(
            func.upper(Booking.status) == CART_HOLD_STATUS,
            _cart_hold_owner_filter(user),
        )
        .order_by(Booking.created_at.desc())
    )
    if venue_slug:
        query = (
            query.join(Venue, Venue.id == Booking.venue_id)
            .where(func.upper(Venue.venue_code) == venue_slug.strip().upper())
        )
    rows = db.execute(query).all()
    holds: list[CartHoldItemOut] = []
    released = 0
    for booking, slot, facility in rows:
        created_at = _as_utc(booking.created_at)
        deadline = _cart_hold_deadline(created_at or now)
        reserved_until = _as_utc(slot.reserved_until)
        expired = (
            created_at is None
            or created_at <= stale_cutoff
            or deadline <= now
            or (reserved_until is not None and reserved_until <= now)
            or str(slot.status or "").strip().lower() != "hold"
        )
        if expired:
            db.delete(booking)
            if str(slot.status or "").strip().lower() == "hold":
                slot.status = "available"
                slot.reserved_until = None
                db.add(slot)
            released += 1
            continue
        holds.append(_hold_view(booking, slot, facility, deadline))
    if released:
        db.commit()
    return CartHoldListOut(
        holds=holds, expires_in_seconds=STALE_HOLD_MINUTES * 60
    )


def create_cart_booking(
    db: Session, user: User, payload: CartBookingCreate
) -> CartBookingOut:
    """Reserve every slot in one transaction; any conflict rolls the whole cart back."""
    release_expired_reservations(db)

    venue = db.execute(
        select(Venue)
        .where(
            func.upper(Venue.venue_code) == payload.venue_slug.strip().upper(),
            Venue.is_paid_active.is_(True),
        )
        .with_for_update()
    ).scalars().first()
    if venue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found")
    if payload.wa_token:
        # Burn the signed WhatsApp link inside this booking transaction so a
        # forwarded or replayed link cannot create a second booking.
        whatsapp_service.consume_whatsapp_booking_token(
            db,
            payload.wa_token,
            expected_phone=user.phone,
            expected_venue_code=venue.venue_code,
        )

    normalized_items = sorted(
        payload.items,
        key=lambda item: (item.facility_id, item.booking_date, item.start_time),
    )
    seen_slots: set[tuple[int, date, time]] = set()
    holder_phone = payload.customer_phone.strip() or user.phone
    locked: list[tuple[Any, Slot, Facility, int]] = []
    try:
        for item in normalized_items:
            key = (item.facility_id, item.booking_date, item.start_time)
            if key in seen_slots:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Duplicate slot in cart",
                )
            seen_slots.add(key)
            slot = db.execute(
                select(Slot)
                .where(
                    Slot.facility_id == item.facility_id,
                    Slot.slot_date == item.booking_date,
                    Slot.start_time == item.start_time,
                )
                .with_for_update()
            ).scalars().first()
            if slot is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Slot not found for facility {item.facility_id}",
                )
            expected_end = (
                datetime.combine(date.min, item.start_time)
                + timedelta(minutes=item.duration_minutes)
            ).time()
            if slot.end_time != expected_end:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Slot duration does not match the requested time",
                )
            facility = db.get(Facility, slot.facility_id)
            if facility is None or facility.venue_id != venue.id or not facility.is_active:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Cart contains a unit from another venue or an inactive unit",
                )
            if slot.status != "available":
                stale, holding = _slot_hold_state(
                    db, slot, phone=holder_phone, user_id=user.id
                )
                if not stale:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=_slot_conflict_detail(
                            facility, item.booking_date, slot, holding
                        ),
                    )
                _release_slot_hold(db, slot, holding)
            locked.append(
                (item, slot, facility, _cart_item_price(facility, slot, item.booking_date))
            )
    except HTTPException:
        db.rollback()
        raise

    free_items = [
        (facility.id, item.booking_date)
        for item, _slot, facility, price in locked
        if price == 0
    ]
    if free_items:
        if len(free_items) != len(set(free_items)):
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Only one free slot per unit per date is allowed. "
                    "Remove the extra free slot and try again."
                ),
            )
        try:
            for facility_id, booking_date in set(free_items):
                _assert_no_active_free_booking(
                    db,
                    phone=holder_phone,
                    venue_id=venue.id,
                    facility_id=facility_id,
                    slot_date=booking_date,
                )
            for booking_date in {booking_date for _, booking_date in free_items}:
                _assert_free_booking_daily_limit(
                    db,
                    phone=holder_phone,
                    venue=venue,
                    slot_date=booking_date,
                    # Multiple units at the same time are one session, so a
                    # Court 2 + Court 3 cart counts once against the daily cap.
                    requested_count=len(
                        {
                            item.start_time
                            for item, _slot, _facility, price in locked
                            if price == 0 and item.booking_date == booking_date
                        }
                    ),
                )
        except HTTPException:
            db.rollback()
            raise

    modes = {_facility_payment_mode(facility, venue) for _, _, facility, _ in locked}
    any_paid = any(price > 0 for _, _, _, price in locked)
    requested_method = (payload.payment_method or "").strip().upper() or None
    if not any_paid:
        payment_method = "FREE"
    elif "ONLINE_ONLY" in modes and "PAY_AT_VENUE" in modes:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cart mixes online-only and pay-at-venue units; book them separately",
        )
    elif requested_method == "ONLINE":
        if modes == {"PAY_AT_VENUE"}:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="This facility only accepts pay-at-venue bookings",
            )
        payment_method = "ONLINE"
    elif requested_method == "PAY_AT_VENUE":
        if "ONLINE_ONLY" in modes:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="This facility does not accept pay-at-venue bookings",
            )
        payment_method = "PAY_AT_VENUE"
    elif modes == {"PAY_AT_VENUE"}:
        payment_method = "PAY_AT_VENUE"
    else:
        payment_method = "ONLINE"

    total_paise = sum(price for _, _, _, price in locked)
    payment: PaymentTransaction | None = None
    if payment_method == "ONLINE":
        payment = PaymentTransaction(
            user_id=user.id,
            venue_id=venue.id,
            purpose=SLOT_BOOKING_PURPOSE,
            gateway_order_id=_generate_gateway_order_id(db),
            gateway_linked_account_id=(
                venue.gateway_linked_account_id
                if venue.payout_mode == PAYOUT_MODE_GATEWAY_DIRECT
                else None
            ),
            amount_paise=total_paise,
            status="created",
        )
        db.add(payment)
        db.flush()

    group_code = _generate_cart_group_code(db)
    holder_name = payload.customer_name.strip() or user.full_name or user.phone
    booking_status = (
        "confirmed" if payment_method in {"FREE", "PAY_AT_VENUE"} else "pending_payment"
    )
    payment_status = "PENDING" if payment_method == "PAY_AT_VENUE" else (
        "PAID" if payment_method == "FREE" else "PENDING"
    )
    source = payload.booking_source if payload.booking_source in {"web", "whatsapp"} else "web"
    bookings: list[Booking] = []
    for item, slot, facility, price in locked:
        slot.status = "booked"
        slot.reserved_until = (
            utc_now() + timedelta(minutes=RESERVATION_HOLD_MINUTES)
            if payment_method == "ONLINE"
            else None
        )
        db.add(slot)
        _cancel_unpaid_slot_holds(db, slot)
        booking = Booking(
            booking_code=_generate_booking_code(db),
            cart_group_code=group_code,
            user_id=user.id,
            slot_id=slot.id,
            facility_id=facility.id,
            venue_id=venue.id,
            slot_date=slot.slot_date,
            start_time=slot.start_time,
            customer_name=holder_name,
            customer_phone=holder_phone,
            booking_source=source,
            amount_paise=price,
            status=booking_status,
            payment_method=payment_method,
            payment_status=payment_status,
            payment_transaction_id=payment.id if payment is not None else None,
            confirmation_sent_via=source if payment_method != "ONLINE" else None,
        )
        db.add(booking)
        bookings.append(booking)

    locked_labels = [
        _cart_slot_label(
            facility,
            item.booking_date,
            item.start_time,
            (
                datetime.combine(date.min, item.start_time)
                + timedelta(minutes=item.duration_minutes)
            ).time(),
        )
        for item, _slot, facility, _price in locked
    ]
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        conflicts: list[str] = []
        slot_context: list[str] = []
        for index, (item, _slot, _facility, _price) in enumerate(locked):
            current = db.execute(
                select(Slot).where(
                    Slot.facility_id == item.facility_id,
                    Slot.slot_date == item.booking_date,
                    Slot.start_time == item.start_time,
                )
            ).scalars().first()
            if current is None:
                continue
            label = locked_labels[index]
            active = db.execute(
                select(Booking.id).where(
                    Booking.slot_id == current.id,
                    func.upper(Booking.status).notin_(
                        ("CANCELLED", "NO_SHOW", "EXPIRED")
                    ),
                )
            ).first()
            if current.status != "available" or active is not None:
                slot_context.append(label)
            stale, _holding = _slot_hold_state(db, current, phone=holder_phone)
            if current.status != "available" and not stale:
                conflicts.append(f"{label} • {current.status}")
        if conflicts:
            detail = (
                f"{'; '.join(conflicts)}. "
                "Remove it from your cart and try again."
            )
        else:
            detail = _integrity_conflict_detail(exc, slot_context)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=detail,
        ) from exc

    for booking in bookings:
        db.refresh(booking)
        if payment_method in {"FREE", "PAY_AT_VENUE"}:
            _send_entry_pass(db, booking)
        elif payment_method == "ONLINE" and venue.payout_mode == PAYOUT_MODE_OWNER_UPI:
            _notify_owner_manual_upi(db, booking, venue, user)

    return CartBookingOut(
        cart_group_code=group_code,
        bookings=[_to_out(db, booking) for booking in bookings],
        total_paise=total_paise,
        gateway_order_id=payment.gateway_order_id if payment is not None else None,
        payment_method=payment_method,
        payment_status=payment_status,
        ticket_url=build_ticket_url(group_code),
    )


def _checkout_bookings(db: Session, booking_or_cart_code: str) -> list[Booking]:
    """Resolve either one booking code or a whole cart group code."""
    release_expired_reservations(db)
    code = booking_or_cart_code.strip().upper()
    rows = db.execute(
        select(Booking)
        .where(Booking.booking_code == code)
        .order_by(Booking.slot_date, Booking.start_time, Booking.id)
        .with_for_update()
    ).scalars().all()
    if not rows:
        rows = db.execute(
            select(Booking)
            .where(Booking.cart_group_code == code)
            .order_by(Booking.slot_date, Booking.start_time, Booking.id)
            .with_for_update()
        ).scalars().all()
    if not rows:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    return list(rows)


def _checkout_display_code(bookings: list[Booking]) -> str:
    group_codes = {
        str(booking.cart_group_code).upper()
        for booking in bookings
        if getattr(booking, "cart_group_code", None)
    }
    return group_codes.pop() if len(group_codes) == 1 else bookings[0].booking_code


def _checkout_venue(db: Session, bookings: list[Booking]) -> Venue:
    venue_ids = {booking.venue_id for booking in bookings}
    if len(venue_ids) != 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Checkout bookings must belong to one venue",
        )
    venue = db.get(Venue, bookings[0].venue_id)
    if venue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found")
    return venue


def _require_checkout_access(db: Session, bookings: list[Booking], user: User) -> None:
    if not all(_viewer_is_host(db=db, booking=booking, viewer=user) for booking in bookings):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")


def _checkout_payment(db: Session, bookings: list[Booking]) -> PaymentTransaction:
    payment_ids = {booking.payment_transaction_id for booking in bookings}
    if len(payment_ids) != 1 or None in payment_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This booking has no payable checkout transaction",
        )
    payment = db.get(PaymentTransaction, bookings[0].payment_transaction_id)
    if payment is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Payment transaction not found",
        )
    return payment


def _require_pending_checkout(bookings: list[Booking], allowed: set[str]) -> None:
    statuses = {str(booking.status).upper() for booking in bookings}
    if statuses <= allowed:
        return
    if statuses <= {PAYMENT_CLAIMED_STATUS}:
        return
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="This booking is not awaiting payment",
    )


def _notify_payment_decision(
    db: Session, booking: Booking, venue: Venue, approved: bool
) -> None:
    """Inform the customer when the owner approves or rejects a UPI claim."""
    user = db.get(User, booking.user_id)
    if user is None:
        return
    text = "\n".join(
        [
            "EzziBook payment update",
            f"Booking: {booking.booking_code}",
            f"Venue: {venue.name}",
            (
                "Your UPI payment was verified. Your ENTRY PASS is ready: "
                + build_ticket_url(booking.booking_code)
                if approved
                else "Your UPI claim was not approved and the slot has been released."
            ),
        ]
    )
    try:
        whatsapp_service.send_whatsapp_text(phone=user.phone, text=text)
    except Exception as exc:  # pragma: no cover - defensive delivery guard
        logger.warning(
            "Payment decision WhatsApp notification failed for booking %s: %s",
            booking.id,
            exc,
        )


def create_razorpay_order(
    db: Session, user: User, booking_or_cart_code: str
) -> RazorpayOrderOut:
    """Create or reuse one Razorpay order for a booking or an entire cart."""
    bookings = _checkout_bookings(db, booking_or_cart_code)
    _require_checkout_access(db, bookings, user)
    venue = _checkout_venue(db, bookings)
    options = public_payment_options(venue)
    if not options["has_razorpay"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This venue does not accept Razorpay payments",
        )
    _require_pending_checkout(bookings, {"PENDING_PAYMENT"})
    payment = _checkout_payment(db, bookings)
    if payment.status == "paid":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This booking has already been paid",
        )

    display_code = _checkout_display_code(bookings)
    amount_paise = sum(int(booking.amount_paise or 0) for booking in bookings)
    # Local ids start with ezbkorder_; gateway ids start with order_. Reuse the
    # gateway id on retries so repeated clicks never create duplicate orders.
    if not payment.gateway_order_id.startswith("order_"):
        try:
            response = httpx.post(
                f"{settings.RAZORPAY_API_URL.rstrip('/')}/orders",
                auth=(str(venue.razorpay_key_id), str(venue.razorpay_key_secret)),
                json={
                    "amount": amount_paise,
                    "currency": "INR",
                    "receipt": f"ezb_{display_code}_{secrets.token_hex(4)}",
                    "notes": {
                        "booking_code": display_code,
                        "venue_id": str(venue.id),
                        "purpose": SLOT_BOOKING_PURPOSE,
                    },
                },
                headers={"Idempotency-Key": payment.gateway_order_id},
                timeout=10,
            )
            response.raise_for_status()
            order_id = str(response.json()["id"])
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Razorpay order creation failed. Please try again.",
            ) from exc
        if not order_id:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Razorpay order creation failed. Please try again.",
            )
        payment.gateway_order_id = order_id
        db.add(payment)
        db.commit()
        db.refresh(payment)

    return RazorpayOrderOut(
        booking_code=display_code,
        order_id=payment.gateway_order_id,
        razorpay_key_id=str(venue.razorpay_key_id),
        amount_paise=amount_paise,
        ticket_url=build_ticket_url(display_code),
    )


def verify_razorpay_payment(
    db: Session, user: User, booking_or_cart_code: str, payload: RazorpayVerifyIn
) -> PaymentVerificationOut:
    """Verify the gateway signature and atomically confirm every cart booking."""
    bookings = _checkout_bookings(db, booking_or_cart_code)
    _require_checkout_access(db, bookings, user)
    venue = _checkout_venue(db, bookings)
    if not public_payment_options(venue)["has_razorpay"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This venue does not accept Razorpay payments",
        )
    payment = _checkout_payment(db, bookings)
    if payment.gateway_order_id != payload.razorpay_order_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Razorpay order does not match this booking",
        )
    if not verify_razorpay_signature(
        str(venue.razorpay_key_secret),
        payload.razorpay_order_id,
        payload.razorpay_payment_id,
        payload.razorpay_signature,
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid Razorpay payment signature",
        )

    display_code = _checkout_display_code(bookings)
    if payment.status == "paid" and all(
        str(booking.status).upper() == "CONFIRMED" for booking in bookings
    ):
        return PaymentVerificationOut(
            booking_code=display_code,
            status="CONFIRMED",
            approved=True,
            ticket_url=build_ticket_url(display_code),
            message="Payment already verified.",
        )

    if any(str(booking.status).upper() != "PENDING_PAYMENT" for booking in bookings):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This booking is no longer awaiting payment",
        )

    finalize_paid_transaction(
        db=db,
        gateway_order_id=payload.razorpay_order_id,
        gateway_payment_id=payload.razorpay_payment_id,
    )
    for booking in bookings:
        booking.payment_method = "RAZORPAY"
        booking.payment_status = "PAID"
        db.add(booking)
    db.commit()
    return PaymentVerificationOut(
        booking_code=display_code,
        status="CONFIRMED",
        approved=True,
        ticket_url=build_ticket_url(display_code),
        message="Payment verified. ENTRY PASS is ready.",
    )


def claim_upi_payment(
    db: Session, user: User, booking_or_cart_code: str, payload: ClaimUpiIn
) -> PaymentVerificationOut:
    """Record a customer's UPI payment claim and extend the hold by 30 minutes."""
    bookings = _checkout_bookings(db, booking_or_cart_code)
    _require_checkout_access(db, bookings, user)
    venue = _checkout_venue(db, bookings)
    options = public_payment_options(venue)
    if not options["upi_id"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This venue does not accept direct UPI payments",
        )
    _require_pending_checkout(bookings, {"PENDING_PAYMENT", PAYMENT_CLAIMED_STATUS})
    _checkout_payment(db, bookings)
    display_code = _checkout_display_code(bookings)
    now = utc_now()
    refund_upi = _normalize_refund_upi(getattr(payload, "customer_refund_upi", None))
    for booking in bookings:
        booking.status = PAYMENT_CLAIMED_STATUS
        booking.payment_method = "UPI"
        booking.payment_status = "PENDING"
        booking.upi_utr = payload.utr
        booking.payment_claimed_at = now
        if refund_upi:
            booking.customer_refund_upi = refund_upi
        slot = db.get(Slot, booking.slot_id)
        if slot is not None:
            slot.status = "booked"
            slot.reserved_until = now + timedelta(minutes=UPI_CLAIM_HOLD_MINUTES)
            db.add(slot)
        db.add(booking)
    db.commit()
    return PaymentVerificationOut(
        booking_code=display_code,
        status=PAYMENT_CLAIMED_STATUS,
        approved=False,
        ticket_url=build_ticket_url(display_code),
        message="Payment claim recorded. The owner will verify your transfer.",
    )


def switch_to_pay_at_venue(
    db: Session, user: User, booking_or_cart_code: str
) -> PaymentVerificationOut:
    """Convert an unpaid ONLINE booking to a confirmed pay-at-venue booking."""
    bookings = _checkout_bookings(db, booking_or_cart_code)
    _require_checkout_access(db, bookings, user)
    venue = _checkout_venue(db, bookings)
    if not public_payment_options(venue)["allow_pay_at_venue"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This venue does not accept pay-at-venue bookings",
        )
    if {str(booking.status).upper() for booking in bookings} != {"PENDING_PAYMENT"}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This booking is no longer awaiting payment",
        )
    payment = _checkout_payment(db, bookings)
    if payment.status == "paid":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This booking has already been paid",
        )
    display_code = _checkout_display_code(bookings)
    payment.status = "failed"
    db.add(payment)
    for booking in bookings:
        booking.payment_method = "PAY_AT_VENUE"
        booking.payment_status = "PENDING"
        booking.status = "confirmed"
        booking.confirmation_sent_via = booking.booking_source
        slot = db.get(Slot, booking.slot_id)
        if slot is not None:
            slot.status = "booked"
            slot.reserved_until = None
            db.add(slot)
        db.add(booking)
    db.commit()
    for booking in bookings:
        db.refresh(booking)
        _send_entry_pass(db, booking)
    return PaymentVerificationOut(
        booking_code=display_code,
        status="CONFIRMED",
        approved=True,
        ticket_url=build_ticket_url(display_code),
        message="Switched to Pay at Venue. Your ENTRY PASS is ready.",
    )


def owner_verify_payment(
    db: Session,
    owner: User,
    venue_id: int,
    booking_or_cart_code: str,
    payload: OwnerPaymentVerifyIn,
) -> PaymentVerificationOut:
    """Approve or reject a claimed UPI payment from the owner dashboard."""
    staff_service.require_owner(owner)
    staff_service.require_venue_access(db=db, user=owner, venue_id=venue_id)
    bookings = _checkout_bookings(db, booking_or_cart_code)
    if any(booking.venue_id != venue_id for booking in bookings):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    if any(str(booking.status).upper() != PAYMENT_CLAIMED_STATUS for booking in bookings):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This booking has no pending UPI claim",
        )
    venue = db.get(Venue, venue_id)
    if venue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found")
    payment = _checkout_payment(db, bookings)
    display_code = _checkout_display_code(bookings)

    for booking in bookings:
        slot = db.get(Slot, booking.slot_id)
        if payload.approve:
            booking.status = "confirmed"
            booking.payment_status = "PAID"
            booking.payment_method = "UPI"
            booking.confirmation_sent_via = booking.booking_source
            if slot is not None:
                slot.status = "booked"
                slot.reserved_until = None
                db.add(slot)
            db.add(booking)
            _send_entry_pass(db, booking)
        else:
            booking.status = "CANCELLED"
            booking.payment_status = "CANCELLED"
            booking.cancelled_by = "OWNER"
            booking.cancellation_reason = "UPI payment claim rejected"
            if slot is not None:
                slot.status = "available"
                slot.reserved_until = None
                db.add(slot)
            db.add(booking)
        _notify_payment_decision(db, booking, venue, payload.approve)

    if payload.approve and payment.status != "paid":
        payment.status = "paid"
        payment.gateway_payment_id = (
            payment.gateway_payment_id or f"upi_{secrets.token_hex(8)}"
        )
        db.add(payment)
    elif not payload.approve and payment.status != "paid":
        payment.status = "failed"
        db.add(payment)
    db.commit()

    return PaymentVerificationOut(
        booking_code=display_code,
        status="CONFIRMED" if payload.approve else "CANCELLED",
        approved=bool(payload.approve),
        ticket_url=build_ticket_url(display_code),
        message=(
            "Payment approved. ENTRY PASS sent."
            if payload.approve
            else "Payment claim rejected and slot released."
        ),
    )


def _cart_bookings(db: Session, group_code: str) -> list[Booking]:
    rows = db.execute(
        select(Booking)
        .where(Booking.cart_group_code == group_code.strip().upper())
        .order_by(Booking.slot_date, Booking.start_time, Booking.id)
    ).scalars().all()
    if not rows:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Cart ticket not found")
    return list(rows)


def get_cart_ticket(db: Session, group_code: str) -> TicketOut:
    """Build one combined ENTRY PASS for every unit in a shared cart."""
    bookings = _cart_bookings(db, group_code)
    first = bookings[0]
    venue = db.get(Venue, first.venue_id)
    facility = db.get(Facility, first.facility_id)
    slot = db.get(Slot, first.slot_id)
    if venue is None or facility is None or slot is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Booking details are incomplete",
        )
    items: list[TicketItemOut] = []
    for booking in bookings:
        unit = db.get(Facility, booking.facility_id)
        booked_slot = db.get(Slot, booking.slot_id)
        if unit is None or booked_slot is None:
            continue
        items.append(
            TicketItemOut(
                booking_code=booking.booking_code,
                facility_id=unit.id,
                facility_name=unit.name,
                slot_date=booked_slot.slot_date,
                start_time=booked_slot.start_time,
                end_time=booked_slot.end_time,
                amount_paise=booking.amount_paise,
            )
        )
    total_paise = sum(booking.amount_paise for booking in bookings)
    statuses = [_refund_status(b) for b in bookings]
    if "REFUND_DISPUTED" in statuses:
        refund_status = "REFUND_DISPUTED"
    elif "REFUND_DUE" in statuses or "PARTIAL_REFUND_DUE" in statuses:
        refund_status = "REFUND_DUE"
    elif "REFUNDED" in statuses:
        refund_status = "REFUNDED"
    else:
        refund_status = _refund_status(first)
    refund_amount_paise = (
        total_paise if refund_status in {*REFUND_CONTACT_VISIBLE_STATUSES, "REFUNDED"} else 0
    )
    data: dict[str, Any] = {
        "booking_code": group_code.strip().upper(),
        "status": first.status,
        "venue_name": venue.name,
        "venue_code": venue.venue_code,
        "pass_style": getattr(venue, "pass_style", "standard") or "standard",
        "venue_address": venue.address,
        "venue_city": venue.city,
        "is_verified": bool(getattr(venue, "is_verified", False)),
        "facility_name": facility.name,
        "slot_date": slot.slot_date,
        "start_time": slot.start_time,
        "end_time": slot.end_time,
        "amount_paise": total_paise,
        "payment_status": refund_status,
        "refund_status": refund_status,
        "payment_method": getattr(first, "payment_method", "ONLINE") or "ONLINE",
        "customer_refund_upi": getattr(first, "customer_refund_upi", None),
        "refund_reference": getattr(first, "refund_reference", None),
        "refunded_at": getattr(first, "refunded_at", None),
        "refund_escalated_at": max(
            (getattr(b, "refund_escalated_at", None) for b in bookings if getattr(b, "refund_escalated_at", None)),
            default=None,
        ),
        "refund_escalation_note": next(
            (getattr(b, "refund_escalation_note", None) for b in bookings if getattr(b, "refund_escalation_note", None)),
            None,
        ),
        "checked_in_at": first.checked_in_at,
        "venue_id": venue.id,
        "facility_id": facility.id,
        "slot_id": slot.id,
        "booking_id": first.id,
        "can_view_entry_pass": True,
        "allow_player_joins": _allow_player_joins(facility),
        "participants": [],
        "combined": True,
        "cart_group_code": group_code.strip().upper(),
        "items": items,
        "total_paise": total_paise,
        "refund_amount_paise": refund_amount_paise,
        "qr_payload": build_qr_payload(group_code.strip().upper()),
        "ticket_url": build_ticket_url(group_code.strip().upper()),
        "venue_latitude": getattr(venue, "latitude", None),
        "venue_longitude": getattr(venue, "longitude", None),
        "google_maps_url": getattr(venue, "google_maps_url", None),
        "primary_booker_phone": first.customer_phone,
        "host_name": first.customer_name or first.customer_phone,
    }
    return TicketOut(**data)


def finalize_paid_transaction(db: Session, gateway_order_id: str, gateway_payment_id: str) -> None:
    """Mark a payment as paid and confirm the slot booking linked to it, if any."""
    payment = db.execute(
        select(PaymentTransaction).where(PaymentTransaction.gateway_order_id == gateway_order_id)
    ).scalars().first()
    if payment is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Payment transaction not found",
        )
    if payment.status == "expired":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This slot reservation expired. Please book again.",
        )

    payment.status = "paid"
    payment.gateway_payment_id = gateway_payment_id
    db.add(payment)

    if payment.purpose != SLOT_BOOKING_PURPOSE:
        if payment.purpose == RESCHEDULE_TOPUP_PURPOSE:
            booking = db.execute(
                select(Booking).where(Booking.payment_transaction_id == payment.id)
            ).scalars().first()
            if booking is not None and booking.status == "pending_payment":
                slot = db.get(Slot, booking.slot_id)
                if slot is not None:
                    slot.status = "booked"
                    slot.reserved_until = None
                    db.add(slot)
                booking.status = "confirmed"
                booking.payment_status = "PAID"
                booking.confirmation_sent_via = booking.booking_source
                db.add(booking)
                _send_entry_pass(db, booking)
        return

    bookings = db.execute(
        select(Booking).where(Booking.payment_transaction_id == payment.id)
    ).scalars().all()
    for booking in bookings:
        if booking.status == "confirmed":
            continue
        slot = db.get(Slot, booking.slot_id)
        if slot is not None:
            slot.status = "booked"
            slot.reserved_until = None
            db.add(slot)
        booking.status = "confirmed"
        booking.payment_status = "PAID"
        booking.payment_method = getattr(booking, "payment_method", "ONLINE") or "ONLINE"
        booking.confirmation_sent_via = booking.booking_source
        db.add(booking)
        _send_entry_pass(db, booking)


def _get_booking_by_code(db: Session, booking_code: str) -> Booking:
    code = booking_code.strip().upper()
    booking = db.execute(select(Booking).where(Booking.booking_code == code)).scalars().first()
    if booking is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    return booking


def _viewer_is_host(db: Session, booking: Booking, viewer: User | None) -> bool:
    if viewer is None:
        return False
    if booking.user_id == viewer.id:
        return True
    host = db.get(User, booking.user_id)
    host_phone = host.phone if host is not None else None
    return _same_phone(booking.customer_phone or host_phone, viewer.phone)


def _viewer_is_joined(db: Session, booking: Booking, viewer: User | None) -> bool:
    if viewer is None:
        return False
    return any(
        participant.user_id == viewer.id or _same_phone(participant.player_phone, viewer.phone)
        for participant in _active_participants(db, booking.id)
    )


def _entry_pass_access(
    db: Session, booking: Booking, viewer: User | None
) -> tuple[bool, bool]:
    """Return (may see the ENTRY PASS, viewer already holds a joined seat)."""
    joined = _viewer_is_joined(db, booking, viewer)
    return (_viewer_is_host(db, booking, viewer) or joined, joined)


def get_booking_ticket(
    db: Session, booking_code: str, viewer: User | None = None, wa_token: str | None = None
) -> TicketOut:
    """Build the invite/pass view, omitting secret fields for unauthorized viewers.

    A signed read-only ``wa_token`` resolves to the WhatsApp customer without an
    OTP round-trip, so the ENTRY PASS opens instantly from a WhatsApp message.
    """
    try:
        booking = _get_booking_by_code(db, booking_code)
    except HTTPException as exc:
        if exc.status_code != status.HTTP_404_NOT_FOUND:
            raise
        return get_cart_ticket(db, booking_code)
    if viewer is None and wa_token:
        viewer = whatsapp_service.whatsapp_pass_viewer(
            db,
            wa_token,
            booking_code=booking.booking_code,
            cart_group_code=booking.cart_group_code,
        )
    venue = db.get(Venue, booking.venue_id)
    facility = db.get(Facility, booking.facility_id)
    slot = db.get(Slot, booking.slot_id)
    booker = db.get(User, booking.user_id)
    if venue is None or facility is None or slot is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Booking details are incomplete",
        )
    can_view_pass, viewer_is_joined = _entry_pass_access(db, booking, viewer)
    allow_player_joins = _allow_player_joins(facility)
    ticket_is_free = int(booking.amount_paise or 0) == 0
    can_manage = (
        can_view_pass
        and booking.status == "confirmed"
        and booking.checked_in_at is None
        and _customer_can_manage_slot(slot, venue, is_free=ticket_is_free)
    )
    cutoff_at = None
    if can_view_pass and slot.slot_date is not None and slot.start_time is not None:
        cutoff_at = _customer_action_cutoff(slot, venue, is_free=ticket_is_free)
    latest_refund = db.execute(
        select(RefundDispute)
        .where(RefundDispute.booking_id == booking.id)
        .order_by(RefundDispute.id.desc())
    ).scalars().first()
    refund_status = _refund_status(booking)
    refund_amount_paise = 0
    if can_view_pass:
        if refund_status in REFUND_CONTACT_VISIBLE_STATUSES or refund_status == "REFUNDED":
            refund_amount_paise = int(booking.amount_paise or 0)
        elif latest_refund is not None and latest_refund.status != "RESOLVED":
            refund_amount_paise = int(latest_refund.amount_paise or 0)
    host_name = (
        (booker.full_name or booker.phone or booking.customer_name)
        if booker is not None
        else (booking.customer_name or "EzziBook host")
    )
    data: dict[str, Any] = {
        "status": booking.status,
        "venue_name": venue.name,
        "venue_code": venue.venue_code,
        "pass_style": getattr(venue, "pass_style", "standard") or "standard",
        "venue_address": venue.address,
        "venue_city": venue.city,
        "is_verified": bool(getattr(venue, "is_verified", False)),
        "facility_name": facility.name,
        "slot_date": slot.slot_date,
        "start_time": slot.start_time,
        "end_time": slot.end_time,
        "amount_paise": booking.amount_paise,
        "payment_status": refund_status,
        "refund_status": refund_status,
        "payment_method": getattr(booking, "payment_method", "ONLINE") or "ONLINE",
        "customer_refund_upi": getattr(booking, "customer_refund_upi", None) if can_view_pass else None,
        "refund_reference": getattr(booking, "refund_reference", None) if can_view_pass else None,
        "refunded_at": getattr(booking, "refunded_at", None) if can_view_pass else None,
        "refund_escalated_at": getattr(booking, "refund_escalated_at", None) if can_view_pass else None,
        "refund_escalation_note": getattr(booking, "refund_escalation_note", None) if can_view_pass else None,
        "checked_in_at": booking.checked_in_at,
        "venue_id": venue.id,
        "facility_id": facility.id,
        "slot_id": slot.id,
        "booking_id": booking.id,
        "host_name": host_name,
        "can_view_entry_pass": can_view_pass,
        "viewer_is_joined": viewer_is_joined,
        "is_open_game": bool(getattr(booking, "is_open_game", False)) and allow_player_joins,
        "players_needed": int(getattr(booking, "players_needed", 0) or 0),
        "skill_level": getattr(booking, "skill_level", None),
        "players_joined": _joined_participant_count(db, booking.id) if allow_player_joins else 0,
        "spots_remaining": _spots_remaining(db, booking) if allow_player_joins else 0,
        "allow_player_joins": allow_player_joins,
        "participants": _ticket_roster(db, booking, allow_player_joins),
        "can_cancel": can_manage,
        "can_reschedule": can_manage,
        "reschedule_cutoff_at": cutoff_at,
        "refund_amount_paise": refund_amount_paise,
    }
    if can_view_pass:
        data.update(
            booking_code=booking.booking_code,
            qr_payload=build_qr_payload(booking.booking_code),
            ticket_url=build_ticket_url(booking.booking_code),
            venue_latitude=getattr(venue, "latitude", None),
            venue_longitude=getattr(venue, "longitude", None),
            google_maps_url=getattr(venue, "google_maps_url", None),
            primary_booker_phone=(
                (booking.customer_phone or booker.phone) if booker is not None else None
            ),
        )
    return TicketOut(**data)


def get_venue_contact(
    db: Session, booking_code: str, viewer: User | None = None, wa_token: str | None = None
) -> VenueContactOut:
    """Reveal the venue contact only when the viewer holds a valid booking pass."""
    try:
        booking = _get_booking_by_code(db, booking_code)
    except HTTPException as exc:
        if exc.status_code != status.HTTP_404_NOT_FOUND:
            raise
        booking = _cart_bookings(db, booking_code)[0]
    if viewer is None and wa_token:
        viewer = whatsapp_service.whatsapp_pass_viewer(
            db,
            wa_token,
            booking_code=booking.booking_code,
            cart_group_code=booking.cart_group_code,
        )
    can_view_pass, _ = _entry_pass_access(db, booking, viewer)
    if not can_view_pass:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="A valid booking pass is required",
        )
    venue = db.get(Venue, booking.venue_id)
    return VenueContactOut(venue_contact_phone=_venue_support_phone(db, venue))


def get_ticket_qr(
    db: Session, booking_code: str, viewer: User | None = None, wa_token: str | None = None
) -> TicketQrOut:
    """Return the gate QR only to the host or a JOINED participant."""
    try:
        booking = _get_booking_by_code(db, booking_code)
    except HTTPException as exc:
        if exc.status_code != status.HTTP_404_NOT_FOUND:
            raise
        cart_ticket = get_cart_ticket(db, booking_code)
        return TicketQrOut(
            booking_code=cart_ticket.booking_code,
            qr_payload=cart_ticket.qr_payload,
            ticket_url=cart_ticket.ticket_url,
            status=cart_ticket.status,
            checked_in_at=cart_ticket.checked_in_at,
            can_view_entry_pass=True,
        )
    if viewer is None and wa_token:
        viewer = whatsapp_service.whatsapp_pass_viewer(
            db,
            wa_token,
            booking_code=booking.booking_code,
            cart_group_code=booking.cart_group_code,
        )
    can_view_pass, _ = _entry_pass_access(db, booking, viewer)
    data: dict[str, Any] = {
        "status": booking.status,
        "checked_in_at": booking.checked_in_at,
        "can_view_entry_pass": can_view_pass,
    }
    if can_view_pass:
        data.update(
            booking_code=booking.booking_code,
            qr_payload=build_qr_payload(booking.booking_code),
            ticket_url=build_ticket_url(booking.booking_code),
        )
    return TicketQrOut(**data)


def _joined_participant_count(db: Session, booking_id: int) -> int:
    return int(
        db.scalar(
            select(func.count(BookingParticipant.id)).where(
                BookingParticipant.booking_id == booking_id,
                BookingParticipant.status == "JOINED",
            )
        )
        or 0
    )


def _spots_remaining(db: Session, booking: Booking) -> int:
    return max(int(getattr(booking, "players_needed", 0) or 0) - _joined_participant_count(db, booking.id), 0)


def _whatsapp_invite_url(booking: Booking, venue: Venue | None) -> str:
    place = venue.name if venue is not None else "EzziBook"
    # The join flag lets /ticket/{code} auto-join right after OTP login.
    invite_url = f"{build_ticket_url(booking.booking_code)}?join=1"
    text = "\n".join(
        [
            f"Looking for players at {place}!",
            f"Booking {booking.booking_code} · {booking.slot_date} {_short_time(booking.start_time)}",
            f"Skill: {getattr(booking, 'skill_level', None) or 'Any'} · spots needed: {getattr(booking, 'players_needed', 0)}",
            f"Join on EzziBook: {invite_url}",
        ]
    )
    return f"https://wa.me/?text={quote(text, safe='')}"


def _short_time(value: time | None) -> str:
    return value.strftime("%H:%M") if value is not None else ""


def _open_game_out(db: Session, booking: Booking) -> OpenGameOut:
    venue = db.get(Venue, booking.venue_id)
    facility = db.get(Facility, booking.facility_id)
    slot = db.get(Slot, booking.slot_id)
    user = db.get(User, booking.user_id)
    joined = _joined_participant_count(db, booking.id)
    return OpenGameOut(
        booking_id=booking.id,
        booking_code=booking.booking_code,
        venue_name=venue.name if venue is not None else None,
        city=venue.city if venue is not None else None,
        facility_name=facility.name if facility is not None else None,
        slot_date=booking.slot_date or (slot.slot_date if slot is not None else None),
        start_time=booking.start_time or (slot.start_time if slot is not None else None),
        end_time=slot.end_time if slot is not None else None,
        players_needed=int(getattr(booking, "players_needed", 0) or 0),
        players_joined=joined,
        spots_remaining=max(int(getattr(booking, "players_needed", 0) or 0) - joined, 0),
        skill_level=getattr(booking, "skill_level", None),
        amount_paise=booking.amount_paise,
        primary_booker_name=(user.full_name or user.phone) if user is not None else None,
        ticket_url=build_ticket_url(booking.booking_code),
        whatsapp_invite_url=_whatsapp_invite_url(booking, venue),
    )


def _get_open_game_booking(db: Session, booking_id: int) -> Booking:
    booking = db.execute(
        select(Booking).where(Booking.id == booking_id).with_for_update(of=Booking)
    ).scalars().first()
    if booking is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    if not bool(getattr(booking, "is_open_game", False)):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Booking is not an open game")
    if booking.status != "confirmed":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Only confirmed bookings are open games")
    if not _allow_player_joins(db.get(Facility, booking.facility_id)):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Player joins are disabled for this appointment category",
        )
    slot = db.get(Slot, booking.slot_id)
    if slot is None or not _slot_is_future(slot):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Open game slot has already passed")
    return booking


def set_open_game(
    db: Session, user: User, booking_id: int, payload: OpenGameUpdate
) -> OpenGameOut:
    """Let the primary booker publish or close an open game."""
    booking = db.execute(
        select(Booking).where(Booking.id == booking_id, Booking.user_id == user.id)
        .with_for_update(of=Booking)
    ).scalars().first()
    if booking is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    if booking.status != "confirmed":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Only confirmed bookings can be open games")
    if payload.is_open_game and not _allow_player_joins(db.get(Facility, booking.facility_id)):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Player joins are disabled for this appointment category",
        )

    booking.is_open_game = bool(payload.is_open_game)
    booking.players_needed = payload.players_needed if payload.is_open_game else 0
    booking.skill_level = payload.skill_level if payload.is_open_game else None
    if not payload.is_open_game:
        participants = db.execute(
            select(BookingParticipant).where(
                BookingParticipant.booking_id == booking.id,
                BookingParticipant.status == "JOINED",
            )
        ).scalars().all()
        for participant in participants:
            participant.status = "LEFT"
            db.add(participant)
    db.add(booking)
    db.commit()
    db.refresh(booking)
    return _open_game_out(db, booking)


def list_open_games(
    db: Session,
    city: str | None = None,
    slot_date: date | None = None,
) -> list[OpenGameOut]:
    """List upcoming games with open spots, optionally filtered by city and date."""
    today_ist = datetime.now(IST_TIMEZONE).date()
    stmt = (
        select(Booking)
        .join(Slot, Booking.slot_id == Slot.id)
        .join(Venue, Booking.venue_id == Venue.id)
        .where(
            Booking.is_open_game.is_(True),
            Booking.status == "confirmed",
            func.coalesce(Booking.slot_date, Slot.slot_date) >= today_ist,
        )
    )
    if city and city.strip():
        stmt = stmt.where(func.lower(Venue.city) == city.strip().lower())
    if slot_date is not None:
        stmt = stmt.where(func.coalesce(Booking.slot_date, Slot.slot_date) == slot_date)
    bookings = db.execute(
        stmt.order_by(
            func.coalesce(Booking.slot_date, Slot.slot_date).asc(),
            func.coalesce(Booking.start_time, Slot.start_time).asc(),
            Booking.id.asc(),
        ).limit(50)
    ).scalars().all()
    return [_open_game_out(db, booking) for booking in bookings]


def join_open_game(db: Session, user: User, booking_id: int) -> OpenGameActionOut:
    """Join an open game without changing the booker's court payment duty."""
    booking = _get_open_game_booking(db, booking_id)
    host = db.get(User, booking.user_id)
    host_phone = host.phone if host is not None else None
    if booking.user_id == user.id or _same_phone(host_phone, user.phone):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You cannot join your own Open Game",
        )
    existing = db.execute(
        select(BookingParticipant).where(
            BookingParticipant.booking_id == booking.id,
            BookingParticipant.user_id == user.id,
        )
    ).scalars().first()
    if existing is not None and existing.status == "JOINED":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Already joined this game")
    if _joined_participant_count(db, booking.id) >= int(booking.players_needed):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="All spots are taken")

    if existing is None:
        existing = BookingParticipant(
            booking_id=booking.id,
            user_id=user.id,
            player_name=user.full_name or user.phone,
            player_phone=user.phone,
            status="JOINED",
        )
        db.add(existing)
    else:
        existing.status = "JOINED"
        db.add(existing)
    db.commit()
    return OpenGameActionOut(
        message="Joined the open game. The primary booker still pays for the court.",
        booking_id=booking.id,
        players_joined=_joined_participant_count(db, booking.id),
        spots_remaining=_spots_remaining(db, booking),
        status="JOINED",
    )


def leave_open_game(db: Session, user: User, booking_id: int) -> OpenGameActionOut:
    """Leave an open game; the booking and its payment remain with the booker."""
    booking = db.get(Booking, booking_id)
    if booking is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    participant = db.execute(
        select(BookingParticipant).where(
            BookingParticipant.booking_id == booking_id,
            BookingParticipant.user_id == user.id,
            BookingParticipant.status == "JOINED",
        )
    ).scalars().first()
    if participant is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="You have not joined this game")
    participant.status = "LEFT"
    db.add(participant)
    db.commit()
    return OpenGameActionOut(
        message="You left the open game.",
        booking_id=booking.id,
        players_joined=_joined_participant_count(db, booking.id),
        spots_remaining=_spots_remaining(db, booking),
        status="LEFT",
    )


def _get_my_booking(db: Session, user: User, booking_code: str) -> Booking:
    code = booking_code.strip().upper()
    booking = db.execute(
        select(Booking)
        .where(Booking.booking_code == code, Booking.user_id == user.id)
        .with_for_update(of=Booking)
    ).scalars().first()
    if booking is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    return booking


def _create_refund(
    db: Session, booking: Booking, amount_paise: int, reason: str | None
) -> RefundDispute:
    dispute = RefundDispute(
        booking_id=booking.id,
        user_id=booking.user_id,
        venue_id=booking.venue_id,
        amount_paise=amount_paise,
        status="PENDING",
        reason=reason,
    )
    db.add(dispute)
    db.flush()
    return dispute


def _refund_out(db: Session, dispute: RefundDispute) -> RefundDisputeOut:
    booking = db.get(Booking, dispute.booking_id)
    return RefundDisputeOut(
        id=dispute.id,
        booking_id=dispute.booking_id,
        booking_code=booking.booking_code if booking is not None else "",
        venue_id=dispute.venue_id,
        amount_paise=dispute.amount_paise,
        status=dispute.status,
        reason=dispute.reason,
        resolution_note=dispute.resolution_note,
        created_at=dispute.created_at,
        resolved_at=dispute.resolved_at,
    )


def cancel_booking(
    db: Session, user: User, booking_code: str, payload: CustomerCancelRequest
) -> CancelBookingOut:
    """Cancel a customer's booking, creating a refund record when payment was made."""
    booking = _get_my_booking(db, user, booking_code)
    was_open_game = bool(getattr(booking, "is_open_game", False))
    joined_participants = _active_participants(db, booking.id) if was_open_game else []
    if booking.status in {"CANCELLED", "NO_SHOW"}:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Booking already closed")
    if booking.checked_in_at is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Booking is already checked in")
    slot = db.query(Slot).filter(Slot.id == booking.slot_id).with_for_update().first()
    if slot is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Slot not found")
    # Unpaid/pending holds must always be releasable, regardless of the paid-booking cutoff.
    payment_status = str(booking.payment_status or "").strip().upper()
    booking_status = str(booking.status or "").strip().lower()
    is_unpaid_pending = payment_status != "PAID" or booking_status == "pending"
    if not is_unpaid_pending:
        _require_customer_action(db, booking, slot, "Cancellation")

    reason = (payload.reason or "").strip() or "Cancelled by customer"
    refund_upi = _normalize_refund_upi(getattr(payload, "customer_refund_upi", None))
    refund_amount_paise = booking.amount_paise if booking.payment_status == "PAID" and booking.amount_paise > 0 else 0
    dispute = (
        _create_refund(db, booking, refund_amount_paise, reason)
        if refund_amount_paise
        else None
    )

    booking.status = "CANCELLED"
    booking.cancelled_by = "CUSTOMER"
    booking.cancellation_reason = reason
    if refund_upi:
        booking.customer_refund_upi = refund_upi
    if was_open_game:
        booking.is_open_game = False
        for participant in joined_participants:
            participant.status = "CANCELLED_BY_HOST"
            db.add(participant)
    if refund_amount_paise:
        booking.payment_status = "REFUND_DUE"
        booking.refund_escalated_at = None
        booking.refund_escalation_note = None
    elif booking.payment_status == "PENDING":
        booking.payment_status = "CANCELLED"
    slot.status = "available"
    slot.reserved_until = None
    db.add(booking)
    db.add(slot)
    db.commit()
    db.refresh(booking)

    if was_open_game and joined_participants:
        venue = db.get(Venue, booking.venue_id)
        place = venue.name if venue is not None else "your venue"
        text = "\n".join(
            [
                "EzziBook Open Game cancelled by the host",
                f"Booking {booking.booking_code} at {place} on {booking.slot_date} "
                f"{_short_time(booking.start_time)} was cancelled.",
                "You are no longer joined. Please contact the host for details.",
            ]
        )
        _notify_open_game_participants(joined_participants, text)

    payload_data = _to_out(db, booking).model_dump()
    payload_data.pop("refund_amount_paise", None)
    return CancelBookingOut(
        **payload_data,
        refund_amount_paise=refund_amount_paise,
        refund_dispute_id=dispute.id if dispute is not None else None,
    )


def reschedule_booking(
    db: Session, user: User, booking_code: str, payload: RescheduleRequest
) -> RescheduleOut:
    """Move a booking to another slot at the same venue with price-difference handling."""
    booking = _get_my_booking(db, user, booking_code)
    if booking.status != "confirmed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only confirmed bookings can be rescheduled",
        )
    if booking.checked_in_at is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Booking is already checked in")
    old_slot = db.query(Slot).filter(Slot.id == booking.slot_id).with_for_update().first()
    if old_slot is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Slot not found")
    _require_customer_action(db, booking, old_slot, "Rescheduling")

    target_slot = db.query(Slot).filter(Slot.id == payload.slot_id).with_for_update().first()
    if target_slot is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Target slot not found")
    if target_slot.id == old_slot.id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Choose a different slot")
    if target_slot.status != "available":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Target slot is not available")

    facility, venue, new_amount = _slot_amount(db, target_slot)
    _require_customer_action(
        db,
        booking,
        target_slot,
        "Rescheduling",
        venue=venue,
        is_free=new_amount == 0,
    )
    if venue.id != booking.venue_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Rescheduling is only allowed within the same venue",
        )
    if not venue.is_paid_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Venue registration payment is not active",
        )

    difference = new_amount - booking.amount_paise
    topup: PaymentTransaction | None = None
    dispute: RefundDispute | None = None
    gateway_order_id: str | None = None

    _cancel_unpaid_slot_holds(db, target_slot)
    old_slot.status = "available"
    old_slot.reserved_until = None
    target_slot.status = "booked"
    target_slot.reserved_until = None

    booking.slot_id = target_slot.id
    booking.facility_id = facility.id
    booking.slot_date = target_slot.slot_date
    booking.start_time = target_slot.start_time
    booking.amount_paise = new_amount

    if difference > 0:
        if booking.payment_method in {"ONLINE", "FREE"}:
            booking.payment_method = "ONLINE"
            topup = PaymentTransaction(
                user_id=user.id,
                venue_id=venue.id,
                purpose=RESCHEDULE_TOPUP_PURPOSE,
                gateway_order_id=_generate_gateway_order_id(db),
                gateway_linked_account_id=(
                    venue.gateway_linked_account_id
                    if venue.payout_mode == PAYOUT_MODE_GATEWAY_DIRECT
                    else None
                ),
                amount_paise=difference,
                status="created",
            )
            db.add(topup)
            db.flush()
            booking.payment_transaction_id = topup.id
            booking.status = "pending_payment"
            booking.payment_status = "PENDING"
            target_slot.reserved_until = utc_now() + timedelta(minutes=RESERVATION_HOLD_MINUTES)
            gateway_order_id = topup.gateway_order_id
        else:
            booking.payment_status = "PENDING"
    elif difference < 0:
        refund_amount = -difference
        if booking.payment_status == "PAID" and refund_amount > 0:
            dispute = _create_refund(db, booking, refund_amount, "Rescheduled to a lower-priced slot")
            booking.payment_status = "REFUND_DUE"

    db.add(old_slot)
    db.add(target_slot)
    db.add(booking)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        label = _cart_slot_label(
            facility, target_slot.slot_date, target_slot.start_time, target_slot.end_time
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_integrity_conflict_detail(exc, [label]),
        ) from exc
    db.refresh(booking)

    if bool(getattr(booking, "is_open_game", False)):
        joined_participants = _active_participants(db, booking.id)
        if joined_participants:
            venue = db.get(Venue, booking.venue_id)
            place = venue.name if venue is not None else "your venue"
            text = "\n".join(
                [
                    "EzziBook Open Game rescheduled by the host",
                    f"Booking {booking.booking_code} at {place}",
                    f"New date/time: {booking.slot_date} "
                    f"{_short_time(booking.start_time)} - {_short_time(target_slot.end_time)}",
                    f"Stay or leave here: {build_ticket_url(booking.booking_code)}?join=1",
                ]
            )
            _notify_open_game_participants(joined_participants, text)

    payload_data = _to_out(db, booking).model_dump()
    payload_data.pop("refund_amount_paise", None)
    return RescheduleOut(
        **payload_data,
        refund_amount_paise=-difference if difference < 0 else 0,
        topup_amount_paise=difference if difference > 0 else 0,
        topup_gateway_order_id=gateway_order_id,
        refund_dispute_id=dispute.id if dispute is not None else None,
    )


def raise_refund_dispute(
    db: Session, user: User, booking_code: str, payload: RefundDisputeCreateRequest | RaiseRefundDisputeRequest
) -> RefundDisputeOut:
    """Let a customer formally dispute a pending or already-marked refund."""
    booking = _get_my_booking(db, user, booking_code)
    refund_status = _refund_status(booking)
    if refund_status not in {"REFUND_DUE", "PARTIAL_REFUND_DUE", "REFUNDED", "REFUND_DISPUTED"}:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="No refund can be disputed for this booking")

    note = (getattr(payload, "note", None) or getattr(payload, "reason", None) or "").strip() or None
    dispute = db.execute(
        select(RefundDispute)
        .where(RefundDispute.booking_id == booking.id)
        .order_by(RefundDispute.id.desc())
    ).scalars().first()
    if dispute is None:
        if int(booking.amount_paise or 0) <= 0:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="No refund amount available to dispute")
        dispute = _create_refund(db, booking, int(booking.amount_paise or 0), note)
    if dispute.status == "RESOLVED" and refund_status == "REFUNDED":
        # Customer can dispute an unreceived refund even after owner marked it refunded.
        dispute = _create_refund(db, booking, int(booking.amount_paise or 0), note)

    dispute.status = "DISPUTED"
    if note:
        dispute.reason = note
    dispute.resolved_at = None
    dispute.resolution_note = None
    db.add(dispute)

    booking.payment_status = "REFUND_DISPUTED"
    booking.refund_escalated_at = utc_now()
    booking.refund_escalation_note = note
    db.add(booking)
    db.commit()
    db.refresh(dispute)
    return _refund_out(db, dispute)


def list_my_refund_disputes(db: Session, user: User) -> list[RefundDisputeOut]:
    disputes = db.execute(
        select(RefundDispute)
        .where(RefundDispute.user_id == user.id)
        .order_by(RefundDispute.id.desc())
    ).scalars().all()
    return [_refund_out(db, dispute) for dispute in disputes]


def list_owner_refund_disputes(db: Session, owner: User) -> list[RefundDisputeOut]:
    staff_service.require_counter_access(db, owner)
    rows = db.execute(
        select(RefundDispute)
        .join(Venue, RefundDispute.venue_id == Venue.id)
        .where(staff_service.venue_access_clause(db, owner))
        .order_by(RefundDispute.id.desc())
    ).scalars().all()
    return [_refund_out(db, dispute) for dispute in rows]


def resolve_refund_dispute(
    db: Session, owner: User, dispute_id: int, payload: RefundDisputeResolveRequest
) -> RefundDisputeOut:
    staff_service.require_counter_access(db, owner)
    dispute = db.execute(
        select(RefundDispute)
        .join(Venue, RefundDispute.venue_id == Venue.id)
        .where(
            RefundDispute.id == dispute_id,
            staff_service.venue_access_clause(db, owner),
        )
        .with_for_update(of=RefundDispute)
    ).scalars().first()
    if dispute is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Refund dispute not found")
    if dispute.status == "RESOLVED":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Refund already resolved")
    dispute.status = "RESOLVED"
    dispute.resolution_note = payload.resolution_note
    dispute.resolved_at = utc_now()
    db.add(dispute)
    booking = db.get(Booking, dispute.booking_id)
    if booking is not None and _refund_status(booking) == "REFUND_DISPUTED":
        booking.refund_escalation_note = payload.resolution_note or booking.refund_escalation_note
        booking.refund_escalated_at = booking.refund_escalated_at or utc_now()
        db.add(booking)
    db.commit()
    db.refresh(dispute)
    return _refund_out(db, dispute)


def _admin_refund_dispute_out(db: Session, booking: Booking) -> AdminRefundDisputeOut:
    venue = db.get(Venue, booking.venue_id)
    user = db.get(User, booking.user_id)
    latest = db.execute(
        select(RefundDispute)
        .where(RefundDispute.booking_id == booking.id)
        .order_by(RefundDispute.id.desc())
    ).scalars().first()
    return AdminRefundDisputeOut(
        booking_id=booking.id,
        booking_code=booking.booking_code,
        venue_id=booking.venue_id,
        venue_name=venue.name if venue is not None else None,
        customer_name=getattr(booking, "customer_name", None) or (user.full_name if user else None) or (user.phone if user else None),
        customer_phone=getattr(booking, "customer_phone", None) or (user.phone if user else None),
        amount_paise=int(booking.amount_paise or 0),
        payment_status=(getattr(booking, "payment_status", "PAID") or "PAID").upper(),
        refund_status=_refund_status(booking),
        upi_utr=getattr(booking, "upi_utr", None),
        customer_refund_upi=getattr(booking, "customer_refund_upi", None),
        refund_reference=getattr(booking, "refund_reference", None),
        refunded_at=getattr(booking, "refunded_at", None),
        refund_escalated_at=getattr(booking, "refund_escalated_at", None),
        refund_escalation_note=getattr(booking, "refund_escalation_note", None),
        resolution_note=latest.resolution_note if latest is not None else None,
        created_at=latest.created_at if latest is not None else booking.created_at,
        resolved_at=latest.resolved_at if latest is not None else None,
    )


def list_admin_refund_disputes(db: Session, admin: User) -> list[AdminRefundDisputeOut]:
    if admin.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only admins can view refund disputes")
    bookings = db.execute(
        select(Booking)
        .where(Booking.payment_status.in_(("REFUND_DUE", "PARTIAL_REFUND_DUE", "REFUND_DISPUTED")))
        .order_by(Booking.created_at.desc(), Booking.id.desc())
    ).scalars().all()
    return [_admin_refund_dispute_out(db, booking) for booking in bookings]


def admin_resolve_refund_dispute(
    db: Session, admin: User, booking_code: str, payload: AdminRefundDisputeResolveRequest
) -> AdminRefundDisputeOut:
    if admin.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only admins can resolve refund disputes")
    booking = db.execute(
        select(Booking).where(Booking.booking_code == booking_code.strip().upper()).with_for_update(of=Booking)
    ).scalars().first()
    if booking is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")

    note = (payload.resolution_note or "").strip() or None
    if payload.mark_refunded:
        ref = _validate_refund_reference(payload.refund_reference or "")
        booking.payment_status = "REFUNDED"
        booking.refund_reference = ref
        booking.refunded_at = utc_now()
        booking.refund_escalated_at = None
        booking.refund_escalation_note = note
    else:
        if _refund_status(booking) not in {"REFUND_DUE", "PARTIAL_REFUND_DUE", "REFUND_DISPUTED"}:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Booking has no open refund dispute")
        booking.refund_escalation_note = note or booking.refund_escalation_note
        booking.refund_escalated_at = booking.refund_escalated_at or utc_now()

    disputes = db.execute(
        select(RefundDispute)
        .where(RefundDispute.booking_id == booking.id)
        .order_by(RefundDispute.id.desc())
    ).scalars().all()
    latest = disputes[0] if disputes else None
    if latest is None and int(booking.amount_paise or 0) > 0:
        latest = _create_refund(db, booking, int(booking.amount_paise or 0), note)
    if latest is not None:
        if payload.mark_refunded:
            latest.status = "RESOLVED"
            latest.resolved_at = utc_now()
        else:
            latest.status = "DISPUTED"
            latest.resolved_at = None
        if note:
            latest.reason = note
            latest.resolution_note = note
        db.add(latest)
    db.add(booking)
    db.commit()
    db.refresh(booking)
    return _admin_refund_dispute_out(db, booking)


def check_in_booking(db: Session, owner: User, booking_code: str) -> CheckInResponse:
    """Gate check-in: validate an owner/staff booking code exactly once."""
    code = booking_code.strip().upper()
    booking = db.execute(
        select(Booking)
        .join(Venue, Booking.venue_id == Venue.id)
        .where(Booking.booking_code == code, staff_service.venue_access_clause(db, owner))
        .with_for_update(of=Booking)
    ).scalars().first()
    if booking is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    unpaid_at_venue = (
        getattr(booking, "payment_method", None) == "PAY_AT_VENUE"
        and getattr(booking, "payment_status", None) == "PENDING"
    )
    if booking.status != "confirmed" and not (unpaid_at_venue and booking.status == "pending_payment"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Booking is not confirmed",
        )
    if booking.checked_in_at is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Already Checked In",
        )

    if booking.status == "pending_payment":
        booking.status = "confirmed"
    booking.checked_in_at = utc_now()
    if unpaid_at_venue:
        booking.payment_status = "PAID"
    db.add(booking)
    db.commit()
    db.refresh(booking)
    return CheckInResponse(
        message="Valid Entry Pass \u2713",
        booking_code=booking.booking_code,
        status=booking.status,
        checked_in_at=booking.checked_in_at,
        payment_status=getattr(booking, "payment_status", "PAID") or "PAID",
    )


def set_booking_followup(
    db: Session, user: User, booking_id: int, payload: BookingFollowUpUpdate
) -> BookingFollowUpOut:
    """Set or clear a per-booking scheduled follow-up date (owner or assigned staff)."""
    staff_service.require_counter_access(db, user)
    booking = db.execute(
        select(Booking)
        .join(Venue, Booking.venue_id == Venue.id)
        .where(Booking.id == booking_id, staff_service.venue_access_clause(db, user))
        .with_for_update(of=Booking)
    ).scalars().first()
    if booking is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    if payload.followup_days is None:
        booking.followup_date = None
    else:
        today_ist = datetime.now(IST_TIMEZONE).date()
        booking.followup_date = (today_ist + timedelta(days=payload.followup_days)).isoformat()
    db.add(booking)
    db.commit()
    db.refresh(booking)
    return BookingFollowUpOut(booking_id=booking.id, followup_date=booking.followup_date)


def list_my_bookings(
    db: Session, user: User, limit: int = 10, offset: int = 0
) -> list[BookingOut]:
    """Return one page of a customer's bookings, upcoming slots first."""
    now = datetime.now()
    is_upcoming = or_(
        Slot.slot_date > now.date(),
        and_(Slot.slot_date == now.date(), Slot.start_time >= now.time()),
    )
    bookings = db.execute(
        select(Booking)
        .join(Slot, Booking.slot_id == Slot.id)
        .where(
            Booking.user_id == user.id,
            func.upper(Booking.status) != CART_HOLD_STATUS,
        )
        .order_by(
            case((is_upcoming, 0), else_=1).asc(),
            Slot.slot_date.asc(),
            Slot.start_time.asc(),
            Booking.id.asc(),
        )
        .limit(limit)
        .offset(offset)
    ).scalars().all()
    results = [_to_out(db, booking) for booking in bookings]
    for item in results:
        if item.slot_date is not None and item.start_time is not None:
            item.is_upcoming = datetime.combine(item.slot_date, item.start_time) >= now
    return results


def list_whatsapp_passes(
    db: Session, wa_token: str, limit: int = 50
) -> list[BookingOut]:
    """List every pass owned by the phone inside a read-only WhatsApp token.

    Used by the public ``/my-bookings`` page so a WhatsApp arrival can see all
    upcoming and past ENTRY PASSES without an OTP login.
    """
    claims = whatsapp_service.decode_whatsapp_pass_token(wa_token)
    phone = normalize_phone(str(claims["sub"]))
    user = db.execute(select(User).where(User.phone == phone)).scalars().first()
    if user is None:
        return []
    rows = whatsapp_service.customer_bookings(db, phone)[:limit]
    now = datetime.now(IST_TIMEZONE)

    def sort_key(booking: Booking) -> tuple[int, float]:
        if booking.slot_date is None or booking.start_time is None:
            return 1, 0.0
        slot_at = datetime.combine(
            booking.slot_date, booking.start_time, tzinfo=IST_TIMEZONE
        )
        upcoming = slot_at >= now
        return (0 if upcoming else 1), (slot_at.timestamp() * (-1 if upcoming else 1))

    rows.sort(key=sort_key)
    results = [_to_out(db, booking) for booking in rows]
    for item in results:
        if item.slot_date is not None and item.start_time is not None:
            item.is_upcoming = datetime.combine(
                item.slot_date, item.start_time, tzinfo=IST_TIMEZONE
            ) >= now
    return results


def _validate_ledger_range(start_date: date | None, end_date: date | None) -> None:
    if (start_date is None) != (end_date is None):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="start_date and end_date must be provided together",
        )
    if start_date is not None and end_date is not None and end_date < start_date:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="end_date must be on or after start_date",
        )


def _apply_ledger_date_filter(
    stmt: Select[Any],
    date_filter: str,
    today_ist: date,
    start_date: date | None,
    end_date: date | None,
) -> Select[Any]:
    booking_date = func.coalesce(Booking.slot_date, Slot.slot_date)
    if start_date is not None and end_date is not None:
        return stmt.where(booking_date >= start_date, booking_date <= end_date)
    if date_filter == "today":
        return stmt.where(booking_date == today_ist)
    if date_filter == "this_week":
        week_start = today_ist - timedelta(days=today_ist.weekday())
        return stmt.where(booking_date >= week_start, booking_date <= week_start + timedelta(days=6))
    if date_filter == "this_month":
        month_start = today_ist.replace(day=1)
        month_end = (month_start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        return stmt.where(booking_date >= month_start, booking_date <= month_end)
    if date_filter == "upcoming":
        return stmt.where(booking_date >= today_ist)
    if date_filter == "past":
        return stmt.where(booking_date < today_ist)
    return stmt


def _owner_booking_query(db: Session, owner: User):
    return (
        select(Booking, Slot, Facility, Venue, User)
        .join(Slot, Booking.slot_id == Slot.id)
        .join(Facility, Booking.facility_id == Facility.id)
        .join(Venue, Booking.venue_id == Venue.id)
        .join(User, Booking.user_id == User.id)
        .where(
            staff_service.venue_access_clause(db, owner),
            func.upper(Booking.status) != CART_HOLD_STATUS,
        )
    )


def _owner_booking_out(row: tuple[Booking, Slot, Facility, Venue, User]) -> OwnerBookingOut:
    booking, slot, facility, venue, user = row
    return OwnerBookingOut(
        id=booking.id,
        booking_code=booking.booking_code,
        cart_group_code=getattr(booking, "cart_group_code", None),
        slot_id=booking.slot_id,
        facility_id=booking.facility_id,
        facility_name=facility.name,
        facility_category=getattr(facility, "category", None) or facility.sport_or_category,
        venue_id=booking.venue_id,
        venue_name=venue.name,
        customer_name=getattr(booking, "customer_name", None) or user.full_name or user.phone,
        customer_phone=getattr(booking, "customer_phone", None) or user.phone,
        slot_date=getattr(booking, "slot_date", None) or slot.slot_date,
        start_time=getattr(booking, "start_time", None) or slot.start_time,
        end_time=slot.end_time,
        booking_source=booking.booking_source,
        amount_paise=booking.amount_paise,
        status=booking.status,
        payment_method=getattr(booking, "payment_method", "ONLINE") or "ONLINE",
        payment_status=getattr(booking, "payment_status", "PAID") or "PAID",
        upi_utr=getattr(booking, "upi_utr", None),
        payment_claimed_at=getattr(booking, "payment_claimed_at", None),
        customer_refund_upi=getattr(booking, "customer_refund_upi", None),
        refund_reference=getattr(booking, "refund_reference", None),
        refunded_at=getattr(booking, "refunded_at", None),
        refund_escalated_at=getattr(booking, "refund_escalated_at", None),
        refund_escalation_note=getattr(booking, "refund_escalation_note", None),
        checked_in_at=booking.checked_in_at,
        followup_date=getattr(booking, "followup_date", None),
        cancellation_reason=getattr(booking, "cancellation_reason", None),
        cancelled_by=getattr(booking, "cancelled_by", None),
    )


def list_owner_bookings(
    db: Session,
    owner: User,
    date_filter: str = "today",
    search: str | None = None,
    facility_id: int | None = None,
    status_filter: str = "all",
    sort: str = "newest",
    start_date: date | None = None,
    end_date: date | None = None,
    limit: int = 15,
    offset: int = 0,
) -> OwnerBookingsResponse:
    """List the owner's bookings; confirmed and pending-payment rows are both active.

    Deliberately no status filter is applied here: PAY_AT_VENUE bookings are
    ``confirmed`` with ``payment_status='PENDING'``, while online bookings stay
    ``pending_payment`` until payment succeeds. Only abandoned online holds whose
    10-minute reservation has already elapsed are hidden. The ledger summary uses
    the same date window as the list, so the cards always match the selected range.
    """
    staff_service.require_counter_access(db, owner)
    _validate_ledger_range(start_date, end_date)
    release_expired_reservations(db)
    today_ist = datetime.now(IST_TIMEZONE).date()
    booking_date = func.coalesce(Booking.slot_date, Slot.slot_date)

    base = _owner_booking_query(db, owner).where(
        func.upper(func.coalesce(Booking.payment_method, "")) != "HOLD",
        or_(
            Booking.status != "pending_payment",
            Slot.reserved_until.is_(None),
            Slot.reserved_until >= utc_now(),
        )
    )
    base = _apply_ledger_date_filter(base, date_filter, today_ist, start_date, end_date)
    if date_filter == "today":
        # A cart HOLD is not a booking yet; closed rows are not desk work either.
        base = base.where(
            func.upper(func.coalesce(Booking.status, "")).notin_(
                ("HOLD", "CANCELLED", "EXPIRED")
            )
        )

    if date_filter == "refunds":
        base = base.where(Booking.payment_status.in_(REFUND_DUE_STATUSES))
    if facility_id is not None:
        base = base.where(Booking.facility_id == facility_id)
    if status_filter == "pending_checkin":
        base = base.where(Booking.status == "confirmed", Booking.checked_in_at.is_(None))
    elif status_filter == "checked_in":
        base = base.where(Booking.checked_in_at.is_not(None))
    elif status_filter == "pay_at_venue_due":
        base = base.where(
            func.upper(func.coalesce(Booking.status, "")).notin_(
                ("HOLD", "CANCELLED", "EXPIRED")
            ),
            Booking.payment_method == "PAY_AT_VENUE",
            Booking.payment_status == "PENDING",
        )
    elif status_filter == "payment_claimed":
        base = base.where(Booking.status == PAYMENT_CLAIMED_STATUS)
    elif status_filter == "needs_action":
        # Keep refund work on cancelled rows, but never a cart hold or a dead pass.
        base = base.where(
            or_(
                Booking.payment_status.in_(REFUND_DUE_STATUSES),
                func.upper(func.coalesce(Booking.status, "")).notin_(
                    ("HOLD", "CANCELLED", "EXPIRED", "NO_SHOW", "COMPLETED")
                ),
            )
        )
    if search:
        q = f"%{search.strip().lower()}%"
        base = base.where(
            or_(
                Booking.booking_code.ilike(q),
                User.phone.ilike(q),
                Booking.customer_phone.ilike(q),
            )
        )

    total = db.execute(select(func.count()).select_from(base.subquery())).scalar() or 0

    time_column = func.coalesce(Booking.start_time, Slot.start_time)
    if sort == "oldest":
        ordering = (booking_date.asc(), time_column.asc(), Booking.id.asc())
    elif sort == "slot_time":
        ordering = (time_column.asc(), booking_date.asc(), Booking.id.asc())
    elif date_filter in {"today", "upcoming"}:
        # The live desk reads chronologically; other tabs default to newest first.
        ordering = (booking_date.asc(), time_column.asc(), Booking.id.asc())
    else:
        ordering = (booking_date.desc(), time_column.desc(), Booking.id.desc())
    rows = db.execute(base.order_by(*ordering).limit(limit).offset(offset)).all()

    open_refund_sum = (
        select(func.coalesce(func.sum(RefundDispute.amount_paise), 0))
        .where(
            RefundDispute.booking_id == Booking.id,
            RefundDispute.status.in_(OPEN_DISPUTE_STATUSES),
        )
        .scalar_subquery()
    )
    open_dispute_count = (
        select(func.count())
        .select_from(RefundDispute)
        .where(
            RefundDispute.booking_id == Booking.id,
            RefundDispute.status.in_(OPEN_DISPUTE_STATUSES),
        )
        .scalar_subquery()
    )
    summary_base = (
        select(
            Booking.payment_method,
            Booking.payment_status,
            Booking.amount_paise,
            Booking.status,
            open_refund_sum,
            open_dispute_count,
        )
        .join(Slot, Booking.slot_id == Slot.id)
        .join(Venue, Booking.venue_id == Venue.id)
        .where(
            staff_service.venue_access_clause(db, owner),
            func.upper(func.coalesce(Booking.payment_method, "")) != "HOLD",
        )
    )
    # The compact cockpit headline always describes today, independent of the
    # active ledger filter, so it is computed before that filter is applied.
    today_rows = db.execute(
        _apply_ledger_date_filter(summary_base, "today", today_ist, None, None)
    ).all()
    active_today_rows = [
        row
        for row in today_rows
        if str(row[3] or "").upper() not in {"HOLD", "CANCELLED", "NO_SHOW", "EXPIRED"}
        and str(row[1] or "").upper() != "UNPAID_NO_SHOW"
    ]
    summary_base = _apply_ledger_date_filter(
        summary_base, date_filter, today_ist, start_date, end_date
    )
    summary = OwnerBookingsSummary()
    for pm, ps, amt, status, refund_sum, dispute_count in db.execute(summary_base).all():
        pm = (pm or "ONLINE").upper()
        ps = (ps or "PAID").upper()
        amt = int(amt or 0)
        status = (status or "").upper()
        if status == "CANCELLED":
            summary.cancelled_count += 1
        if status == "NO_SHOW" or ps == "UNPAID_NO_SHOW":
            summary.no_show_count += 1
        summary.open_disputes_count += int(dispute_count or 0)
        if ps == "REFUND_DISPUTED" and int(dispute_count or 0) == 0:
            summary.open_disputes_count += 1
        if ps in {"REFUND_DUE", "PARTIAL_REFUND_DUE", "REFUND_DISPUTED"}:
            summary.refunds_due_total += int(refund_sum or 0) or amt
        if status in {"HOLD", "CANCELLED", "NO_SHOW", "EXPIRED"}:
            continue
        if pm in {"ONLINE", "RAZORPAY", "UPI"} and ps == "PAID":
            summary.online_paid_total += amt
        elif pm == "PAY_AT_VENUE" and ps == "PAID":
            summary.venue_paid_total += amt
        elif pm == "PAY_AT_VENUE" and ps == "PENDING":
            summary.venue_pending_total += amt

    # (today headline rows are computed before the ledger date filter above.)

    return OwnerBookingsResponse(
        items=[_owner_booking_out(r) for r in rows],
        total=int(total),
        limit=limit,
        offset=offset,
        summary=summary,
        today_total_paise=sum(int(row[2] or 0) for row in active_today_rows),
        today_count=len(active_today_rows),
    )


def _get_owner_booking(db: Session, owner: User, booking_id: int) -> tuple[Booking, Slot, User, Venue]:
    row = db.execute(
        select(Booking, Slot, User, Venue)
        .join(Slot, Booking.slot_id == Slot.id)
        .join(User, Booking.user_id == User.id)
        .join(Venue, Booking.venue_id == Venue.id)
        .where(Booking.id == booking_id, staff_service.venue_access_clause(db, owner))
        .with_for_update(of=Booking)
    ).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    return row[0], row[1], row[2], row[3]


def owner_adjust_booking_time(
    db: Session, owner: User, booking_id: int, payload: RescheduleRequest
) -> OwnerBookingOut:
    """Counter-side slot shift for late arrivals: same venue, same day, same price."""
    staff_service.require_counter_access(db, owner)
    staff_service.require_manage_access(db, owner)
    booking, old_slot, customer, venue = _get_owner_booking(db, owner, booking_id)
    if booking.status != "confirmed":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Only confirmed bookings can be adjusted")
    if booking.checked_in_at is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Booking is already checked in")

    target_slot = db.query(Slot).filter(Slot.id == payload.slot_id).with_for_update().first()
    if target_slot is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Target slot not found")
    if target_slot.id == old_slot.id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Choose a different slot")
    if target_slot.status != "available":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Target slot is not available")

    facility, target_venue, new_amount = _slot_amount(db, target_slot)
    if target_venue.id != venue.id or target_slot.slot_date != booking.slot_date:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Adjust Time stays within the same venue and day",
        )
    if new_amount != int(booking.amount_paise or 0):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Adjust Time needs a slot at the same price; use Reschedule for price changes",
        )

    _cancel_unpaid_slot_holds(db, target_slot)
    old_slot.status = "available"
    old_slot.reserved_until = None
    target_slot.status = "booked"
    target_slot.reserved_until = None
    booking.slot_id = target_slot.id
    booking.facility_id = facility.id
    booking.start_time = target_slot.start_time
    db.add(old_slot)
    db.add(target_slot)
    db.add(booking)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        label = _cart_slot_label(
            facility, target_slot.slot_date, target_slot.start_time, target_slot.end_time
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_integrity_conflict_detail(exc, [label]),
        ) from exc
    db.refresh(booking)
    return _owner_booking_out((booking, target_slot, facility, venue, customer))


def _validate_refund_reference(reference: str) -> str:
    cleaned = (reference or "").strip()
    if not cleaned:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Refund reference is required",
        )
    if UTR_REFERENCE_RE.fullmatch(cleaned) or RAZORPAY_REFUND_REFERENCE_RE.fullmatch(cleaned):
        return cleaned
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Refund reference must be a 12-character UTR or a Razorpay rfnd_... ID",
    )


def _issue_razorpay_refund(db: Session, booking: Booking, venue: Venue) -> str:
    payment = db.get(PaymentTransaction, booking.payment_transaction_id) if booking.payment_transaction_id else None
    if payment is None or not (payment.gateway_payment_id or "").strip():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Razorpay payment reference not found for this booking",
        )
    key_id = (getattr(venue, "razorpay_key_id", None) or "").strip()
    key_secret = (getattr(venue, "razorpay_key_secret", None) or "").strip()
    if not key_id or not key_secret:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Venue Razorpay credentials are required for automatic refunds",
        )
    try:
        response = httpx.post(
            f"{settings.RAZORPAY_API_URL.rstrip('/')}/payments/{payment.gateway_payment_id}/refund",
            auth=(key_id, key_secret),
            json={"amount": int(booking.amount_paise or 0)},
            timeout=20.0,
        )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not reach Razorpay to create the refund",
        ) from exc
    if response.status_code >= 400:
        detail = "Razorpay refund failed"
        try:
            body = response.json()
            err = body.get("error") if isinstance(body, dict) else None
            if isinstance(err, dict) and err.get("description"):
                detail = str(err["description"])
        except Exception:
            pass
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=detail)
    body = response.json() if response.content else {}
    refund_id = str(body.get("id") or "").strip() if isinstance(body, dict) else ""
    if not RAZORPAY_REFUND_REFERENCE_RE.fullmatch(refund_id):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Razorpay refund did not return a valid refund reference",
        )
    return refund_id


def owner_mark_refunded(
    db: Session,
    owner: User,
    booking_id: int,
    payload: MarkRefundedRequest | None = None,
) -> OwnerBookingOut:
    """Mark a refund as paid and close every open dispute on the booking."""
    staff_service.require_manage_access(db, owner)
    booking, slot, user, venue = _get_owner_booking(db, owner, booking_id)
    current_status = _refund_status(booking)
    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Refund reference is required",
        )

    reference = _validate_refund_reference(payload.refund_reference or payload.utr or "")
    auto_razorpay_refund = bool(getattr(payload, "auto_razorpay_refund", False))
    is_razorpay_paid = (booking.payment_method or "").upper() in {"ONLINE", "RAZORPAY"} and bool(
        booking.payment_transaction_id
    )
    if auto_razorpay_refund and is_razorpay_paid:
        reference = _issue_razorpay_refund(db, booking, venue)
    reference = _validate_refund_reference(reference)

    if current_status == "REFUNDED" and (booking.refund_reference or "").strip() == reference:
        facility = db.get(Facility, booking.facility_id)
        return _owner_booking_out((booking, slot, facility, venue, user))
    if current_status not in {*REFUND_DUE_STATUSES, "REFUNDED"}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only refund-due or disputed bookings can be marked refunded",
        )

    resolution_note = f"Refund paid (UTR: {reference})"
    disputes = db.execute(
        select(RefundDispute)
        .where(
            RefundDispute.booking_id == booking.id,
            RefundDispute.status.in_(OPEN_DISPUTE_STATUSES),
        )
        .with_for_update()
    ).scalars().all()
    for dispute in disputes:
        dispute.status = "RESOLVED"
        dispute.resolution_note = resolution_note
        dispute.resolved_at = utc_now()
        db.add(dispute)

    booking.payment_status = "REFUNDED"
    booking.refund_reference = reference
    booking.refunded_at = utc_now()
    booking.refund_escalated_at = None
    booking.refund_escalation_note = None
    db.add(booking)
    db.commit()
    db.refresh(booking)
    facility = db.get(Facility, booking.facility_id)
    return _owner_booking_out((booking, slot, facility, venue, user))


def owner_check_in_booking(db: Session, owner: User, booking_id: int) -> OwnerBookingOut:
    booking, slot, user, venue = _get_owner_booking(db, owner, booking_id)
    unpaid_at_venue = (
        booking.payment_method == "PAY_AT_VENUE" and booking.payment_status == "PENDING"
    )
    if booking.status != "confirmed" and not (unpaid_at_venue and booking.status == "pending_payment"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Booking is not confirmed")
    if booking.checked_in_at is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Already Checked In")
    if booking.status == "pending_payment":
        booking.status = "confirmed"
    booking.checked_in_at = utc_now()
    if unpaid_at_venue:
        booking.payment_status = "PAID"
    db.add(booking)
    db.commit()
    db.refresh(booking)
    facility = db.get(Facility, booking.facility_id)
    return _owner_booking_out((booking, slot, facility, venue, user))


def owner_undo_check_in(db: Session, owner: User, booking_id: int) -> OwnerBookingOut:
    """Revert an accidental check-in so the booking returns to Pending Check-In."""
    booking, slot, user, venue = _get_owner_booking(db, owner, booking_id)
    if booking.status in {"CANCELLED", "NO_SHOW"}:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Booking is closed")
    if booking.checked_in_at is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Booking is not checked in")
    booking.checked_in_at = None
    if booking.status == "checked_in":
        booking.status = "confirmed"
    db.add(booking)
    db.commit()
    db.refresh(booking)
    facility = db.get(Facility, booking.facility_id)
    return _owner_booking_out((booking, slot, facility, venue, user))


def owner_mark_paid(db: Session, owner: User, booking_id: int) -> OwnerBookingOut:
    booking, slot, user, venue = _get_owner_booking(db, owner, booking_id)
    if booking.payment_method != "PAY_AT_VENUE":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Only pay-at-venue bookings can be marked paid")
    if booking.status in {"CANCELLED", "NO_SHOW"}:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Booking cannot be marked paid")
    booking.payment_status = "PAID"
    db.add(booking)
    db.commit()
    db.refresh(booking)
    facility = db.get(Facility, booking.facility_id)
    return _owner_booking_out((booking, slot, facility, venue, user))


def _slot_is_future(slot: Slot) -> bool:
    now = datetime.now()
    end_dt = datetime.combine(slot.slot_date, slot.end_time)
    return end_dt > now


def owner_mark_no_show(db: Session, owner: User, booking_id: int) -> OwnerBookingOut:
    staff_service.require_manage_access(db, owner)
    booking, slot, user, venue = _get_owner_booking(db, owner, booking_id)
    if booking.status in {"CANCELLED", "NO_SHOW"}:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Booking already closed")
    booking.status = "NO_SHOW"
    booking.payment_status = "UNPAID_NO_SHOW"
    if _slot_is_future(slot):
        slot.status = "available"
        slot.reserved_until = None
        db.add(slot)
    if user.role == "user":
        user.no_show_count = (getattr(user, "no_show_count", 0) or 0) + 1
        db.add(user)
    db.add(booking)
    db.commit()
    db.refresh(booking)
    facility = db.get(Facility, booking.facility_id)
    return _owner_booking_out((booking, slot, facility, venue, user))


def owner_cancel_booking(db: Session, owner: User, booking_id: int, payload: OwnerBookingActionRequest) -> OwnerBookingOut:
    staff_service.require_manage_access(db, owner)
    reason = (payload.reason or "").strip()
    if not reason:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cancellation reason is required")
    booking, slot, user, venue = _get_owner_booking(db, owner, booking_id)
    if booking.status in {"CANCELLED", "NO_SHOW"}:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Booking already closed")
    was_paid_online = (
        booking.payment_status == "PAID"
        and (booking.payment_method or "").upper() in ONLINE_PAYMENT_METHODS
    )
    booking.status = "CANCELLED"
    booking.cancelled_by = "OWNER"
    booking.cancellation_reason = reason
    refund_reference: str | None = None
    if was_paid_online:
        booking.payment_status = "REFUND_DUE"
        payment_method = (booking.payment_method or "").upper()
        if payment_method in {"ONLINE", "RAZORPAY"} and booking.payment_transaction_id:
            try:
                refund_reference = _issue_razorpay_refund(db, booking, venue)
            except HTTPException:
                refund_reference = None
        if refund_reference:
            booking.payment_status = "REFUNDED"
            booking.refund_reference = refund_reference
            booking.refunded_at = utc_now()
            booking.refund_escalated_at = None
            booking.refund_escalation_note = None
        else:
            existing_dispute = db.execute(
                select(RefundDispute).where(
                    RefundDispute.booking_id == booking.id,
                    RefundDispute.status.in_(OPEN_DISPUTE_STATUSES),
                )
            ).scalars().first()
            if existing_dispute is None:
                _create_refund(db, booking, booking.amount_paise, reason)
            booking.refund_escalation_note = (
                "Automatic refund not completed - owner must settle this refund manually."
            )
        # Slot-ghosting guard: cancelling 2+ paid online bookings in a week pauses
        # online payments (Pay at Venue only) for the whole venue.
        cutoff = utc_now() - timedelta(days=7)
        prior_paid_cancellations = int(
            db.scalar(
                select(func.count(Booking.id)).where(
                    Booking.venue_id == venue.id,
                    Booking.status == "CANCELLED",
                    Booking.cancelled_by == "OWNER",
                    Booking.payment_status.in_(("REFUND_DUE", "REFUNDED")),
                    Booking.created_at >= cutoff,
                )
            )
            or 0
        )
        if prior_paid_cancellations + 1 >= 2:
            venue.is_verified = False
    now = datetime.now()
    slot_start = datetime.combine(slot.slot_date, slot.start_time)
    if slot_start > now:
        slot.status = "available"
        slot.reserved_until = None
        db.add(slot)
    venue.owner_cancellation_count = (getattr(venue, "owner_cancellation_count", 0) or 0) + 1
    db.add(venue)
    db.add(booking)
    db.commit()
    db.refresh(booking)
    facility = db.get(Facility, booking.facility_id)

    if booking.payment_status == "REFUNDED" and booking.refund_reference:
        refund_line = f"Refunded (Ref: {booking.refund_reference})"
    elif was_paid_online:
        refund_line = "Full refund initiated"
    else:
        refund_line = "No payment charged"
    cancellation_text = "\n".join(
        [
            "EzziBook booking cancelled",
            f"Venue: {venue.name}",
            f"Booking: {booking.booking_code}",
            f"Unit: {facility.name if facility is not None else ''}",
            f"Date/Time: {slot.slot_date.strftime('%d %b %Y')} · "
            f"{slot.start_time.strftime('%H:%M')} - {slot.end_time.strftime('%H:%M')}",
            f"Reason: {reason}",
            f"Refund: {refund_line}",
        ]
    )
    try:
        whatsapp_service.send_whatsapp_text(phone=user.phone, text=cancellation_text)
    except Exception as exc:  # WhatsApp must never block a cancellation.
        logger.warning(
            "Owner cancellation WhatsApp notification failed for booking %s: %s",
            booking.booking_code,
            exc,
        )
    return _owner_booking_out((booking, slot, facility, venue, user))


def create_walk_in_booking(
    db: Session, owner: User, facility_id: int, slot_id: int, payload: WalkInBookingRequest
) -> OwnerBookingOut:
    staff_service.require_counter_access(db, owner)
    slot = db.query(Slot).filter(Slot.id == slot_id).with_for_update().first()
    if slot is None or slot.facility_id != facility_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Slot not found")
    if slot.status != "available":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Slot is not available for booking")

    facility = db.get(Facility, facility_id)
    if facility is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Facility not found")
    venue = db.execute(
        select(Venue).where(
            Venue.id == facility.venue_id,
            staff_service.venue_access_clause(db, owner),
        )
    ).scalars().first()
    if venue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Facility not found")
    if not venue.is_paid_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Venue registration payment is not active")

    effective_price = slot.custom_price_paise if slot.custom_price_paise is not None else facility.price_per_slot_paise
    is_free = (not facility.is_paid_booking) or effective_price == 0
    amount_paise = 0 if is_free else effective_price

    if payload.paid_at_venue:
        payment_method = "FREE" if is_free else "PAY_AT_VENUE"
        payment_status = "PAID" if (is_free or payload.paid_at_venue) else "PENDING"
    else:
        payment_method = "FREE" if is_free else "PAY_AT_VENUE"
        payment_status = "PAID" if is_free else "PENDING"
    # Walk-in/phone/external recorded at counter - paid_at_venue true means paid now
    if not is_free:
        payment_method = "PAY_AT_VENUE"
        payment_status = "PAID" if payload.paid_at_venue else "PENDING"
    else:
        payment_method = "FREE"
        payment_status = "PAID"

    # resolve or create a shadow customer user for FK integrity
    customer_phone = (payload.customer_phone or "").strip() or None
    customer_name = payload.customer_name.strip()
    if customer_phone:
        customer_user = db.execute(select(User).where(User.phone == customer_phone)).scalars().first()
        if customer_user is None:
            customer_user = User(phone=customer_phone, full_name=customer_name, role="user", is_verified=False)
            db.add(customer_user)
            db.flush()
    else:
        # create a unique placeholder user
        placeholder_phone = f"walkin_{secrets.token_hex(6)}"
        customer_user = User(phone=placeholder_phone, full_name=customer_name, role="user", is_verified=False)
        db.add(customer_user)
        db.flush()

    slot.status = "booked"
    slot.reserved_until = None
    db.add(slot)
    _cancel_unpaid_slot_holds(db, slot)

    booking = Booking(
        booking_code=_generate_booking_code(db),
        user_id=customer_user.id,
        slot_id=slot.id,
        facility_id=facility.id,
        venue_id=venue.id,
        slot_date=slot.slot_date,
        start_time=slot.start_time,
        customer_name=customer_name,
        customer_phone=customer_phone,
        booking_source=payload.booking_source,
        amount_paise=amount_paise,
        status="confirmed",
        payment_method=payment_method,
        payment_status=payment_status,
        confirmation_sent_via="walk_in",
    )
    db.add(booking)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        label = _cart_slot_label(
            facility, slot.slot_date, slot.start_time, slot.end_time
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_integrity_conflict_detail(exc, [label]),
        ) from exc
    db.refresh(booking)
    return _owner_booking_out((booking, slot, facility, venue, customer_user))
