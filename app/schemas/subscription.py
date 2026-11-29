from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

PlanCode = Literal["SOLO", "STANDARD"]


class SoloPlanOut(BaseModel):
    """The fixed-price Solo Plan offered alongside the standard per-venue plans."""

    code: Literal["SOLO"] = "SOLO"
    price_paise: int
    max_venues: int
    max_facilities_per_venue: int
    trial_days: int


class TrialGrantRequest(BaseModel):
    days: int = Field(default=30, ge=1, le=365)


class PlanAssignRequest(BaseModel):
    plan_code: PlanCode


class SoloDowngradeOut(BaseModel):
    """Admin-side result of the strict Solo Plan eligibility check."""

    owner_id: int
    active_venues: int
    active_facilities: int
    can_switch: bool
    message: str


class SubscriptionOut(BaseModel):
    owner_id: int
    plan_code: str
    effective_plan: str
    price_paise: int
    max_venues: int
    max_facilities_per_venue: int
    trial_days: int | None = None
    trial_ends_at: datetime | None = None
    message: str
