from datetime import datetime

from pydantic import BaseModel


class SubscriptionOut(BaseModel):
    """Owner subscription snapshot (pay-per-venue with a Super-Admin venue cap)."""

    owner_id: int
    plan_code: str
    effective_plan: str
    price_paise: int
    max_venues: int
    max_facilities_per_venue: int
    trial_days: int | None = None
    trial_ends_at: datetime | None = None
    message: str
