from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.subscription import SoloPlanOut


class PricingPlanOut(BaseModel):
    id: int
    first_venue_paise: int
    first_venue_included_facilities: int
    additional_venue_paise: int
    additional_venue_included_facilities: int
    extra_facility_paise: int
    effective_from: datetime
    notice_message: str | None = None
    is_active: bool


class PricingPlanCreate(BaseModel):
    effective_mode: Literal["immediate", "scheduled"]
    effective_from: datetime | None = None
    notice_message: str | None = Field(default=None, max_length=300)
    first_venue_paise: int = Field(default=150000, gt=0)
    first_venue_included_facilities: int = Field(default=3, ge=0)
    additional_venue_paise: int = Field(default=100000, gt=0)
    additional_venue_included_facilities: int = Field(default=2, ge=0)
    extra_facility_paise: int = Field(default=50000, gt=0)


class PublicPricingOut(BaseModel):
    """Anonymous-safe view of the live platform price and published notice."""

    extra_facility_paise: int
    # Explicit alias used by the owner UI and integrations for the category unlock fee.
    extra_facility_fee_paise: int
    first_venue_paise: int
    additional_venue_paise: int
    effective_from: datetime
    notice_message: str | None = None


class PricingOverviewOut(BaseModel):
    current_plan: PricingPlanOut
    upcoming_plan: PricingPlanOut | None = None
    solo_plan: SoloPlanOut | None = None


class PricingMutationOut(PricingOverviewOut):
    plan: PricingPlanOut
    notified_owners: int
    message: str


class VenueQuotaOut(BaseModel):
    id: int
    name: str
    venue_code: str
    is_paid_active: bool
    facility_count: int
    included_facilities_quota: int
    paid_extra_facilities: int
    total_allowed: int
    remaining_slots: int


class OwnerPricingInfoOut(PricingOverviewOut):
    notice_banner: str | None = None
    paid_venue_count: int
    pending_venue_count: int
    venues: list[VenueQuotaOut]
