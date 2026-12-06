from datetime import timezone

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.user import User, utc_now
from app.models.venue import PlatformPricingPlan, Venue
from app.schemas.subscription import SubscriptionOut

STANDARD_PLAN_CODE = "STANDARD"


def _require_admin(admin: User) -> None:
    if admin.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only admins can manage owner subscriptions",
        )


def _get_owner(db: Session, owner_id: int) -> User:
    owner = db.execute(
        select(User).where(User.id == owner_id, User.role == "owner")
    ).scalars().first()
    if owner is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Owner not found")
    return owner


def owner_max_venues(owner: User) -> int:
    """Return the owner's venue cap (defaults to 3, never below 1)."""
    return max(1, int(getattr(owner, "max_venues", 3) or 3))


def effective_plan_code(db: Session, owner: User) -> str:
    """Return the active plan code, clearing any expired trial."""
    ends_at = getattr(owner, "trial_ends_at", None)
    if ends_at is not None:
        normalized = ends_at if ends_at.tzinfo is not None else ends_at.replace(tzinfo=timezone.utc)
        if normalized <= utc_now():
            owner.trial_ends_at = None
            db.add(owner)
            db.commit()
    return getattr(owner, "plan_code", STANDARD_PLAN_CODE) or STANDARD_PLAN_CODE


def subscription_out(
    db: Session, owner: User, message: str = "Subscription details"
) -> SubscriptionOut:
    plan_code = effective_plan_code(db, owner)
    ends_at = getattr(owner, "trial_ends_at", None)
    return SubscriptionOut(
        owner_id=owner.id,
        plan_code=plan_code,
        effective_plan="Pay-per-Venue",
        price_paise=0,
        max_venues=owner_max_venues(owner),
        max_facilities_per_venue=0,
        trial_days=None,
        trial_ends_at=ends_at,
        message=message,
    )


def set_owner_max_venues(db: Session, admin: User, owner_id: int, max_venues: int) -> SubscriptionOut:
    """Super-Admin sets the venue cap for one owner (never below their current count)."""
    _require_admin(admin)
    owner = _get_owner(db, owner_id)
    current_count = int(
        db.scalar(select(func.count(Venue.id)).where(Venue.owner_id == owner.id)) or 0
    )
    if max_venues < current_count:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot set the venue limit below the owner's current venue count ({current_count}).",
        )
    owner.max_venues = max_venues
    db.add(owner)
    db.commit()
    db.refresh(owner)
    return subscription_out(db, owner, f"Venue limit set to {max_venues}")


def assert_can_add_venue(db: Session, owner: User) -> None:
    """Enforce the pay-per-venue cap: current venues must stay under max_venues."""
    max_venues = owner_max_venues(owner)
    venue_count = int(
        db.scalar(select(func.count(Venue.id)).where(Venue.owner_id == owner.id)) or 0
    )
    if venue_count >= max_venues:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"Venue limit reached (max {max_venues} venues). "
                "Contact EzziBook to unlock additional locations."
            ),
        )


def monthly_saas_mrr_paise(db: Session, plan: PlatformPricingPlan) -> int:
    """Monthly recurring revenue at the modular pay-per-venue / pay-per-category rates."""
    owners = db.execute(select(User).where(User.role == "owner")).scalars().all()
    total = 0
    for owner in owners:
        paid_venues = int(
            db.scalar(
                select(func.count(Venue.id)).where(
                    Venue.owner_id == owner.id, Venue.is_paid_active.is_(True)
                )
            )
            or 0
        )
        if not paid_venues:
            continue
        extra_categories = _owner_extra_categories(db, owner)
        total += (
            int(plan.first_venue_price)
            + (paid_venues - 1) * int(plan.additional_venue_price)
            + extra_categories * int(plan.additional_category_price)
        )
    return total


def _owner_extra_categories(db: Session, owner: User) -> int:
    """Categories beyond the one included with each active venue."""
    from app.models.venue import Facility

    rows = db.execute(
        select(Venue.id, Facility.category)
        .join(Facility, Facility.venue_id == Venue.id)
        .where(
            Venue.owner_id == owner.id,
            Venue.is_paid_active.is_(True),
            Facility.is_active.is_(True),
        )
    ).all()
    categories_by_venue: dict[int, set[str]] = {}
    for venue_id, category in rows:
        key = (category or "").strip().casefold()
        categories_by_venue.setdefault(venue_id, set())
        if key:
            categories_by_venue[venue_id].add(key)
    extra = 0
    for keys in categories_by_venue.values():
        extra += max(len(keys) - 1, 0)
    return extra
