from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import get_current_user
from app.models.user import User
from app.models.venue import Facility, Venue
from app.schemas.cart import AvailabilityGridOut, NextAvailableDateOut
from app.schemas.payment import OwnerPaymentVerifyIn, PaymentVerificationOut
from app.schemas.pricing import OwnerPricingInfoOut, PublicPricingOut
from app.schemas.venue import (
    CategoryBulkUpdate,
    CategoryBulkUpdateOut,
    ConsentRequest,
    ContactOTPRequest,
    FacilityBulkCreate,
    FacilityCreate,
    FacilityOut,
    FacilityUpdate,
    FollowUpLogCreate,
    FollowUpLogOut,
    FollowUpSettingsUpdate,
    FollowUpsOut,
    PaymentOrderOut,
    PaymentSettingsUpdateOut,
    PublicVenueOut,
    QuotaUnlockVerify,
    ScheduleAlertOut,
    ScheduleOverviewOut,
    UnblockRangeOut,
    UnblockRangeRequest,
    VenueCreate,
    VenueOut,
    VenuePaymentSettingsUpdate,
    VenuePhotoOut,
    VenuePresetOut,
    VenueUpdate,
)
from app.services import booking_service, pricing_service, venue_service

router = APIRouter(tags=["venues"])


@router.post("/users/consent")
def record_consent(
    payload: ConsentRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    return venue_service.record_consent(db=db, user=current_user, version=payload.privacy_policy_version)


@router.delete("/users/me")
def erase_user_data(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    return venue_service.erase_user_data(db=db, user=current_user)


@router.get("/venues/pricing-info", response_model=OwnerPricingInfoOut)
def pricing_info(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OwnerPricingInfoOut:
    return pricing_service.get_owner_pricing_info(db=db, owner=current_user)


@router.get("/venues/mine", response_model=list[VenueOut])
def list_my_venues(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[Venue]:
    return venue_service.list_my_venues(db=db, owner=current_user)


@router.get("/venues/code/{venue_code}", response_model=PublicVenueOut)
def get_venue_by_code(venue_code: str, db: Session = Depends(get_db)) -> PublicVenueOut:
    venue, facilities = venue_service.get_public_venue_by_code(db=db, venue_code=venue_code)
    return PublicVenueOut(
        id=venue.id,
        name=venue.name,
        venue_code=venue.venue_code,
        pass_style=getattr(venue, "pass_style", "standard") or "standard",
        address=venue.address,
        city=venue.city,
        latitude=getattr(venue, "latitude", None),
        longitude=getattr(venue, "longitude", None),
        google_maps_url=getattr(venue, "google_maps_url", None),
        is_verified=bool(getattr(venue, "is_verified", False)),
        payment_gateway=getattr(venue, "payment_gateway", "razorpay") or "razorpay",
        is_paid_active=venue.is_paid_active,
        included_facilities_quota=venue.included_facilities_quota,
        paid_extra_facilities=venue.paid_extra_facilities,
        payout_mode=venue.payout_mode,
        **booking_service.public_payment_options(venue, facilities),
        venue_type=getattr(venue, "venue_type", None),
        photos_json=getattr(venue, "photos_json", None),
        house_rules=getattr(venue, "house_rules", None),
        about_text=getattr(venue, "about_text", None),
        cancellation_cutoff_hours=int(getattr(venue, "cancellation_cutoff_hours", 12) or 0)
        if getattr(venue, "cancellation_cutoff_hours", 12) is not None
        else 12,
        max_free_bookings_per_day=int(getattr(venue, "max_free_bookings_per_day", 1) or 0)
        if getattr(venue, "max_free_bookings_per_day", 1) is not None
        else 1,
        whatsapp_deep_link=None,
        facilities=[
            FacilityOut(
                id=facility.id,
                venue_id=facility.venue_id,
                name=facility.name,
                sport_or_category=facility.sport_or_category,
                category=getattr(facility, "category", None),
                is_paid_booking=facility.is_paid_booking,
                price_per_slot_paise=facility.price_per_slot_paise,
                slot_duration_minutes=facility.slot_duration_minutes,
                payment_mode=getattr(facility, "payment_mode", "BOTH") or "BOTH",
                booking_mode=getattr(facility, "booking_mode", "BOTH"),
                weekend_price=getattr(facility, "weekend_price", None),
                duration_prices_json=getattr(facility, "duration_prices_json", None),
                is_active=facility.is_active,
                allow_player_joins=bool(getattr(facility, "allow_player_joins", True)),
                allow_duration_extend=bool(getattr(facility, "allow_duration_extend", True)),
                extension_step_minutes=getattr(facility, "extension_step_minutes", None),
            )
            for facility in facilities
        ],
    )


@router.post("/venues", response_model=VenueOut, status_code=status.HTTP_201_CREATED)
def create_venue(
    payload: VenueCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Venue:
    return venue_service.create_venue(db=db, owner=current_user, payload=payload)


@router.post("/venues/{venue_id}/contact-otp")
def request_contact_phone_otp(
    venue_id: int,
    payload: ContactOTPRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return venue_service.request_contact_phone_otp(
        db=db, owner=current_user, venue_id=venue_id, phone=payload.phone
    )


@router.patch("/venues/{venue_id}", response_model=VenueOut)
def update_venue(
    venue_id: int,
    payload: VenueUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Venue:
    return venue_service.update_venue(
        db=db, owner=current_user, venue_id=venue_id, payload=payload
    )


@router.post(
    "/venues/{venue_id}/pay-registration",
    response_model=PaymentOrderOut,
    status_code=status.HTTP_201_CREATED,
)
def pay_registration(
    venue_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return venue_service.initiate_venue_registration_payment(db=db, owner=current_user, venue_id=venue_id)


@router.post(
    "/venues/{venue_id}/pay-extra-facility",
    response_model=PaymentOrderOut,
    status_code=status.HTTP_201_CREATED,
)
def pay_extra_facility(
    venue_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return venue_service.initiate_extra_facility_payment(
        db=db, owner=current_user, venue_id=venue_id
    )


@router.post("/payments/mock-confirm/{gateway_order_id}", response_model=PaymentOrderOut)
def mock_confirm_payment(
    gateway_order_id: str,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return venue_service.confirm_mock_payment(db=db, gateway_order_id=gateway_order_id)


@router.post(
    "/venues/{venue_id}/facilities",
    response_model=FacilityOut,
    status_code=status.HTTP_201_CREATED,
)
def add_facility(
    venue_id: int,
    payload: FacilityCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Facility:
    return venue_service.add_facility(db=db, owner=current_user, venue_id=venue_id, payload=payload)


@router.patch("/venues/{venue_id}/facilities/{facility_id}", response_model=FacilityOut)
def update_facility(
    venue_id: int,
    facility_id: int,
    payload: FacilityUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Facility:
    return venue_service.update_facility(
        db=db,
        owner=current_user,
        venue_id=venue_id,
        facility_id=facility_id,
        payload=payload,
    )


@router.get("/venues/{venue_id}/facilities", response_model=list[FacilityOut])
def list_facilities(
    venue_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[Facility]:
    return venue_service.list_facilities(db=db, owner=current_user, venue_id=venue_id)


# Owner/staff portal calls these versioned routes; all logic stays in the service.
api_v1_router = APIRouter(prefix="/api/v1", tags=["venues"])


@api_v1_router.get("/venues/presets", response_model=list[VenuePresetOut])
def venue_presets() -> list[VenuePresetOut]:
    """Structured venue types and categories for the guided owner wizard."""
    return venue_service.venue_presets()


@api_v1_router.patch(
    "/venues/payment-settings", response_model=PaymentSettingsUpdateOut
)
def update_payment_settings(
    payload: VenuePaymentSettingsUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PaymentSettingsUpdateOut:
    """Save direct-to-venue credentials for one venue or every owned venue."""
    return venue_service.apply_payment_settings(
        db=db, owner=current_user, payload=payload
    )


@api_v1_router.get("/public/pricing", response_model=PublicPricingOut)
def public_pricing(db: Session = Depends(get_db)) -> PublicPricingOut:
    """Current platform prices and the latest Super-Admin notice, for the owner UI."""
    return pricing_service.get_public_pricing(db=db)


@api_v1_router.get(
    "/public/venues/{venue_slug}/availability-grid",
    response_model=AvailabilityGridOut,
)
def availability_grid(
    venue_slug: str,
    date: date = Query(..., description="YYYY-MM-DD"),
    category: str | None = None,
    db: Session = Depends(get_db),
) -> AvailabilityGridOut:
    """Time-first booking grid: every unit's slots and exact price for one date."""
    return venue_service.get_availability_grid(
        db=db, venue_slug=venue_slug, slot_date=date, category=category
    )


@api_v1_router.get(
    "/public/venues/{venue_slug}/next-available",
    response_model=NextAvailableDateOut,
)
def next_available_date(
    venue_slug: str,
    category: str | None = None,
    facility_id: int | None = None,
    db: Session = Depends(get_db),
) -> NextAvailableDateOut:
    """Earliest bookable date so the booking page never lands on a dead day."""
    return venue_service.get_next_available_date(
        db=db, venue_slug=venue_slug, category=category, facility_id=facility_id
    )


@api_v1_router.post(
    "/venues/{venue_id}/facilities/bulk",
    response_model=list[FacilityOut],
    status_code=status.HTTP_201_CREATED,
)
def bulk_add_facilities(
    venue_id: int,
    payload: FacilityBulkCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[Facility]:
    return venue_service.bulk_create_facilities(
        db=db, owner=current_user, venue_id=venue_id, payload=payload
    )


@api_v1_router.patch(
    "/venues/{venue_id}/facilities/{facility_id}", response_model=FacilityOut
)
def update_facility_v1(
    venue_id: int,
    facility_id: int,
    payload: FacilityUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Facility:
    """Compatibility alias for owner unit edits, including reactivation."""
    return update_facility(
        venue_id=venue_id,
        facility_id=facility_id,
        payload=payload,
        current_user=current_user,
        db=db,
    )


@api_v1_router.patch(
    "/venues/{venue_id}/categories/bulk-update",
    response_model=CategoryBulkUpdateOut,
)
def bulk_update_category(
    venue_id: int,
    payload: CategoryBulkUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CategoryBulkUpdateOut:
    """Apply one pricing/rules edit to every active unit in a category."""
    return venue_service.bulk_update_category(
        db=db, owner=current_user, venue_id=venue_id, payload=payload
    )


@api_v1_router.post(
    "/venues/{venue_id}/bookings/{booking_or_cart_code}/verify-payment",
    response_model=PaymentVerificationOut,
)
def verify_booking_payment(
    venue_id: int,
    booking_or_cart_code: str,
    payload: OwnerPaymentVerifyIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PaymentVerificationOut:
    """Owner approves or rejects a customer's claimed direct-UPI payment."""
    return booking_service.owner_verify_payment(
        db=db,
        owner=current_user,
        venue_id=venue_id,
        booking_or_cart_code=booking_or_cart_code,
        payload=payload,
    )


@api_v1_router.post("/venues/{venue_id}/quota-unlock/order")
def create_quota_unlock_order(
    venue_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Create a category-unlock order at the live platform price (Razorpay or UPI)."""
    return venue_service.create_quota_unlock_order(
        db=db, owner=current_user, venue_id=venue_id
    )


@api_v1_router.post("/venues/{venue_id}/quota-unlock/verify")
def verify_quota_unlock(
    venue_id: int,
    payload: QuotaUnlockVerify,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Verify the gateway signature or manual UTR once; increment quota exactly once."""
    return venue_service.verify_quota_unlock(
        db=db, owner=current_user, venue_id=venue_id, payload=payload
    )


@api_v1_router.delete("/venues/{venue_id}/facilities/{facility_id}")
def delete_facility(
    venue_id: int,
    facility_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """Safely delete, archive or block removal of a venue unit."""
    return venue_service.delete_facility(
        db=db, owner=current_user, venue_id=venue_id, facility_id=facility_id
    )


@api_v1_router.post("/venues/{venue_id}/photos", response_model=VenuePhotoOut)
async def upload_venue_photo(
    venue_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> VenuePhotoOut:
    """Accept a raw JPEG/PNG/WebP body; only the saved WebP URL is stored in PostgreSQL."""
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip()
    photos = venue_service.save_venue_photo(
        db=db,
        owner=current_user,
        venue_id=venue_id,
        raw_bytes=await request.body(),
        content_type=content_type,
    )
    return VenuePhotoOut(photos=photos)


@api_v1_router.delete("/venues/{venue_id}/photos", response_model=VenuePhotoOut)
def delete_venue_photo(
    venue_id: int,
    url: str = Query(description="Relative /uploads/venues/{id}/... URL to remove"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> VenuePhotoOut:
    photos = venue_service.delete_venue_photo(
        db=db, owner=current_user, venue_id=venue_id, url=url
    )
    return VenuePhotoOut(photos=photos)


@api_v1_router.get("/venues/{venue_id}/followups", response_model=FollowUpsOut)
def get_venue_followups(
    venue_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> FollowUpsOut:
    return venue_service.get_venue_followups(db=db, user=current_user, venue_id=venue_id)


@api_v1_router.put("/venues/{venue_id}/followup-settings")
def update_followup_settings(
    venue_id: int,
    payload: FollowUpSettingsUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return venue_service.update_followup_settings(
        db=db, user=current_user, venue_id=venue_id, payload=payload
    )


@api_v1_router.post("/venues/{venue_id}/followups/log", response_model=FollowUpLogOut)
def log_followup(
    venue_id: int,
    payload: FollowUpLogCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> FollowUpLogOut:
    return venue_service.log_customer_followup(
        db=db, user=current_user, venue_id=venue_id, payload=payload
    )


@api_v1_router.delete("/venues/{venue_id}/followups/log/{log_id}")
def undo_followup(
    venue_id: int,
    log_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return venue_service.undo_customer_followup(
        db=db, user=current_user, venue_id=venue_id, log_id=log_id
    )


@api_v1_router.get(
    "/venues/{venue_id}/facilities/{facility_id}/schedule-overview",
    response_model=ScheduleOverviewOut,
)
def facility_schedule_overview(
    venue_id: int,
    facility_id: int,
    days: int = Query(default=30, ge=1, le=90),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ScheduleOverviewOut:
    """Coverage, daily status, active holidays and the facility's audit trail."""
    return venue_service.get_facility_schedule_overview(
        db=db,
        user=current_user,
        venue_id=venue_id,
        facility_id=facility_id,
        days=days,
    )


@api_v1_router.get(
    "/venues/{venue_id}/schedule-alerts",
    response_model=list[ScheduleAlertOut],
)
def venue_schedule_alerts(
    venue_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[ScheduleAlertOut]:
    return venue_service.get_venue_schedule_alerts(
        db=db, user=current_user, venue_id=venue_id
    )


@api_v1_router.post(
    "/venues/{venue_id}/facilities/{facility_id}/unblock-range",
    response_model=UnblockRangeOut,
)
def unblock_facility_range(
    venue_id: int,
    facility_id: int,
    payload: UnblockRangeRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UnblockRangeOut:
    return venue_service.unblock_slots_range(
        db=db,
        user=current_user,
        venue_id=venue_id,
        facility_id=facility_id,
        date_from=payload.date_from,
        date_to=payload.date_to,
    )
