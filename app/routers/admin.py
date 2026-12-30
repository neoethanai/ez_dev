from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import get_current_user
from app.models.user import User
from app.schemas.admin import (
    AdminOverviewOut,
    AdminOverviewStatus,
    FacilityStatusUpdate,
    ModerationOut,
    OwnerMaxVenuesUpdate,
    OwnerStatusUpdate,
    ReminderSettingsOut,
    ReminderSettingsUpdate,
    VenueStatusUpdate,
)
from app.schemas.booking import AdminRefundDisputeOut, AdminRefundDisputeResolveRequest
from app.schemas.pricing import PricingMutationOut, PricingOverviewOut, PricingPlanCreate
from app.schemas.subscription import SubscriptionOut
from app.schemas.venue import SupportTicketOut, SupportTicketUpdate
from app.services import admin_service, booking_service, subscription_service

router = APIRouter(tags=["admin"])


@router.patch(
    "/api/v1/admin/owners/{owner_id}/max-venues", response_model=SubscriptionOut
)
def set_owner_max_venues(
    owner_id: int,
    payload: OwnerMaxVenuesUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SubscriptionOut:
    return subscription_service.set_owner_max_venues(
        db=db, admin=current_user, owner_id=owner_id, max_venues=payload.max_venues
    )


@router.get("/admin/pricing", response_model=PricingOverviewOut)
def get_pricing(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PricingOverviewOut:
    return admin_service.get_pricing_overview(db=db, admin=current_user)


@router.post("/admin/pricing", response_model=PricingMutationOut)
def update_pricing(
    payload: PricingPlanCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PricingMutationOut:
    return admin_service.create_pricing_plan(db=db, admin=current_user, payload=payload)


# Versioned aliases for clients that call /api/v1/admin/*; behaviour is identical.
@router.get("/api/v1/admin/pricing", response_model=PricingOverviewOut, include_in_schema=False)
def get_pricing_v1(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PricingOverviewOut:
    return get_pricing(current_user=current_user, db=db)


@router.post("/api/v1/admin/pricing", response_model=PricingMutationOut, include_in_schema=False)
def update_pricing_v1(
    payload: PricingPlanCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PricingMutationOut:
    return update_pricing(payload=payload, current_user=current_user, db=db)


@router.get("/admin/overview", response_model=AdminOverviewOut)
def get_overview(
    q: str | None = None,
    status: AdminOverviewStatus = "all",
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AdminOverviewOut:
    return admin_service.get_moderation_overview(
        db=db,
        admin=current_user,
        q=q,
        status=status,
        page=page,
        page_size=page_size,
    )


@router.patch("/admin/owners/{owner_id}/status", response_model=ModerationOut)
def set_owner_status(
    owner_id: int,
    payload: OwnerStatusUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ModerationOut:
    return admin_service.set_owner_status(
        db=db, admin=current_user, owner_id=owner_id, payload=payload
    )


@router.patch("/admin/venues/{venue_id}/status", response_model=ModerationOut)
def set_venue_status(
    venue_id: int,
    payload: VenueStatusUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ModerationOut:
    return admin_service.set_venue_status(
        db=db, admin=current_user, venue_id=venue_id, payload=payload
    )


@router.post("/admin/venues/{venue_id}/verify", response_model=ModerationOut)
def verify_venue(
    venue_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ModerationOut:
    return admin_service.verify_venue(db=db, admin=current_user, venue_id=venue_id)


@router.post("/admin/venues/{venue_id}/unverify", response_model=ModerationOut)
def unverify_venue(
    venue_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ModerationOut:
    return admin_service.unverify_venue(db=db, admin=current_user, venue_id=venue_id)


@router.post("/admin/venues/{venue_id}/manual-upi", response_model=ModerationOut)
def toggle_venue_manual_upi(
    venue_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ModerationOut:
    return admin_service.toggle_manual_upi(
        db=db, admin=current_user, venue_id=venue_id
    )


@router.patch("/admin/facilities/{facility_id}/status", response_model=ModerationOut)
def set_facility_status(
    facility_id: int,
    payload: FacilityStatusUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ModerationOut:
    return admin_service.set_facility_status(
        db=db, admin=current_user, facility_id=facility_id, payload=payload
    )


@router.get("/api/v1/admin/support-tickets", response_model=list[SupportTicketOut])
def list_support_tickets(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[SupportTicketOut]:
    return admin_service.list_support_tickets(db=db, admin=current_user)


@router.patch(
    "/api/v1/admin/support-tickets/{ticket_id}",
    response_model=SupportTicketOut,
)
def update_support_ticket(
    ticket_id: int,
    payload: SupportTicketUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SupportTicketOut:
    return admin_service.update_support_ticket(
        db=db, admin=current_user, ticket_id=ticket_id, payload=payload
    )


@router.get("/api/v1/admin/refund-disputes", response_model=list[AdminRefundDisputeOut])
def list_refund_disputes(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[AdminRefundDisputeOut]:
    return booking_service.list_admin_refund_disputes(db=db, admin=current_user)


@router.post("/api/v1/admin/refund-disputes/{booking_code}/resolve", response_model=AdminRefundDisputeOut)
def resolve_refund_dispute(
    booking_code: str,
    payload: AdminRefundDisputeResolveRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AdminRefundDisputeOut:
    return booking_service.admin_resolve_refund_dispute(
        db=db, admin=current_user, booking_code=booking_code, payload=payload
    )


@router.get("/api/v1/admin/settings", response_model=ReminderSettingsOut)
def get_settings(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ReminderSettingsOut:
    return admin_service.get_reminder_settings(db=db, admin=current_user)


@router.patch("/api/v1/admin/settings", response_model=ReminderSettingsOut)
def update_settings(
    payload: ReminderSettingsUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ReminderSettingsOut:
    return admin_service.update_reminder_settings(db=db, admin=current_user, payload=payload)


class PlatformPaymentSettingsOut(BaseModel):
    cashfree_app_id: str = ""
    cashfree_secret_key: str = ""
    razorpay_platform_key_id: str = ""
    razorpay_platform_key_secret: str = ""
    gateway_env: Literal["sandbox", "prod"] = "sandbox"
    platform_autopay_enabled: bool = True


class PlatformPaymentSettingsUpdate(BaseModel):
    cashfree_app_id: str | None = Field(default=None, max_length=200)
    cashfree_secret_key: str | None = Field(default=None, max_length=500)
    razorpay_platform_key_id: str | None = Field(default=None, max_length=200)
    razorpay_platform_key_secret: str | None = Field(default=None, max_length=500)
    gateway_env: Literal["sandbox", "prod"] | None = None
    platform_autopay_enabled: bool | None = None


@router.get("/api/v1/admin/payment-settings", response_model=PlatformPaymentSettingsOut)
def get_payment_settings(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PlatformPaymentSettingsOut:
    return PlatformPaymentSettingsOut(
        **admin_service.get_platform_payment_settings(db=db, admin=current_user)
    )


@router.patch("/api/v1/admin/payment-settings", response_model=PlatformPaymentSettingsOut)
def update_payment_settings(
    payload: PlatformPaymentSettingsUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PlatformPaymentSettingsOut:
    return PlatformPaymentSettingsOut(
        **admin_service.update_platform_payment_settings(
            db=db,
            admin=current_user,
            data=payload.model_dump(exclude_unset=True),
        )
    )


class PolicySettingsOut(BaseModel):
    subscription_period_days: int = 30
    early_renewal_window_days: int = 10
    autopay_grace_days: int = 3
    autopay_retry_interval_hours: int = 24
    autopay_reminder_days: str = "7,1"
    manual_reminder_days: str = "10,3,1"
    cart_hold_minutes: int = 5
    checkout_hold_minutes: int = 10
    pay_at_venue_no_show_limit: int = 2
    owner_auto_unverify_threshold: int = 2
    owner_auto_unverify_window_days: int = 7
    default_owner_max_venues: int = 3


class PolicySettingsUpdate(BaseModel):
    subscription_period_days: int | None = None
    early_renewal_window_days: int | None = None
    autopay_grace_days: int | None = None
    autopay_retry_interval_hours: int | None = None
    autopay_reminder_days: str | None = None
    manual_reminder_days: str | None = None
    cart_hold_minutes: int | None = None
    checkout_hold_minutes: int | None = None
    pay_at_venue_no_show_limit: int | None = None
    owner_auto_unverify_threshold: int | None = None
    owner_auto_unverify_window_days: int | None = None
    default_owner_max_venues: int | None = None


@router.get("/api/v1/admin/policy-settings", response_model=PolicySettingsOut)
def get_policy_settings(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PolicySettingsOut:
    return PolicySettingsOut(**admin_service.get_policy_settings(db=db, admin=current_user))


@router.patch("/api/v1/admin/policy-settings", response_model=PolicySettingsOut)
def update_policy_settings(
    payload: PolicySettingsUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PolicySettingsOut:
    return PolicySettingsOut(
        **admin_service.update_policy_settings(
            db=db,
            admin=current_user,
            data=payload.model_dump(exclude_unset=True),
        )
    )


class VenuePolicyOverridesOut(BaseModel):
    venue_id: int
    override_cart_hold_minutes: int | None = None
    override_checkout_hold_minutes: int | None = None
    override_no_show_limit: int | None = None
    override_auto_unverify_threshold: int | None = None
    override_auto_unverify_window_days: int | None = None
    cart_hold_minutes: int
    checkout_hold_minutes: int
    pay_at_venue_no_show_limit: int
    owner_auto_unverify_threshold: int
    owner_auto_unverify_window_days: int


class VenuePolicyOverridesUpdate(BaseModel):
    override_cart_hold_minutes: int | None = None
    override_checkout_hold_minutes: int | None = None
    override_no_show_limit: int | None = None
    override_auto_unverify_threshold: int | None = None
    override_auto_unverify_window_days: int | None = None


@router.get(
    "/api/v1/admin/venues/{venue_id}/policy-overrides",
    response_model=VenuePolicyOverridesOut,
)
def get_venue_policy_overrides(
    venue_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> VenuePolicyOverridesOut:
    return VenuePolicyOverridesOut(
        **admin_service.get_venue_policy_overrides(db=db, admin=current_user, venue_id=venue_id)
    )


@router.patch(
    "/api/v1/admin/venues/{venue_id}/policy-overrides",
    response_model=VenuePolicyOverridesOut,
)
def update_venue_policy_overrides(
    venue_id: int,
    payload: VenuePolicyOverridesUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> VenuePolicyOverridesOut:
    return VenuePolicyOverridesOut(
        **admin_service.set_venue_policy_overrides(
            db=db,
            admin=current_user,
            venue_id=venue_id,
            data=payload.model_dump(exclude_unset=True),
        )
    )


@router.post("/api/v1/admin/audit-logs/{log_id}/revert")
def revert_audit_log(
    log_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    return admin_service.revert_audit_log(db=db, admin=current_user, log_id=log_id)
