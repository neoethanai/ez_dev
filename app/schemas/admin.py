from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.schemas.subscription import SubscriptionOut

AdminOverviewStatus = Literal["all", "active", "pending_payment", "suspended"]


class OwnerStatusUpdate(BaseModel):
    is_active: bool
    reason: str = Field(min_length=1, max_length=300)


class VenueStatusUpdate(BaseModel):
    is_paid_active: bool
    reason: str = Field(min_length=1, max_length=300)
    is_verified: bool | None = None


class FacilityStatusUpdate(BaseModel):
    is_active: bool
    reason: str = Field(min_length=1, max_length=300)


class ModerationOut(BaseModel):
    target_type: str
    target_id: int
    action: str
    reason: str
    is_active: bool
    is_paid_active: bool
    upcoming_confirmed_bookings_count: int
    message: str


class AdminAuditLogOut(BaseModel):
    id: int
    admin_id: int
    target_type: str
    target_id: int
    action: str
    reason: str
    created_at: datetime
    before_state: dict[str, Any] | None = None
    after_state: dict[str, Any] | None = None
    revertable: bool = False


class AdminVenueOut(BaseModel):
    id: int
    name: str
    venue_code: str
    city: str | None = None
    owner_id: int
    owner_name: str | None
    is_paid_active: bool
    is_verified: bool = False
    allow_manual_upi: bool = False
    suspension_reason: str | None
    facility_count: int
    # One-glance verification details supplied by the owner in /owner.
    about_text: str | None = None
    google_maps_url: str | None = None
    gstin: str | None = None
    business_reg_no: str | None = None
    payout_ready: bool = False


class AdminOwnerOut(BaseModel):
    id: int
    phone: str
    full_name: str | None
    is_active: bool
    venue_count: int
    max_venues: int = 3
    venues: list[AdminVenueOut] = Field(default_factory=list)
    plan_code: str = "STANDARD"
    trial_ends_at: datetime | None = None
    subscription: SubscriptionOut | None = None


class OwnerMaxVenuesUpdate(BaseModel):
    max_venues: int = Field(ge=1, le=100)


class AdminKpisOut(BaseModel):
    venues: int = 0
    today_bookings: int = 0
    open_refund_disputes: int = 0
    monthly_saas_mrr_paise: int = 0


class AdminOverviewOut(BaseModel):
    owners: list[AdminOwnerOut] = Field(default_factory=list)
    venues: list[AdminVenueOut] = Field(default_factory=list)
    recent_actions: list[AdminAuditLogOut] = Field(default_factory=list)
    kpis: AdminKpisOut = Field(default_factory=AdminKpisOut)
    total_matching_owners: int = 0
    page: int = 1
    page_size: int = 20
    total_pages: int = 1


class ReminderSettingsOut(BaseModel):
    reminder_lead_minutes: int = 180
    reminder_template_name: str = "booking_reminder_3h"


class ReminderSettingsUpdate(BaseModel):
    reminder_lead_minutes: int | None = Field(default=None, ge=0)
    reminder_template_name: str | None = Field(default=None, min_length=1, max_length=100)
