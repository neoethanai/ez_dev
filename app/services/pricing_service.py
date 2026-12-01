import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.user import User, utc_now
from app.models.venue import Facility, PlatformPricingPlan, Venue
from app.schemas.pricing import (
    OwnerPricingInfoOut,
    PricingPlanOut,
    PublicPricingOut,
    VenueQuotaOut,
)
from app.services.subscription_service import solo_plan


@dataclass(frozen=True)
class PricingSnapshot:
    """The plan in force today plus the next scheduled plan, if one exists."""

    current: PlatformPricingPlan
    upcoming: PlatformPricingPlan | None


def to_plan_out(plan: PlatformPricingPlan) -> PricingPlanOut:
    return PricingPlanOut.model_validate(plan, from_attributes=True)


def normalise_to_utc(value: datetime) -> datetime:
    """Treat naive datetimes as UTC so comparisons with DB timestamps stay valid."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_rupees(paise: int) -> str:
    return f"₹{paise // 100}"


def format_effective_from(value: datetime) -> str:
    return normalise_to_utc(value).strftime("%d %b %Y, %H:%M UTC")


def seed_default_pricing_plan(db: Session) -> PlatformPricingPlan:
    """Create the free-tier default plan once; never overwrite admin changes."""
    plans = db.execute(select(PlatformPricingPlan)).scalars().all()
    active = [plan for plan in plans if plan.is_active]
    if active:
        return max(active, key=lambda plan: (plan.effective_from, plan.id))

    plan = PlatformPricingPlan(effective_from=utc_now(), is_active=True)
    db.add(plan)
    db.commit()
    db.refresh(plan)
    return plan


def get_current_pricing(db: Session) -> PlatformPricingPlan:
    """Return the latest active plan whose effective date has already arrived."""
    now = utc_now()
    plan = db.execute(
        select(PlatformPricingPlan)
        .where(
            PlatformPricingPlan.is_active.is_(True),
            PlatformPricingPlan.effective_from <= now,
        )
        .order_by(PlatformPricingPlan.effective_from.desc(), PlatformPricingPlan.id.desc())
    ).scalars().first()
    return plan if plan is not None else seed_default_pricing_plan(db)


def get_upcoming_pricing(db: Session) -> PlatformPricingPlan | None:
    """Return the nearest future active plan so owners can see advance notice."""
    plan = db.execute(
        select(PlatformPricingPlan)
        .where(
            PlatformPricingPlan.is_active.is_(True),
            PlatformPricingPlan.effective_from > utc_now(),
        )
        .order_by(PlatformPricingPlan.effective_from.asc(), PlatformPricingPlan.id.asc())
    ).scalars().first()
    return plan


def get_pricing_snapshot(db: Session) -> PricingSnapshot:
    return PricingSnapshot(current=get_current_pricing(db), upcoming=get_upcoming_pricing(db))


def support_whatsapp_number() -> str | None:
    """Return wa.me digits from config, tolerating a full support URL."""
    raw = (
        settings.WHATSAPP_SUPPORT_NUMBER
        or settings.WHATSAPP_SUPPORT_URL
        or settings.WHATSAPP_BUSINESS_NUMBER
    )
    if not raw:
        return None
    url_match = re.search(r"wa\.me/(\d{8,15})", raw)
    digits = url_match.group(1) if url_match else "".join(char for char in raw if char.isdigit())
    if len(digits) == 10:
        digits = "91" + digits
    elif len(digits) == 11 and digits.startswith("0"):
        digits = "91" + digits[1:]
    return digits or None


def support_whatsapp_url() -> str | None:
    """Return the owner-support wa.me URL for the manual payment fallback."""
    digits = support_whatsapp_number()
    return f"https://wa.me/{digits}" if digits else None


def platform_upi_id(db: Session | None = None) -> str | None:
    """Return the live platform VPA: Super-Admin value first, env value second.

    The gateway-only fallback still hides env VPA when Razorpay keys are configured,
    but an explicit Super-Admin VPA on the active plan always wins.
    """
    if db is not None:
        try:
            configured = (get_current_pricing(db).platform_upi_id or "").strip()
        except Exception:
            configured = ""
        if configured:
            return configured
    if settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET:
        return None
    return settings.PLATFORM_UPI_ID.strip() or None


def rupees_to_paise(value: Decimal | int | str) -> int:
    """Convert a rupee amount to integer paise with half-up rounding."""
    amount = value if isinstance(value, Decimal) else Decimal(str(value))
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def get_public_pricing(db: Session) -> PublicPricingOut:
    """Expose the active plan's prices and the latest Super-Admin notice publicly."""
    snapshot = get_pricing_snapshot(db)
    current = snapshot.current
    candidates = [
        plan
        for plan in (current, snapshot.upcoming)
        if plan is not None and (plan.notice_message or "").strip()
    ]
    latest_notice = (
        max(candidates, key=lambda plan: (plan.created_at, plan.id)) if candidates else None
    )
    return PublicPricingOut(
        extra_facility_paise=current.extra_facility_paise,
        extra_facility_fee_paise=current.extra_facility_paise,
        first_venue_paise=current.first_venue_paise,
        additional_venue_paise=current.additional_venue_paise,
        effective_from=current.effective_from,
        notice_message=latest_notice.notice_message if latest_notice is not None else None,
        whatsapp_support_number=support_whatsapp_number(),
        platform_upi_id=platform_upi_id(db),
        support_whatsapp=support_whatsapp_url(),
        gst_enabled=bool(current.gst_enabled),
        gst_rate_percent=current.gst_rate_percent,
        gst_inclusive=bool(current.gst_inclusive),
        assisted_setup_fee_inr=current.assisted_setup_fee_inr,
        assisted_setup_fee_paise=rupees_to_paise(current.assisted_setup_fee_inr),
    )


def venue_fee_and_quota(plan: PlatformPricingPlan, existing_paid_count: int) -> tuple[int, int]:
    """Return (fee in paise, included facility quota) for the next venue."""
    if existing_paid_count == 0:
        return plan.first_venue_paise, plan.first_venue_included_facilities
    return plan.additional_venue_paise, plan.additional_venue_included_facilities


def build_pricing_notice(plan: PlatformPricingPlan) -> str:
    """Text used for the owner WhatsApp broadcast and the dashboard banner."""
    message = plan.notice_message or "New platform charges take effect."
    charges = (
        f"First venue {format_rupees(plan.first_venue_paise)} "
        f"({plan.first_venue_included_facilities} facilities), "
        f"additional venue {format_rupees(plan.additional_venue_paise)} "
        f"({plan.additional_venue_included_facilities} facilities), "
        f"extra facility {format_rupees(plan.extra_facility_paise)}."
    )
    return f"EzziBook pricing update from {format_effective_from(plan.effective_from)}: {message} {charges}"


def _require_owner(owner: User) -> None:
    if owner.role != "owner":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only owners can view pricing information",
        )


def get_owner_pricing_info(db: Session, owner: User) -> OwnerPricingInfoOut:
    """Current rates, the owner's quota usage, and any upcoming price change."""
    _require_owner(owner)
    snapshot = get_pricing_snapshot(db)

    rows = db.execute(
        select(Venue, func.count(Facility.id))
        .outerjoin(Facility, Facility.venue_id == Venue.id)
        .where(Venue.owner_id == owner.id)
        .group_by(Venue.id)
        .order_by(Venue.id)
    ).all()

    venues: list[VenueQuotaOut] = []
    for row in rows:
        venue: Venue = row[0]
        facility_count = int(row[1])
        total_allowed = venue.included_facilities_quota + venue.paid_extra_facilities
        venues.append(
            VenueQuotaOut(
                id=venue.id,
                name=venue.name,
                venue_code=venue.venue_code,
                is_paid_active=venue.is_paid_active,
                facility_count=facility_count,
                included_facilities_quota=venue.included_facilities_quota,
                paid_extra_facilities=venue.paid_extra_facilities,
                total_allowed=total_allowed,
                remaining_slots=max(total_allowed - facility_count, 0),
            )
        )

    paid_venue_count = sum(1 for venue in venues if venue.is_paid_active)
    return OwnerPricingInfoOut(
        current_plan=to_plan_out(snapshot.current),
        upcoming_plan=to_plan_out(snapshot.upcoming) if snapshot.upcoming is not None else None,
        solo_plan=solo_plan(),
        notice_banner=build_pricing_notice(snapshot.upcoming) if snapshot.upcoming is not None else None,
        paid_venue_count=paid_venue_count,
        pending_venue_count=len(venues) - paid_venue_count,
        venues=venues,
    )
