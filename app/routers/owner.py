from datetime import date

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import get_current_user
from app.models.user import User
from app.schemas.subscription import (
    OwnerInvoiceHistoryItem,
    OwnerSubscriptionStatusOut,
    SubscriptionConsentIn,
    SubscriptionPaymentOut,
    SubscriptionPaymentVerifyIn,
)
from app.schemas.booking import (
    MarkRefundedRequest,
    OwnerBookingActionRequest,
    OwnerBookingOut,
    OwnerBookingsResponse,
    RefundDisputeOut,
    RefundDisputeResolveRequest,
    RescheduleRequest,
    UpdateWalkInCustomerRequest,
    WalkInBookingRequest,
)
from app.schemas.slot import BlockRangeRequest, BulkActionOut, BulkPriceUpdateRequest
from app.schemas.venue import (
    CounterFacilityOut,
    SupportTicketCreate,
    SupportTicketOut,
    VenueStaffCreate,
    VenueStaffOut,
    WhatsAppLinkOut,
)
from app.services import (
    booking_service,
    invoice_service,
    slot_service,
    staff_service,
    subscription_service,
    venue_service,
)

router = APIRouter(prefix="/api/v1/owner", tags=["owner"])

# The owner dashboard calls these exact paths for staff management and counter bookings.
STAFF_COLLECTION_ROUTE = "/venues/{venue_id}/staff"
STAFF_MEMBER_ROUTE = "/venues/{venue_id}/staff/{staff_id}"
WALK_IN_ROUTE = "/facilities/{facility_id}/slots/{slot_id}/walk-in"


@router.get("/me")
def owner_me(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, str | None]:
    """Portal identity: role plus the staff sub-role (manager/desk) if applicable."""
    staff_role = staff_service.staff_subrole(db, current_user)
    return {
        "role": current_user.role,
        "staff_role": staff_role,
    }


@router.get("/subscription", response_model=OwnerSubscriptionStatusOut)
def get_my_subscription(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OwnerSubscriptionStatusOut:
    """Renewal state, amount due and AutoPay consent for the billing tab."""
    return subscription_service.subscription_status(db, current_user)


@router.post("/subscription/consent", response_model=OwnerSubscriptionStatusOut)
def accept_subscription_consent(
    payload: SubscriptionConsentIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OwnerSubscriptionStatusOut:
    """Accept the current plan price and/or toggle AutoPay."""
    return subscription_service.accept_pricing_consent(db, current_user, payload)


@router.post("/subscription/pay", response_model=SubscriptionPaymentOut)
def start_subscription_payment(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SubscriptionPaymentOut:
    """Create a renewal order at the live plan price (consent enforced)."""
    return subscription_service.initiate_subscription_payment(db, current_user)


@router.post("/subscription/verify", response_model=SubscriptionPaymentOut)
def verify_subscription_payment(
    payload: SubscriptionPaymentVerifyIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SubscriptionPaymentOut:
    """Verify a renewal; failures are persisted with their reason."""
    return subscription_service.verify_subscription_payment(db, current_user, payload)


@router.get("/invoices", response_model=list[OwnerInvoiceHistoryItem])
def list_my_invoices(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[OwnerInvoiceHistoryItem]:
    """Payment & GST invoice history for this owner."""
    return subscription_service.owner_invoice_history(db, current_user)


@router.get("/invoices/{invoice_id}/print", response_class=Response)
def print_my_invoice(
    invoice_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """One-click printable GST invoice, scoped to the signed-in owner."""
    markup = invoice_service.render_owner_print_html(db, current_user, invoice_id)
    return Response(content=markup, media_type="text/html")


@router.get("/support-tickets", response_model=list[SupportTicketOut])
def list_my_support_tickets(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[SupportTicketOut]:
    return venue_service.list_owner_support_tickets(db=db, owner=current_user)


@router.post(
    "/support-tickets",
    response_model=SupportTicketOut,
    status_code=status.HTTP_201_CREATED,
)
def raise_support_ticket(
    payload: SupportTicketCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SupportTicketOut:
    return venue_service.create_support_ticket(db=db, owner=current_user, payload=payload)


@router.get("/counter/facilities", response_model=list[CounterFacilityOut])
def list_counter_facilities(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[CounterFacilityOut]:
    return venue_service.list_counter_facilities(db=db, user=current_user)


@router.get(STAFF_COLLECTION_ROUTE, response_model=list[VenueStaffOut])
def list_venue_staff(
    venue_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[VenueStaffOut]:
    return venue_service.list_venue_staff(db=db, owner=current_user, venue_id=venue_id)


@router.post(
    STAFF_COLLECTION_ROUTE,
    response_model=VenueStaffOut,
    status_code=status.HTTP_201_CREATED,
)
def add_venue_staff(
    venue_id: int,
    payload: VenueStaffCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> VenueStaffOut:
    return venue_service.add_venue_staff(
        db=db, owner=current_user, venue_id=venue_id, payload=payload
    )


@router.delete(STAFF_MEMBER_ROUTE, response_model=VenueStaffOut)
def remove_venue_staff(
    venue_id: int,
    staff_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> VenueStaffOut:
    return venue_service.remove_venue_staff(
        db=db, owner=current_user, venue_id=venue_id, staff_id=staff_id
    )


@router.get("/bookings", response_model=OwnerBookingsResponse)
def list_owner_bookings(
    date_filter: str = Query(
        "today",
        pattern="^(today|this_week|this_month|upcoming|past|all|refunds)$",
    ),
    search: str | None = Query(None),
    facility_id: int | None = Query(None, ge=1),
    status_filter: str = Query(
        "all",
        pattern="^(all|pending_checkin|checked_in|pay_at_venue_due|payment_claimed|needs_action)$",
    ),
    sort: str = Query("newest", pattern="^(newest|oldest|slot_time)$"),
    start_date: date | None = Query(None),
    end_date: date | None = Query(None),
    limit: int = Query(15, ge=1, le=100),
    offset: int = Query(0, ge=0),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OwnerBookingsResponse:
    return booking_service.list_owner_bookings(
        db=db,
        owner=current_user,
        date_filter=date_filter,
        search=search,
        facility_id=facility_id,
        status_filter=status_filter,
        sort=sort,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
        offset=offset,
    )


@router.post("/bookings/{booking_id}/mark-refunded", response_model=OwnerBookingOut)
def mark_booking_refunded(
    booking_id: int,
    payload: MarkRefundedRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OwnerBookingOut:
    return booking_service.owner_mark_refunded(
        db=db, owner=current_user, booking_id=booking_id, payload=payload
    )


@router.post("/bookings/{booking_id}/check-in", response_model=OwnerBookingOut)
def check_in_owner_booking(
    booking_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OwnerBookingOut:
    return booking_service.owner_check_in_booking(db=db, owner=current_user, booking_id=booking_id)


@router.post("/bookings/{booking_id}/undo-check-in", response_model=OwnerBookingOut)
def undo_check_in_owner_booking(
    booking_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OwnerBookingOut:
    return booking_service.owner_undo_check_in(db=db, owner=current_user, booking_id=booking_id)


@router.post("/bookings/{booking_id}/mark-paid", response_model=OwnerBookingOut)
def mark_booking_paid(
    booking_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OwnerBookingOut:
    return booking_service.owner_mark_paid(db=db, owner=current_user, booking_id=booking_id)


@router.post("/bookings/{booking_id}/no-show", response_model=OwnerBookingOut)
def mark_booking_no_show(
    booking_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OwnerBookingOut:
    return booking_service.owner_mark_no_show(db=db, owner=current_user, booking_id=booking_id)


@router.post("/bookings/{booking_id}/cancel", response_model=OwnerBookingOut)
def cancel_owner_booking(
    booking_id: int,
    payload: OwnerBookingActionRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OwnerBookingOut:
    return booking_service.owner_cancel_booking(
        db=db, owner=current_user, booking_id=booking_id, payload=payload
    )


@router.get("/refund-disputes", response_model=list[RefundDisputeOut])
def list_refund_disputes(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[RefundDisputeOut]:
    return booking_service.list_owner_refund_disputes(db=db, owner=current_user)


@router.post("/refund-disputes/{dispute_id}/resolve", response_model=RefundDisputeOut)
def resolve_refund_dispute(
    dispute_id: int,
    payload: RefundDisputeResolveRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RefundDisputeOut:
    return booking_service.resolve_refund_dispute(
        db=db, owner=current_user, dispute_id=dispute_id, payload=payload
    )


@router.get("/venues/{venue_id}/whatsapp-link", response_model=WhatsAppLinkOut)
def get_venue_whatsapp_link(
    venue_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, str | None]:
    return venue_service.get_owner_whatsapp_link(
        db=db, owner=current_user, venue_id=venue_id
    )


@router.post("/facilities/{facility_id}/slots/bulk-price", response_model=BulkActionOut)
def bulk_update_slot_prices(
    facility_id: int,
    payload: BulkPriceUpdateRequest,
    apply_to_category: bool = False,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BulkActionOut:
    return slot_service.bulk_update_slot_prices(
        db=db,
        owner=current_user,
        facility_id=facility_id,
        payload=payload,
        apply_to_category=apply_to_category or payload.apply_to_category,
    )


@router.post("/facilities/{facility_id}/slots/block-range", response_model=BulkActionOut)
def block_slots_range(
    facility_id: int,
    payload: BlockRangeRequest,
    apply_to_category: bool = False,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BulkActionOut:
    return slot_service.block_slots_range(
        db=db,
        owner=current_user,
        facility_id=facility_id,
        payload=payload,
        apply_to_category=apply_to_category or payload.apply_to_category,
    )


@router.post("/bookings/{booking_id}/adjust-time", response_model=OwnerBookingOut)
def adjust_booking_time(
    booking_id: int,
    payload: RescheduleRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OwnerBookingOut:
    return booking_service.owner_adjust_booking_time(
        db=db, owner=current_user, booking_id=booking_id, payload=payload
    )


@router.patch("/bookings/{booking_id}/customer", response_model=OwnerBookingOut)
def update_walk_in_customer(
    booking_id: int,
    payload: UpdateWalkInCustomerRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OwnerBookingOut:
    return booking_service.owner_update_walk_in_customer(
        db=db, owner=current_user, booking_id=booking_id, payload=payload
    )


@router.post(
    WALK_IN_ROUTE,
    response_model=OwnerBookingOut,
    status_code=status.HTTP_201_CREATED,
)
def create_walk_in_booking(
    facility_id: int,
    slot_id: int,
    payload: WalkInBookingRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OwnerBookingOut:
    return booking_service.create_walk_in_booking(
        db=db,
        owner=current_user,
        facility_id=facility_id,
        slot_id=slot_id,
        payload=payload,
    )
