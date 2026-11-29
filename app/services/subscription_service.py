from datetime import timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.user import User, utc_now
from app.models.venue import Facility, PlatformPricingPlan, Venue
from app.schemas.subscription import (
    PlanCode,
    SoloDowngradeOut,
    SoloPlanOut,
    SubscriptionOut,
)

STANDARD_PLAN_CODE = "STANDARD"
SOLO_PLAN_CODE = "SOLO"
SOLO_PRICE_PAISE = 69_900  # ₹699/month, stored in paise.
DEFAULT_TRIAL_DAYS = 30
SOLO_MAX_VENUES = 1
SOLO_MAX_FACILITIES_PER_VENUE = 1
SOLO_SWITCH_BLOCKED_DETAIL = (
    "Cannot switch to Solo Plan while more than 1 active venue or facility exists. "
    "Disable extra facilities first."
)


def _require_admin(admin: User) -> None:
    if admin.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only admins can manage owner subscriptions",
        )


def solo_plan() -> SoloPlanOut:
    return SoloPlanOut(
        price_paise=SOLO_PRICE_PAISE,
        max_venues=SOLO_MAX_VENUES,
        max_facilities_per_venue=SOLO_MAX_FACILITIES_PER_VENUE,
        trial_days=DEFAULT_TRIAL_DAYS,
    )


def _get_owner(db: Session, owner_id: int) -> User:
    owner = db.execute(
        select(User).where(User.id == owner_id, User.role == "owner")
    ).scalars().first()
    if owner is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Owner not found")
    return owner


def solo_downgrade_counts(db: Session, owner: User) -> tuple[int, int]:
    """Count the owner's active venues and active facilities.

    ``Venue.is_paid_active`` is this project's venue-level active flag (there is
    no separate Venue.is_active column); facilities use ``Facility.is_active``.
    """
    active_venues = int(
        db.scalar(
            select(func.count(Venue.id)).where(
                Venue.owner_id == owner.id,
                Venue.is_paid_active.is_(True),
            )
        )
        or 0
    )
    active_facilities = int(
        db.scalar(
            select(func.count(Facility.id))
            .join(Venue, Facility.venue_id == Venue.id)
            .where(
                Venue.owner_id == owner.id,
                Facility.is_active.is_(True),
            )
        )
        or 0
    )
    return active_venues, active_facilities


def assert_can_switch_to_solo(db: Session, owner: User) -> None:
    """Block a Solo Plan downgrade while extra venues/facilities are active."""
    active_venues, active_facilities = solo_downgrade_counts(db, owner)
    if (
        active_venues > SOLO_MAX_VENUES
        or active_facilities > SOLO_MAX_FACILITIES_PER_VENUE
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=SOLO_SWITCH_BLOCKED_DETAIL,
        )


def solo_downgrade_status(db: Session, admin: User, owner_id: int) -> SoloDowngradeOut:
    """Expose the same downgrade check to the admin dashboard."""
    _require_admin(admin)
    owner = _get_owner(db, owner_id)
    active_venues, active_facilities = solo_downgrade_counts(db, owner)
    can_switch = (
        active_venues <= SOLO_MAX_VENUES
        and active_facilities <= SOLO_MAX_FACILITIES_PER_VENUE
    )
    return SoloDowngradeOut(
        owner_id=owner.id,
        active_venues=active_venues,
        active_facilities=active_facilities,
        can_switch=can_switch,
        message="Solo Plan switch available" if can_switch else SOLO_SWITCH_BLOCKED_DETAIL,
    )


def effective_plan_code(db: Session, owner: User) -> str:
    """Return the active plan, reverting expired trials to the standard plan."""
    ends_at = getattr(owner, "trial_ends_at", None)
    if (
        ends_at is not None
        and getattr(owner, "plan_code", STANDARD_PLAN_CODE) == SOLO_PLAN_CODE
    ):
        normalized = ends_at if ends_at.tzinfo is not None else ends_at.replace(tzinfo=timezone.utc)
        if normalized <= utc_now():
            owner.plan_code = STANDARD_PLAN_CODE
            owner.trial_ends_at = None
            db.add(owner)
            db.commit()
    return getattr(owner, "plan_code", STANDARD_PLAN_CODE) or STANDARD_PLAN_CODE


def subscription_out(
    db: Session, owner: User, message: str = "Subscription details"
) -> SubscriptionOut:
    plan_code = effective_plan_code(db, owner)
    is_solo = plan_code == SOLO_PLAN_CODE
    ends_at = getattr(owner, "trial_ends_at", None)
    return SubscriptionOut(
        owner_id=owner.id,
        plan_code=plan_code,
        effective_plan="Solo Plan" if is_solo else "Standard Plan",
        price_paise=SOLO_PRICE_PAISE if is_solo else 0,
        max_venues=SOLO_MAX_VENUES if is_solo else 0,
        max_facilities_per_venue=SOLO_MAX_FACILITIES_PER_VENUE if is_solo else 0,
        trial_days=DEFAULT_TRIAL_DAYS if ends_at is not None else None,
        trial_ends_at=ends_at,
        message=message,
    )


def grant_trial(
    db: Session, admin: User, owner_id: int, days: int = DEFAULT_TRIAL_DAYS
) -> SubscriptionOut:
    """Grant a Solo Plan trial (30 days by default) to one owner."""
    _require_admin(admin)
    if days < 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Trial days must be at least 1",
        )
    owner = _get_owner(db, owner_id)
    assert_can_switch_to_solo(db, owner)
    owner.plan_code = SOLO_PLAN_CODE
    owner.trial_ends_at = utc_now() + timedelta(days=days)
    db.add(owner)
    db.commit()
    db.refresh(owner)
    return subscription_out(db, owner, f"{days}-day Solo Plan trial granted")


def assign_plan(
    db: Session, admin: User, owner_id: int, plan_code: PlanCode
) -> SubscriptionOut:
    """Switch an owner between the Solo Plan and the standard multi-facility plan."""
    _require_admin(admin)
    owner = _get_owner(db, owner_id)
    if plan_code == SOLO_PLAN_CODE:
        assert_can_switch_to_solo(db, owner)
    owner.plan_code = plan_code
    owner.trial_ends_at = None
    db.add(owner)
    db.commit()
    db.refresh(owner)
    label = "Solo Plan assigned" if plan_code == SOLO_PLAN_CODE else "Standard Plan assigned"
    return subscription_out(db, owner, label)


def assert_can_add_venue(db: Session, owner: User) -> None:
    """Block a second venue while the owner is on the one-venue Solo Plan."""
    if effective_plan_code(db, owner) != SOLO_PLAN_CODE:
        return
    venue_count = int(
        db.scalar(select(func.count(Venue.id)).where(Venue.owner_id == owner.id)) or 0
    )
    if venue_count >= SOLO_MAX_VENUES:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="Solo Plan includes 1 venue. Switch to the Standard Plan to add more venues.",
        )


def assert_can_add_facility(db: Session, owner: User, venue_id: int) -> None:
    """Block extra facilities while the owner is on the one-facility Solo Plan."""
    if effective_plan_code(db, owner) != SOLO_PLAN_CODE:
        return
    used = int(
        db.scalar(select(func.count(Facility.id)).where(Facility.venue_id == venue_id)) or 0
    )
    if used >= SOLO_MAX_FACILITIES_PER_VENUE:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="Solo Plan includes 1 facility. Switch to the Standard Plan to add more facilities.",
        )


def monthly_saas_mrr_paise(db: Session, plan: PlatformPricingPlan) -> int:
    """Monthly recurring revenue at current rates, including Solo Plan subscriptions."""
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
        if effective_plan_code(db, owner) == SOLO_PLAN_CODE:
            total += SOLO_PRICE_PAISE
        else:
            total += plan.first_venue_paise + (paid_venues - 1) * plan.additional_venue_paise
    return total
