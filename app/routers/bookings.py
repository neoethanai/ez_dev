from datetime import date

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import get_current_user, get_optional_user
from app.models.user import User
from app.schemas.cart import (
    CartBookingCreate,
    CartBookingOut,
    CartHoldCreate,
    CartHoldListOut,
    CartHoldRelease,
)
from app.schemas.payment import (
    ClaimUpiIn,
    PaymentVerificationOut,
    RazorpayOrderOut,
    RazorpayVerifyIn,
)
from app.schemas.booking import (
    BookingCreateRequest,
    BookingFollowUpOut,
    BookingFollowUpUpdate,
    BookingOut,
    CancelBookingOut,
    CheckInResponse,
    CustomerCancelRequest,
    OpenGameActionOut,
    OpenGameOut,
    OpenGameUpdate,
    RaiseRefundDisputeRequest,
    RefundDisputeCreateRequest,
    RefundDisputeOut,
    RescheduleOut,
    RescheduleRequest,
    TicketOut,
    TicketQrOut,
    VenueContactOut,
)
from app.services import booking_service

router = APIRouter(tags=["bookings"])


@router.post(
    "/api/v1/public/bookings/cart",
    response_model=CartBookingOut,
    status_code=status.HTTP_201_CREATED,
)
def create_cart_booking(
    payload: CartBookingCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CartBookingOut:
    """Lock every selected slot atomically and pay once for the whole cart."""
    return booking_service.create_cart_booking(db=db, user=current_user, payload=payload)


@router.post(
    "/api/v1/bookings/hold",
    response_model=CartHoldListOut,
    include_in_schema=False,
)
@router.post("/api/v1/public/bookings/hold", response_model=CartHoldListOut)
def hold_cart_slots(
    payload: CartHoldCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CartHoldListOut:
    """Lock each add-to-cart slot for 5 minutes so checkout cannot lose it."""
    return booking_service.hold_cart_slots(db=db, user=current_user, payload=payload)


@router.post(
    "/api/v1/bookings/hold/release",
    include_in_schema=False,
)
@router.post("/api/v1/public/bookings/hold/release")
def release_cart_holds(
    payload: CartHoldRelease,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, int]:
    """Release held slots immediately when a cart row is removed or cancelled."""
    return {
        "released": booking_service.release_cart_holds(
            db=db, user=current_user, payload=payload
        )
    }


@router.get(
    "/api/v1/bookings/active-holds",
    response_model=CartHoldListOut,
    include_in_schema=False,
)
@router.get("/api/v1/public/bookings/active-holds", response_model=CartHoldListOut)
def active_cart_holds(
    venue_slug: str | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CartHoldListOut:
    """Restore this customer's live 5-minute cart holds and clear expired ones."""
    return booking_service.active_cart_holds(
        db=db, user=current_user, venue_slug=venue_slug
    )


@router.post(
    "/api/v1/public/bookings/{booking_or_cart_code}/razorpay/order",
    response_model=RazorpayOrderOut,
)
def create_razorpay_order(
    booking_or_cart_code: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RazorpayOrderOut:
    """Create/reuse a venue-owned Razorpay order for one booking or a cart."""
    return booking_service.create_razorpay_order(
        db=db, user=current_user, booking_or_cart_code=booking_or_cart_code
    )


@router.post(
    "/api/v1/public/bookings/{booking_or_cart_code}/razorpay/verify",
    response_model=PaymentVerificationOut,
)
def verify_razorpay_payment(
    booking_or_cart_code: str,
    payload: RazorpayVerifyIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PaymentVerificationOut:
    """Verify the venue's HMAC signature and confirm the paid booking(s)."""
    return booking_service.verify_razorpay_payment(
        db=db,
        user=current_user,
        booking_or_cart_code=booking_or_cart_code,
        payload=payload,
    )


@router.post(
    "/api/v1/public/bookings/{booking_or_cart_code}/claim-upi",
    response_model=PaymentVerificationOut,
)
def claim_upi_payment(
    booking_or_cart_code: str,
    payload: ClaimUpiIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PaymentVerificationOut:
    """Record a direct-UPI transfer and place it in the owner's approval queue."""
    return booking_service.claim_upi_payment(
        db=db,
        user=current_user,
        booking_or_cart_code=booking_or_cart_code,
        payload=payload,
    )


@router.post(
    "/api/v1/public/bookings/{booking_or_cart_code}/switch-to-venue",
    response_model=PaymentVerificationOut,
)
def switch_to_pay_at_venue(
    booking_or_cart_code: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PaymentVerificationOut:
    """Convert an unpaid online booking to a confirmed pay-at-venue booking."""
    return booking_service.switch_to_pay_at_venue(
        db=db, user=current_user, booking_or_cart_code=booking_or_cart_code
    )


@router.get("/api/v1/public/tickets/{code}", response_model=TicketOut)
def get_public_ticket(
    code: str,
    viewer: User | None = Depends(get_optional_user),
    db: Session = Depends(get_db),
    wa_token: str | None = Query(default=None, max_length=4096),
) -> TicketOut:
    """Look up a single code or a shared cart code and return its ENTRY PASS."""
    return booking_service.get_booking_ticket(
        db=db, booking_code=code, viewer=viewer, wa_token=wa_token
    )


@router.get("/api/v1/public/whatsapp-passes", response_model=list[BookingOut])
def list_whatsapp_passes(
    wa_token: str = Query(min_length=8, max_length=4096),
    db: Session = Depends(get_db),
) -> list[BookingOut]:
    """Zero-login pass history for the phone inside a read-only WhatsApp token."""
    return booking_service.list_whatsapp_passes(db=db, wa_token=wa_token)


@router.post("/bookings", response_model=BookingOut, status_code=status.HTTP_201_CREATED)
def create_booking(
    payload: BookingCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BookingOut:
    return booking_service.create_booking(db=db, user=current_user, payload=payload)


@router.get("/bookings/me", response_model=list[BookingOut])
def list_my_bookings(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    limit: int = Query(10, ge=1, le=50),
    offset: int = Query(0, ge=0),
) -> list[BookingOut]:
    return booking_service.list_my_bookings(
        db=db, user=current_user, limit=limit, offset=offset
    )


@router.get("/bookings/open-games", response_model=list[OpenGameOut])
def list_open_games(
    city: str | None = None,
    slot_date: date | None = None,
    db: Session = Depends(get_db),
) -> list[OpenGameOut]:
    """Public partner finder: upcoming games with remaining spots."""
    return booking_service.list_open_games(db=db, city=city, slot_date=slot_date)


@router.post("/bookings/{booking_id}/open-game", response_model=OpenGameOut)
def set_open_game(
    booking_id: int,
    payload: OpenGameUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OpenGameOut:
    return booking_service.set_open_game(
        db=db, user=current_user, booking_id=booking_id, payload=payload
    )


@router.post("/bookings/{booking_id}/join", response_model=OpenGameActionOut)
def join_open_game(
    booking_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OpenGameActionOut:
    return booking_service.join_open_game(db=db, user=current_user, booking_id=booking_id)


@router.post("/bookings/{booking_id}/leave", response_model=OpenGameActionOut)
def leave_open_game(
    booking_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OpenGameActionOut:
    return booking_service.leave_open_game(db=db, user=current_user, booking_id=booking_id)


@router.get(
    "/bookings/{booking_code}/ticket",
    response_model=TicketOut,
    response_model_exclude_unset=True,
)
def get_booking_ticket(
    booking_code: str,
    viewer: User | None = Depends(get_optional_user),
    db: Session = Depends(get_db),
    wa_token: str | None = Query(default=None, max_length=4096),
) -> TicketOut:
    """Invite data is public; the ENTRY PASS is only returned to host or joined players."""
    return booking_service.get_booking_ticket(
        db=db, booking_code=booking_code, viewer=viewer, wa_token=wa_token
    )


@router.get(
    "/bookings/{booking_code}/ticket-qr",
    response_model=TicketQrOut,
    response_model_exclude_unset=True,
)
def get_ticket_qr(
    booking_code: str,
    viewer: User | None = Depends(get_optional_user),
    db: Session = Depends(get_db),
    wa_token: str | None = Query(default=None, max_length=4096),
) -> TicketQrOut:
    """Gate QR is only returned to the host or a JOINED participant."""
    return booking_service.get_ticket_qr(
        db=db, booking_code=booking_code, viewer=viewer, wa_token=wa_token
    )


@router.get(
    "/bookings/{booking_code}/venue-contact",
    response_model=VenueContactOut,
    response_model_exclude_unset=True,
)
def get_venue_contact(
    booking_code: str,
    viewer: User | None = Depends(get_optional_user),
    db: Session = Depends(get_db),
    wa_token: str | None = Query(default=None, max_length=4096),
) -> VenueContactOut:
    """Reveal the venue contact on request from a valid booking pass."""
    return booking_service.get_venue_contact(
        db=db, booking_code=booking_code, viewer=viewer, wa_token=wa_token
    )


@router.post("/bookings/{booking_code}/cancel", response_model=CancelBookingOut)
def cancel_booking(
    booking_code: str,
    payload: CustomerCancelRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CancelBookingOut:
    return booking_service.cancel_booking(
        db=db, user=current_user, booking_code=booking_code, payload=payload
    )


@router.post("/bookings/{booking_code}/reschedule", response_model=RescheduleOut)
def reschedule_booking(
    booking_code: str,
    payload: RescheduleRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RescheduleOut:
    return booking_service.reschedule_booking(
        db=db, user=current_user, booking_code=booking_code, payload=payload
    )


@router.post("/bookings/{booking_code}/refund-dispute", response_model=RefundDisputeOut)
def raise_refund_dispute(
    booking_code: str,
    payload: RefundDisputeCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RefundDisputeOut:
    return booking_service.raise_refund_dispute(
        db=db, user=current_user, booking_code=booking_code, payload=payload
    )


@router.post("/api/v1/public/bookings/{booking_code}/raise-refund-dispute", response_model=RefundDisputeOut)
def raise_public_refund_dispute(
    booking_code: str,
    payload: RaiseRefundDisputeRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RefundDisputeOut:
    return booking_service.raise_refund_dispute(
        db=db, user=current_user, booking_code=booking_code, payload=payload
    )


@router.get("/refund-disputes/mine", response_model=list[RefundDisputeOut])
def list_my_refund_disputes(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[RefundDisputeOut]:
    return booking_service.list_my_refund_disputes(db=db, user=current_user)


@router.post("/bookings/{booking_code}/check-in", response_model=CheckInResponse)
def check_in_booking(
    booking_code: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CheckInResponse:
    return booking_service.check_in_booking(
        db=db,
        owner=current_user,
        booking_code=booking_code,
    )


@router.patch("/bookings/{booking_id}/followup", response_model=BookingFollowUpOut)
def set_booking_followup(
    booking_id: int,
    payload: BookingFollowUpUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BookingFollowUpOut:
    """Set or clear the per-booking scheduled follow-up date (owner or staff)."""
    return booking_service.set_booking_followup(
        db=db, user=current_user, booking_id=booking_id, payload=payload
    )
