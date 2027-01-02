import json
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import HTTPException, status
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import normalize_phone
from app.models.booking import Booking, RefundDispute
from app.models.platform_setting import PlatformSetting
from app.models.slot import Slot
from app.models.user import User, utc_now
from app.models.venue import (
    AdminAuditLog,
    Facility,
    PaymentTransaction,
    PlatformPricingPlan,
    SupportTicket,
    Venue,
)
from app.schemas.admin import (
    AdminAuditLogOut,
    AdminKpisOut,
    AdminOverviewOut,
    AdminOverviewStatus,
    AdminOwnerOut,
    AdminVenueOut,
    FacilityStatusUpdate,
    ModerationOut,
    OwnerStatusUpdate,
    ReminderSettingsOut,
    ReminderSettingsUpdate,
    VenueStatusUpdate,
)
from app.schemas.venue import SupportTicketOut, SupportTicketUpdate
from app.schemas.pricing import PricingMutationOut, PricingOverviewOut, PricingPlanCreate
from app.services import subscription_service, whatsapp_service
from app.services.pricing_service import (
    build_pricing_notice,
    get_pricing_snapshot,
    normalise_to_utc,
    to_plan_out,
)


def _require_admin(
    admin: User, detail: str = "Only admins can manage platform pricing"
) -> None:
    if admin.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )


def seed_admin_user(db: Session) -> None:
    """Give the configured ADMIN_PHONE the admin role on every startup."""
    if not settings.ADMIN_PHONE:
        return

    admin_phone = normalize_phone(settings.ADMIN_PHONE)
    admin = db.execute(
        select(User).where(User.phone == admin_phone)
    ).scalars().first()
    if admin is None:
        db.add(User(phone=admin_phone, role="admin", is_verified=True))
    else:
        admin.role = "admin"
        admin.is_verified = True
        db.add(admin)
    db.commit()


def get_pricing_overview(db: Session, admin: User) -> PricingOverviewOut:
    _require_admin(admin)
    snapshot = get_pricing_snapshot(db)
    return PricingOverviewOut(
        current_plan=to_plan_out(snapshot.current),
        upcoming_plan=to_plan_out(snapshot.upcoming) if snapshot.upcoming is not None else None,
    )


def _pricing_state(db: Session) -> dict[str, Any]:
    """Snapshot active/upcoming plans (no secrets) for the audit trail."""
    snapshot = get_pricing_snapshot(db)
    current = to_plan_out(snapshot.current) if snapshot.current is not None else None
    upcoming = to_plan_out(snapshot.upcoming) if snapshot.upcoming is not None else None
    return {
        "current": current.model_dump(mode="json") if current is not None else None,
        "upcoming": upcoming.model_dump(mode="json") if upcoming is not None else None,
    }


def create_pricing_plan(
    db: Session,
    admin: User,
    payload: PricingPlanCreate,
) -> PricingMutationOut:
    """Publish an immediate or scheduled plan and notify every registered owner."""
    _require_admin(admin)
    before_state = _pricing_state(db)
    now = utc_now()
    active_plans = db.execute(
        select(PlatformPricingPlan).where(PlatformPricingPlan.is_active.is_(True))
    ).scalars().all()

    if payload.effective_mode == "immediate":
        effective_from = now
        for old_plan in active_plans:
            old_plan.is_active = False
            db.add(old_plan)
    else:
        if payload.effective_from is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="effective_from is required for a scheduled plan",
            )
        effective_from = normalise_to_utc(payload.effective_from)
        if effective_from <= now:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Scheduled pricing must have a future effective_from",
            )
        # Only one future plan should be visible to owners at a time.
        for old_plan in active_plans:
            if normalise_to_utc(old_plan.effective_from) > now:
                old_plan.is_active = False
                db.add(old_plan)

    plan = PlatformPricingPlan(
        **payload.model_dump(exclude={"effective_mode", "effective_from", "notice_message"}),
        effective_from=effective_from,
        notice_message=payload.notice_message,
        is_active=True,
    )
    db.add(plan)
    db.commit()
    db.refresh(plan)
    _record_admin_action(
        db,
        admin,
        "platform",
        0,
        "pricing",
        "Pricing plan published",
        before_state=before_state,
        after_state=_pricing_state(db),
    )
    db.commit()

    message = build_pricing_notice(plan)
    owners = db.execute(
        select(User).where(User.role == "owner", User.is_active.is_(True))
    ).scalars().all()
    for owner in owners:
        whatsapp_service.send_whatsapp_text(phone=owner.phone, text=message)

    snapshot = get_pricing_snapshot(db)
    return PricingMutationOut(
        current_plan=to_plan_out(snapshot.current),
        upcoming_plan=to_plan_out(snapshot.upcoming) if snapshot.upcoming is not None else None,
        plan=to_plan_out(plan),
        notified_owners=len(owners),
        message="Pricing plan published and owners notified",
    )


def _upcoming_confirmed_bookings_count(
    db: Session,
    *,
    owner_id: int | None = None,
    venue_id: int | None = None,
    facility_id: int | None = None,
) -> int:
    """Count confirmed bookings whose slot has not started yet."""
    now = datetime.now()
    stmt = (
        select(func.count(Booking.id))
        .join(Slot, Slot.id == Booking.slot_id)
        .where(
            Booking.status == "confirmed",
            or_(
                Slot.slot_date > now.date(),
                and_(Slot.slot_date == now.date(), Slot.start_time > now.time()),
            ),
        )
    )
    if owner_id is not None:
        stmt = stmt.join(Venue, Venue.id == Booking.venue_id).where(Venue.owner_id == owner_id)
    elif venue_id is not None:
        stmt = stmt.where(Booking.venue_id == venue_id)
    elif facility_id is not None:
        stmt = stmt.where(Booking.facility_id == facility_id)
    return int(db.execute(stmt).scalar_one())


def _platform_kpis(db: Session) -> AdminKpisOut:
    """Top-line platform numbers used by the super-admin dashboard."""
    today_ist = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    booking_date = func.coalesce(Booking.slot_date, Slot.slot_date)
    return AdminKpisOut(
        venues=int(db.scalar(select(func.count(Venue.id))) or 0),
        today_bookings=int(
            db.scalar(
                select(func.count(Booking.id))
                .join(Slot, Booking.slot_id == Slot.id)
                .where(booking_date == today_ist)
            )
            or 0
        ),
        open_refund_disputes=int(
            db.scalar(
                select(func.count(RefundDispute.id)).where(
                    RefundDispute.status.in_(("PENDING", "DISPUTED"))
                )
            )
            or 0
        ),
        monthly_saas_mrr_paise=subscription_service.monthly_saas_mrr_paise(
            db, get_pricing_snapshot(db).current
        ),
    )


def _json_dump(value: Any) -> str | None:
    """Serialize a snapshot dict to a stable JSON string (or None)."""
    if value is None:
        return None
    return json.dumps(value, default=str, sort_keys=True)


def _parse_state(raw: str | None) -> dict[str, Any] | None:
    """Decode a stored before/after JSON snapshot for display and revert."""
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


_REVERTIBLE_ACTIONS: set[tuple[str, str]] = {
    ("platform", "policy_settings"),
    ("venue", "policy_overrides"),
    ("venue", "verify"),
    ("venue", "unverify"),
    ("owner", "suspend"),
    ("owner", "restore"),
    ("venue", "suspend"),
    ("venue", "restore"),
    ("facility", "suspend"),
    ("facility", "restore"),
}


def is_revertable(target_type: str, action: str) -> bool:
    """Whether a stored ``before_state`` can be safely re-applied by the SA."""
    return (target_type, action) in _REVERTIBLE_ACTIONS


def _record_admin_action(
    db: Session,
    admin: User,
    target_type: str,
    target_id: int,
    action: str,
    reason: str,
    before_state: dict[str, Any] | None = None,
    after_state: dict[str, Any] | None = None,
) -> AdminAuditLog:
    entry = AdminAuditLog(
        admin_id=admin.id,
        target_type=target_type,
        target_id=target_id,
        action=action,
        reason=reason,
        before_state=_json_dump(before_state),
        after_state=_json_dump(after_state),
    )
    db.add(entry)
    return entry


def set_owner_status(
    db: Session,
    admin: User,
    owner_id: int,
    payload: OwnerStatusUpdate,
) -> ModerationOut:
    """Suspend or restore an owner; suspending also pauses all of their venues."""
    _require_admin(admin, "Only admins can manage account status")
    owner = db.execute(
        select(User).where(User.id == owner_id, User.role == "owner")
    ).scalars().first()
    if owner is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Owner not found")

    owner_venues = db.execute(
        select(Venue).where(Venue.owner_id == owner.id)
    ).scalars().all()

    def _owner_state() -> dict[str, Any]:
        return {
            "is_active": bool(owner.is_active),
            "venues": [
                {
                    "id": venue.id,
                    "is_paid_active": bool(venue.is_paid_active),
                    "suspension_reason": venue.suspension_reason,
                }
                for venue in owner_venues
            ],
        }

    before_state = _owner_state()
    owner.is_active = payload.is_active
    db.add(owner)
    if not payload.is_active:
        for venue in owner_venues:
            venue.is_paid_active = False
            venue.suspension_reason = payload.reason
            db.add(venue)
    after_state = _owner_state()

    action = "restore" if payload.is_active else "suspend"
    upcoming = _upcoming_confirmed_bookings_count(db, owner_id=owner.id)
    _record_admin_action(
        db, admin, "owner", owner.id, action, payload.reason,
        before_state=before_state, after_state=after_state,
    )
    db.commit()
    return ModerationOut(
        target_type="owner",
        target_id=owner.id,
        action=action,
        reason=payload.reason,
        is_active=payload.is_active,
        is_paid_active=payload.is_active,
        upcoming_confirmed_bookings_count=upcoming,
        message="Owner restored" if payload.is_active else "Owner suspended",
    )


def set_venue_status(
    db: Session,
    admin: User,
    venue_id: int,
    payload: VenueStatusUpdate,
) -> ModerationOut:
    """Pause or restore one venue without changing its owner account."""
    _require_admin(admin, "Only admins can manage venue status")
    venue = db.get(Venue, venue_id)
    if venue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found")

    if payload.is_paid_active and not venue.is_paid_active and not venue.suspension_reason:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Venue is pending payment and cannot be restored without a completed payment",
        )

    before_state = {
        "is_paid_active": bool(venue.is_paid_active),
        "is_verified": bool(venue.is_verified),
        "suspension_reason": venue.suspension_reason,
    }
    venue.is_paid_active = payload.is_paid_active
    venue.suspension_reason = None if payload.is_paid_active else payload.reason
    if payload.is_verified is not None:
        venue.is_verified = payload.is_verified
    elif payload.is_paid_active and getattr(venue, "registration_number", None):
        # Restoring a venue with a submitted registration number is Super-Admin approval.
        venue.is_verified = True
    db.add(venue)
    after_state = {
        "is_paid_active": bool(venue.is_paid_active),
        "is_verified": bool(venue.is_verified),
        "suspension_reason": venue.suspension_reason,
    }

    action = "restore" if payload.is_paid_active else "suspend"
    upcoming = _upcoming_confirmed_bookings_count(db, venue_id=venue.id)
    _record_admin_action(
        db, admin, "venue", venue.id, action, payload.reason,
        before_state=before_state, after_state=after_state,
    )
    db.commit()
    return ModerationOut(
        target_type="venue",
        target_id=venue.id,
        action=action,
        reason=payload.reason,
        is_active=payload.is_paid_active,
        is_paid_active=payload.is_paid_active,
        upcoming_confirmed_bookings_count=upcoming,
        message="Venue restored" if payload.is_paid_active else "Venue suspended",
    )


def verify_venue(db: Session, admin: User, venue_id: int) -> ModerationOut:
    """One-click super-admin verify: confirm identity and reset the attempt counter."""
    _require_admin(admin, "Only admins can manage venue verification")
    venue = db.get(Venue, venue_id)
    if venue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found")

    was_verified = bool(venue.is_verified)
    before_state = {
        "is_verified": was_verified,
        "verification_attempts": getattr(venue, "verification_attempts", None),
    }
    venue.is_verified = True
    venue.verification_attempts = 0
    db.add(venue)
    if not was_verified and venue.owner_id is not None:
        pending_payments = db.execute(
            select(PaymentTransaction).where(
                PaymentTransaction.user_id == venue.owner_id,
                PaymentTransaction.status == "paid_pending_qc",
            )
        ).scalars().all()
        if pending_payments:
            owner = db.get(User, venue.owner_id)
            if owner is not None:
                for payment in pending_payments:
                    payment.status = "paid"
                    db.add(payment)
                owner.subscription_ends_at = utc_now() + timedelta(
                    days=subscription_service.subscription_period_days(db)
                )
                owner.last_reminder_stage = None
                owner.last_reminder_sent_at = None
                owner.last_reminder_period_end = None
                owner.autopay_enabled = True
                db.add(owner)
    _record_admin_action(
        db, admin, "venue", venue.id, "verify", "Documents checked by admin",
        before_state=before_state,
        after_state={"is_verified": True, "verification_attempts": 0},
    )
    db.commit()
    return ModerationOut(
        target_type="venue",
        target_id=venue.id,
        action="verify",
        reason="Documents checked by admin",
        is_active=venue.is_paid_active,
        is_paid_active=venue.is_paid_active,
        upcoming_confirmed_bookings_count=0,
        message="Venue verified",
    )


def unverify_venue(db: Session, admin: User, venue_id: int) -> ModerationOut:
    """One-click super-admin freeze: pause online payments (Pay at Venue only)."""
    _require_admin(admin, "Only admins can manage venue verification")
    venue = db.get(Venue, venue_id)
    if venue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found")

    venue.is_verified = False
    db.add(venue)
    _record_admin_action(
        db, admin, "venue", venue.id, "unverify", "Verification revoked by admin",
        before_state={"is_verified": True, "verification_attempts": getattr(venue, "verification_attempts", None)},
        after_state={"is_verified": False, "verification_attempts": getattr(venue, "verification_attempts", None)},
    )
    db.commit()
    return ModerationOut(
        target_type="venue",
        target_id=venue.id,
        action="unverify",
        reason="Verification revoked by admin",
        is_active=venue.is_paid_active,
        is_paid_active=venue.is_paid_active,
        upcoming_confirmed_bookings_count=0,
        message="Venue frozen / unverified",
    )


def toggle_manual_upi(db: Session, admin: User, venue_id: int) -> ModerationOut:
    """Flip the admin-only switch that unlocks direct UPI / manual UTR checkout."""
    _require_admin(admin, "Only admins can manage manual UPI")
    venue = db.get(Venue, venue_id)
    if venue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found")

    enabled = not bool(getattr(venue, "allow_manual_upi", False))
    venue.allow_manual_upi = enabled
    db.add(venue)
    reason = "Manual UPI enabled by admin" if enabled else "Manual UPI disabled by admin"
    _record_admin_action(
        db, admin, "venue", venue.id, "allow_manual_upi" if enabled else "deny_manual_upi", reason
    )
    db.commit()
    return ModerationOut(
        target_type="venue",
        target_id=venue.id,
        action="allow_manual_upi" if enabled else "deny_manual_upi",
        reason=reason,
        is_active=venue.is_paid_active,
        is_paid_active=venue.is_paid_active,
        upcoming_confirmed_bookings_count=0,
        message=reason,
    )


def set_facility_status(
    db: Session,
    admin: User,
    facility_id: int,
    payload: FacilityStatusUpdate,
) -> ModerationOut:
    """Disable or enable one facility."""
    _require_admin(admin, "Only admins can manage facility status")
    facility = db.get(Facility, facility_id)
    if facility is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Facility not found")

    before_state = {"is_active": bool(facility.is_active)}
    facility.is_active = payload.is_active
    db.add(facility)

    action = "restore" if payload.is_active else "suspend"
    upcoming = _upcoming_confirmed_bookings_count(db, facility_id=facility.id)
    _record_admin_action(
        db, admin, "facility", facility.id, action, payload.reason,
        before_state=before_state,
        after_state={"is_active": bool(payload.is_active)},
    )
    db.commit()
    return ModerationOut(
        target_type="facility",
        target_id=facility.id,
        action=action,
        reason=payload.reason,
        is_active=payload.is_active,
        is_paid_active=payload.is_active,
        upcoming_confirmed_bookings_count=upcoming,
        message="Facility restored" if payload.is_active else "Facility suspended",
    )


def _like_pattern(term: str) -> str:
    """Escape LIKE wildcards so user search text is treated literally."""
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def get_moderation_overview(
    db: Session,
    admin: User,
    *,
    q: str | None = None,
    status: AdminOverviewStatus = "all",
    page: int = 1,
    page_size: int = 20,
) -> AdminOverviewOut:
    """Return grouped, searchable, filtered and paginated owners for the admin console."""
    _require_admin(admin, "Only admins can view moderation controls")

    current_page = max(1, page)
    effective_page_size = min(max(1, page_size), 100)

    stmt = select(User).where(User.role == "owner")

    term = (q or "").strip().lower()
    if term:
        pattern = _like_pattern(term)
        matching_venue = select(Venue.id).where(
            Venue.owner_id == User.id,
            or_(
                func.lower(Venue.name).like(pattern, escape="\\"),
                func.lower(Venue.venue_code).like(pattern, escape="\\"),
                func.lower(Venue.city).like(pattern, escape="\\"),
            ),
        ).exists()
        stmt = stmt.where(
            or_(
                func.lower(func.coalesce(User.full_name, "")).like(pattern, escape="\\"),
                func.lower(User.phone).like(pattern, escape="\\"),
                matching_venue,
            )
        )

    suspended_venue = select(Venue.id).where(
        Venue.owner_id == User.id,
        Venue.is_paid_active.is_(False),
        Venue.suspension_reason.is_not(None),
        func.trim(Venue.suspension_reason) != "",
    ).exists()
    pending_venue = select(Venue.id).where(
        Venue.owner_id == User.id,
        Venue.is_paid_active.is_(False),
        or_(Venue.suspension_reason.is_(None), func.trim(Venue.suspension_reason) == ""),
    ).exists()
    if status == "active":
        stmt = stmt.where(User.is_active.is_(True), ~pending_venue, ~suspended_venue)
    elif status == "pending_payment":
        stmt = stmt.where(User.is_active.is_(True), pending_venue, ~suspended_venue)
    elif status == "suspended":
        stmt = stmt.where(or_(User.is_active.is_(False), suspended_venue))

    total_matching_owners = int(
        db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    )
    owners = db.execute(
        stmt.order_by(User.id)
        .offset((current_page - 1) * effective_page_size)
        .limit(effective_page_size)
    ).scalars().all()

    owner_ids = [owner.id for owner in owners]
    venues_by_owner: dict[int, list[AdminVenueOut]] = defaultdict(list)
    if owner_ids:
        venue_stmt = select(Venue).where(Venue.owner_id.in_(owner_ids))
        if status == "pending_payment":
            venue_stmt = venue_stmt.where(
                Venue.is_paid_active.is_(False),
                or_(Venue.suspension_reason.is_(None), func.trim(Venue.suspension_reason) == ""),
            )
        elif status == "suspended":
            venue_stmt = venue_stmt.where(
                Venue.is_paid_active.is_(False),
                Venue.suspension_reason.is_not(None),
                func.trim(Venue.suspension_reason) != "",
            )
        page_venues = db.execute(venue_stmt.order_by(Venue.id)).scalars().all()
        venue_ids = [venue.id for venue in page_venues]
        facility_counts: dict[int, int] = {}
        if venue_ids:
            facility_counts = {
                int(venue_id): int(count)
                for venue_id, count in db.execute(
                    select(Facility.venue_id, func.count(Facility.id))
                    .where(Facility.venue_id.in_(venue_ids))
                    .group_by(Facility.venue_id)
                ).all()
            }
        owner_names = {owner.id: owner.full_name or owner.phone for owner in owners}
        for venue in page_venues:
            venues_by_owner[venue.owner_id].append(
                AdminVenueOut(
                    id=venue.id,
                    name=venue.name,
                    venue_code=venue.venue_code,
                    city=getattr(venue, "city", None),
                    owner_id=venue.owner_id,
                    owner_name=owner_names.get(venue.owner_id),
                    is_paid_active=venue.is_paid_active,
                    is_verified=bool(getattr(venue, "is_verified", False)),
                    allow_manual_upi=bool(getattr(venue, "allow_manual_upi", False)),
                    suspension_reason=venue.suspension_reason,
                    facility_count=int(facility_counts.get(venue.id, 0)),
                    about_text=getattr(venue, "about_text", None),
                    google_maps_url=getattr(venue, "google_maps_url", None),
                    gstin=getattr(venue, "gstin", None),
                    business_reg_no=getattr(venue, "business_reg_no", None),
                    payout_ready=bool(
                        (getattr(venue, "upi_id", None) or "").strip()
                        or (getattr(venue, "razorpay_key_id", None) or "").strip()
                        or (
                            (getattr(venue, "gateway_merchant_id", None) or "").strip()
                            and (getattr(venue, "gateway_secret_key", None) or "").strip()
                        )
                    ),
                )
            )

    owner_results = [
        AdminOwnerOut(
            id=owner.id,
            phone=owner.phone,
            full_name=owner.full_name,
            is_active=owner.is_active,
            venue_count=len(venues_by_owner[owner.id]),
            max_venues=subscription_service.owner_max_venues(db, owner),
            venues=venues_by_owner[owner.id],
            plan_code=subscription_service.effective_plan_code(db, owner),
            trial_ends_at=getattr(owner, "trial_ends_at", None),
            subscription=subscription_service.subscription_out(db, owner),
        )
        for owner in owners
    ]

    logs = db.execute(
        select(AdminAuditLog)
        .order_by(AdminAuditLog.created_at.desc(), AdminAuditLog.id.desc())
        .limit(10)
    ).scalars().all()
    return AdminOverviewOut(
        owners=owner_results,
        # Flat list retained for existing integrations; it mirrors the current page.
        venues=[venue for owner in owner_results for venue in owner.venues],
        kpis=_platform_kpis(db),
        recent_actions=[
            AdminAuditLogOut(
                id=log.id,
                admin_id=log.admin_id,
                target_type=log.target_type,
                target_id=log.target_id,
                action=log.action,
                reason=log.reason,
                created_at=log.created_at,
                before_state=_parse_state(log.before_state),
                after_state=_parse_state(log.after_state),
                revertable=is_revertable(log.target_type, log.action),
            )
            for log in logs
        ],
        total_matching_owners=total_matching_owners,
        page=current_page,
        page_size=effective_page_size,
        total_pages=max(1, (total_matching_owners + effective_page_size - 1) // effective_page_size),
    )


def _admin_ticket_out(
    ticket: SupportTicket, venue: Venue | None, owner: User | None
) -> SupportTicketOut:
    return SupportTicketOut(
        id=ticket.id,
        venue_id=ticket.venue_id,
        owner_id=ticket.owner_id,
        subject=ticket.subject,
        message=ticket.message,
        status=ticket.status,
        admin_reply=ticket.admin_reply,
        created_at=ticket.created_at,
        venue_name=venue.name if venue is not None else None,
        owner_name=(owner.full_name or owner.phone) if owner is not None else None,
    )


def list_support_tickets(db: Session, admin: User) -> list[SupportTicketOut]:
    """Super-Admin-only private inbox for owner-raised platform issues."""
    _require_admin(admin, "Only admins can review owner support issues")
    rows = db.execute(
        select(SupportTicket, Venue, User)
        .join(Venue, Venue.id == SupportTicket.venue_id)
        .join(User, User.id == SupportTicket.owner_id)
        .order_by(
            SupportTicket.status.asc(),
            SupportTicket.created_at.desc(),
            SupportTicket.id.desc(),
        )
    ).all()
    return [_admin_ticket_out(ticket, venue, owner) for ticket, venue, owner in rows]


def update_support_ticket(
    db: Session, admin: User, ticket_id: int, payload: SupportTicketUpdate
) -> SupportTicketOut:
    """Reply and/or resolve an owner grievance without leaving the admin portal."""
    _require_admin(admin, "Only admins can answer owner support issues")
    data = payload.model_dump(exclude_unset=True)
    if not data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide a status or admin_reply",
        )
    ticket = db.get(SupportTicket, ticket_id)
    if ticket is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Support ticket not found",
        )
    for field, value in data.items():
        if field == "admin_reply" and isinstance(value, str):
            value = value.strip() or None
        setattr(ticket, field, value)
    db.add(ticket)
    db.commit()
    db.refresh(ticket)
    venue = db.get(Venue, ticket.venue_id)
    owner = db.get(User, ticket.owner_id)
    return _admin_ticket_out(ticket, venue, owner)


def get_platform_setting(db: Session, key: str, default: str) -> str:
    """Read one Super-Admin editable platform setting, falling back to ``default``."""
    row = db.execute(
        select(PlatformSetting).where(PlatformSetting.key == key)
    ).scalars().first()
    return row.value if row is not None else default


def set_platform_setting(db: Session, key: str, value: str) -> None:
    """Upsert one Super-Admin editable platform setting."""
    row = db.execute(
        select(PlatformSetting).where(PlatformSetting.key == key)
    ).scalars().first()
    if row is None:
        db.add(PlatformSetting(key=key, value=value))
    else:
        row.value = value
        db.add(row)
    db.commit()


def get_reminder_settings(db: Session, admin: User) -> ReminderSettingsOut:
    """Return the WhatsApp reminder lead time and template name."""
    _require_admin(admin, "Only admins can view platform settings")
    return ReminderSettingsOut(
        reminder_lead_minutes=int(get_platform_setting(db, "reminder_lead_minutes", "180") or "180"),
        reminder_template_name=get_platform_setting(
            db, "reminder_template_name", "booking_reminder_3h"
        ),
    )


def update_reminder_settings(
    db: Session, admin: User, payload: ReminderSettingsUpdate
) -> ReminderSettingsOut:
    """Update the WhatsApp reminder lead time and/or template name."""
    _require_admin(admin, "Only admins can update platform settings")
    data = payload.model_dump(exclude_unset=True)
    if "reminder_lead_minutes" in data:
        set_platform_setting(db, "reminder_lead_minutes", str(data["reminder_lead_minutes"]))
    if "reminder_template_name" in data:
        name = (data["reminder_template_name"] or "").strip()
        if not name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Template name cannot be empty",
            )
        set_platform_setting(db, "reminder_template_name", name)
    return get_reminder_settings(db, admin)


PAYMENT_SECRET_MASK = "********"


def _is_masked_or_blank_secret(value: str) -> bool:
    cleaned = value.strip()
    return not cleaned or cleaned == PAYMENT_SECRET_MASK or set(cleaned) <= {"*", "•"}


def _effective_platform_gateway(db: Session) -> str:
    """Best-effort active platform gateway identity for change detection."""
    explicit = (get_platform_setting(db, "active_platform_gateway", "") or "").strip().lower()
    if explicit in {"cashfree", "razorpay", "phonepe"}:
        return explicit
    cf_id = (get_platform_setting(db, "cashfree_app_id", "") or "").strip()
    cf_secret = (get_platform_setting(db, "cashfree_secret_key", "") or "").strip()
    rz_id = (get_platform_setting(db, "razorpay_platform_key_id", "") or "").strip()
    rz_secret = (get_platform_setting(db, "razorpay_platform_key_secret", "") or "").strip()
    if cf_id and cf_secret:
        return "cashfree"
    if rz_id and rz_secret:
        return "razorpay"
    return "none"


def get_platform_payment_settings(db: Session, admin: User) -> dict[str, Any]:
    """Return SA payment gateway settings with secret values masked."""
    _require_admin(admin, "Only admins can view platform payment settings")
    cashfree_secret = get_platform_setting(db, "cashfree_secret_key", "") or ""
    razorpay_secret = (
        get_platform_setting(db, "razorpay_platform_key_secret", "") or ""
    )
    gateway_env = (
        get_platform_setting(db, "gateway_env", "sandbox") or "sandbox"
    ).strip().lower()
    if gateway_env not in ("sandbox", "prod"):
        gateway_env = "sandbox"
    autopay_raw = (
        get_platform_setting(db, "platform_autopay_enabled", "true") or "true"
    ).strip().lower()
    return {
        "cashfree_app_id": get_platform_setting(db, "cashfree_app_id", "") or "",
        "cashfree_secret_key": PAYMENT_SECRET_MASK if cashfree_secret else "",
        "razorpay_platform_key_id": get_platform_setting(db, "razorpay_platform_key_id", "")
        or "",
        "razorpay_platform_key_secret": (
            PAYMENT_SECRET_MASK if razorpay_secret else ""
        ),
        "gateway_env": gateway_env,
        "platform_autopay_enabled": autopay_raw not in ("false", "0", "no", "off"),
        "active_platform_gateway": _effective_platform_gateway(db),
    }


def update_platform_payment_settings(
    db: Session, admin: User, data: dict[str, Any]
) -> dict[str, Any]:
    """Persist SA payment gateway settings, keeping masked/blank secrets."""
    _require_admin(admin, "Only admins can update platform payment settings")
    before_state = get_platform_payment_settings(db, admin)
    previous_gateway = _effective_platform_gateway(db)
    for key in ("cashfree_app_id", "razorpay_platform_key_id"):
        if key in data and data[key] is not None:
            set_platform_setting(db, key, str(data[key]).strip())
    for key in ("cashfree_secret_key", "razorpay_platform_key_secret"):
        if key in data and data[key] is not None:
            value = str(data[key]).strip()
            if not _is_masked_or_blank_secret(value):
                set_platform_setting(db, key, value)
    if "gateway_env" in data and data["gateway_env"] is not None:
        gateway_env = str(data["gateway_env"]).strip().lower()
        if gateway_env not in ("sandbox", "prod"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="gateway_env must be 'sandbox' or 'prod'",
            )
        set_platform_setting(db, "gateway_env", gateway_env)
    if "platform_autopay_enabled" in data and data["platform_autopay_enabled"] is not None:
        enabled = bool(data["platform_autopay_enabled"])
        set_platform_setting(db, "platform_autopay_enabled", "true" if enabled else "false")
    if "active_platform_gateway" in data and data["active_platform_gateway"] is not None:
        gw = str(data["active_platform_gateway"]).strip().lower()
        if gw and gw not in {"cashfree", "razorpay", "phonepe", "none"}:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid active_platform_gateway")
        if gw:
            set_platform_setting(db, "active_platform_gateway", gw)

    new_gateway = _effective_platform_gateway(db)
    gateway_changed = previous_gateway != new_gateway and new_gateway != "none"
    if gateway_changed:
        # Gateway switched (e.g. Cashfree -> Razorpay/PhonePe): reset active owner AutoPay
        # mandates from the previous gateway so no debit runs on the old rail. Keep the
        # current paid cycle active until expiry; owners must re-authorize on the new gateway.
        owners = db.execute(
            select(User).where(
                User.role == "owner",
                User.is_active.is_(True),
                or_(
                    User.autopay_enabled.is_(True),
                    User.cashfree_mandate_status.in_(["active", "ACTIVE", "PENDING", "pending"]),
                ),
            )
        ).scalars().all()
        for owner in owners:
            owner.autopay_enabled = False
            owner.cashfree_mandate_status = "reconsent_required"
            owner.autopay_grace_ends_at = None
            db.add(owner)

    _record_admin_action(
        db, admin, "platform", 0, "payment_settings",
        "Platform payment settings updated" + (f"; gateway switched {previous_gateway}->{new_gateway}, autopay mandates reset for re-consent" if gateway_changed else ""),
        before_state=before_state,
        after_state={**get_platform_payment_settings(db, admin), "autopay_mandates_reset": gateway_changed, "previous_gateway": previous_gateway, "new_gateway": new_gateway},
    )
    db.commit()
    return get_platform_payment_settings(db, admin)


# ---------------------------------------------------------------------------
# SA-configurable platform rules & thresholds (platform_settings) + per-venue
# booking/trust overrides.
# ---------------------------------------------------------------------------


def _clamp_int(value: int, lo: int, hi: int) -> int:
    return min(max(int(value), lo), hi)


_POLICY_INT_FIELDS: dict[str, tuple[str, int, int, int]] = {
    # field -> (platform key, default, min, max)
    "subscription_period_days": ("subscription_period_days", 30, 7, 90),
    "early_renewal_window_days": ("early_renewal_window_days", 10, 1, 28),
    "autopay_grace_days": ("autopay_grace_days", 3, 0, 14),
    "autopay_retry_interval_hours": ("autopay_retry_interval_hours", 24, 1, 72),
    "cart_hold_minutes": ("cart_hold_minutes", 5, 1, 60),
    "checkout_hold_minutes": ("checkout_hold_minutes", 10, 1, 60),
    "pay_at_venue_no_show_limit": ("pay_at_venue_no_show_limit", 2, 1, 20),
    "owner_auto_unverify_threshold": ("owner_auto_unverify_threshold", 2, 1, 20),
    "owner_auto_unverify_window_days": ("owner_auto_unverify_window_days", 7, 1, 90),
    "default_owner_max_venues": ("default_owner_max_venues", 3, 1, 100),
}

_POLICY_CSV_FIELDS: dict[str, tuple[str, str]] = {
    "autopay_reminder_days": ("autopay_reminder_days", "7,1"),
    "manual_reminder_days": ("manual_reminder_days", "10,3,1"),
}


def _normalise_csv_setting(value: str) -> str:
    parts: list[str] = []
    for part in (value or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            parts.append(str(_clamp_int(int(part), 0, 30)))
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Each CSV entry must be an integer (got '{part}')",
            )
    if not parts:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="CSV setting must contain at least one integer",
        )
    return ",".join(parts)


def get_policy_settings(db: Session, admin: User) -> dict[str, Any]:
    """Return every SA-configurable platform rule & threshold with defaults."""
    _require_admin(admin, "Only admins can view platform policy settings")
    out: dict[str, Any] = {}
    for field, (key, default, lo, hi) in _POLICY_INT_FIELDS.items():
        try:
            raw = int(get_platform_setting(db, key, str(default)) or default)
        except (TypeError, ValueError):
            raw = default
        out[field] = _clamp_int(raw, lo, hi)
    for field, (key, default) in _POLICY_CSV_FIELDS.items():
        out[field] = get_platform_setting(db, key, default) or default
    return out


def _policy_settings_state(db: Session) -> dict[str, str]:
    """Raw platform-setting values for the audit trail (defaults included)."""
    state: dict[str, str] = {}
    for key, default, _lo, _hi in _POLICY_INT_FIELDS.values():
        state[key] = get_platform_setting(db, key, str(default)) or str(default)
    for key, default in _POLICY_CSV_FIELDS.values():
        state[key] = get_platform_setting(db, key, default) or default
    return state


def update_policy_settings(
    db: Session, admin: User, data: dict[str, Any]
) -> dict[str, Any]:
    """Persist SA policy edits with strict clamping, then return the full view."""
    _require_admin(admin, "Only admins can update platform policy settings")
    before_state = _policy_settings_state(db)
    for field, value in data.items():
        if field in _POLICY_INT_FIELDS:
            key, default, lo, hi = _POLICY_INT_FIELDS[field]
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"{field} must be an integer",
                )
            set_platform_setting(db, key, str(_clamp_int(value, lo, hi)))
        elif field in _POLICY_CSV_FIELDS:
            key, _default = _POLICY_CSV_FIELDS[field]
            if value is None:
                continue
            set_platform_setting(db, key, _normalise_csv_setting(str(value)))
    _record_admin_action(
        db, admin, "platform", 0, "policy_settings",
        "Platform policy settings updated",
        before_state=before_state,
        after_state=_policy_settings_state(db),
    )
    db.commit()
    return get_policy_settings(db, admin)


_OVERRIDE_BOUNDS: dict[str, tuple[int, int]] = {
    "override_cart_hold_minutes": (1, 60),
    "override_checkout_hold_minutes": (1, 60),
    "override_no_show_limit": (1, 20),
    "override_auto_unverify_threshold": (1, 20),
    "override_auto_unverify_window_days": (1, 90),
}

_VENUE_RULE_DEFAULTS: dict[str, tuple[str, int, int, int]] = {
    # resolved rule -> (platform key, default, min, max)
    "cart_hold_minutes": ("cart_hold_minutes", 5, 1, 60),
    "checkout_hold_minutes": ("checkout_hold_minutes", 10, 1, 60),
    "pay_at_venue_no_show_limit": ("pay_at_venue_no_show_limit", 2, 1, 20),
    "owner_auto_unverify_threshold": ("owner_auto_unverify_threshold", 2, 1, 20),
    "owner_auto_unverify_window_days": ("owner_auto_unverify_window_days", 7, 1, 90),
}

_VENUE_RULE_OVERRIDE_ATTRS: dict[str, str] = {
    "cart_hold_minutes": "override_cart_hold_minutes",
    "checkout_hold_minutes": "override_checkout_hold_minutes",
    "pay_at_venue_no_show_limit": "override_no_show_limit",
    "owner_auto_unverify_threshold": "override_auto_unverify_threshold",
    "owner_auto_unverify_window_days": "override_auto_unverify_window_days",
}


def _resolve_venue_rule(db: Session, venue: Venue, rule_key: str) -> int:
    platform_key, default, lo, hi = _VENUE_RULE_DEFAULTS[rule_key]
    override = getattr(venue, _VENUE_RULE_OVERRIDE_ATTRS[rule_key], None)
    if override is not None:
        try:
            return _clamp_int(int(override), lo, hi)
        except (TypeError, ValueError):
            pass
    try:
        raw = int(get_platform_setting(db, platform_key, str(default)) or default)
    except (TypeError, ValueError):
        raw = default
    return _clamp_int(raw, lo, hi)


def _venue_policy_overrides_out(db: Session, venue: Venue) -> dict[str, Any]:
    return {
        "venue_id": venue.id,
        "override_cart_hold_minutes": venue.override_cart_hold_minutes,
        "override_checkout_hold_minutes": venue.override_checkout_hold_minutes,
        "override_no_show_limit": venue.override_no_show_limit,
        "override_auto_unverify_threshold": venue.override_auto_unverify_threshold,
        "override_auto_unverify_window_days": venue.override_auto_unverify_window_days,
        "cart_hold_minutes": _resolve_venue_rule(db, venue, "cart_hold_minutes"),
        "checkout_hold_minutes": _resolve_venue_rule(db, venue, "checkout_hold_minutes"),
        "pay_at_venue_no_show_limit": _resolve_venue_rule(db, venue, "pay_at_venue_no_show_limit"),
        "owner_auto_unverify_threshold": _resolve_venue_rule(db, venue, "owner_auto_unverify_threshold"),
        "owner_auto_unverify_window_days": _resolve_venue_rule(db, venue, "owner_auto_unverify_window_days"),
    }


def get_venue_policy_overrides(db: Session, admin: User, venue_id: int) -> dict[str, Any]:
    """Return one venue's override values and their resolved thresholds."""
    _require_admin(admin, "Only admins can view venue policy overrides")
    venue = db.get(Venue, venue_id)
    if venue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found")
    return _venue_policy_overrides_out(db, venue)


def set_venue_policy_overrides(
    db: Session, admin: User, venue_id: int, data: dict[str, Any]
) -> dict[str, Any]:
    """Set/reset per-venue booking & trust overrides; NULL reverts to platform default."""
    _require_admin(admin, "Only admins can update venue policy overrides")
    venue = db.get(Venue, venue_id)
    if venue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found")
    override_attrs = list(_OVERRIDE_BOUNDS.keys())
    before_state = {attr: getattr(venue, attr) for attr in override_attrs}
    for field, (lo, hi) in _OVERRIDE_BOUNDS.items():
        if field not in data:
            continue
        value = data[field]
        if value is None:
            setattr(venue, field, None)
        else:
            if isinstance(value, bool) or not isinstance(value, int):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"{field} must be an integer or null",
                )
            setattr(venue, field, _clamp_int(value, lo, hi))
    db.add(venue)
    after_state = {attr: getattr(venue, attr) for attr in override_attrs}
    _record_admin_action(
        db, admin, "venue", venue.id, "policy_overrides", "Venue policy overrides updated",
        before_state=before_state, after_state=after_state,
    )
    db.commit()
    db.refresh(venue)
    return _venue_policy_overrides_out(db, venue)


def _apply_revert(db: Session, log: AdminAuditLog, before: dict[str, Any]) -> None:
    """Re-apply a stored ``before_state`` to the targeted row."""
    target_type = log.target_type
    action = log.action

    if target_type == "platform" and action == "policy_settings":
        for key, value in before.items():
            if value is None:
                continue
            set_platform_setting(db, key, str(value))
        return

    if target_type == "venue" and action == "policy_overrides":
        venue = db.get(Venue, log.target_id)
        if venue is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found"
            )
        for attr, value in before.items():
            setattr(venue, attr, value)
        db.add(venue)
        return

    if target_type == "venue" and action in ("verify", "unverify"):
        venue = db.get(Venue, log.target_id)
        if venue is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found"
            )
        venue.is_verified = bool(before.get("is_verified", False))
        if "verification_attempts" in before:
            venue.verification_attempts = before.get("verification_attempts")
        db.add(venue)
        return

    if target_type == "venue" and action in ("suspend", "restore"):
        venue = db.get(Venue, log.target_id)
        if venue is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found"
            )
        venue.is_paid_active = bool(before.get("is_paid_active", False))
        venue.suspension_reason = before.get("suspension_reason")
        if "is_verified" in before:
            venue.is_verified = bool(before.get("is_verified", False))
        db.add(venue)
        return

    if target_type == "owner" and action in ("suspend", "restore"):
        owner = db.get(User, log.target_id)
        if owner is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Owner not found"
            )
        owner.is_active = bool(before.get("is_active", True))
        db.add(owner)
        for item in before.get("venues", []):
            if not isinstance(item, dict):
                continue
            venue = db.get(Venue, item.get("id"))
            if venue is None:
                continue
            venue.is_paid_active = bool(item.get("is_paid_active", True))
            venue.suspension_reason = item.get("suspension_reason")
            db.add(venue)
        return

    if target_type == "facility" and action in ("suspend", "restore"):
        facility = db.get(Facility, log.target_id)
        if facility is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Facility not found"
            )
        facility.is_active = bool(before.get("is_active", True))
        db.add(facility)
        return

    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="This action cannot be reverted",
    )


def revert_audit_log(db: Session, admin: User, log_id: int) -> dict[str, Any]:
    """Roll a reversible SA action back to its recorded ``before_state``."""
    _require_admin(admin, "Only admins can revert admin actions")
    log = db.get(AdminAuditLog, log_id)
    if log is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Audit log entry not found"
        )
    if not is_revertable(log.target_type, log.action):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This action cannot be reverted",
        )
    before = _parse_state(log.before_state)
    if before is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No previous value was recorded for this action",
        )

    _apply_revert(db, log, before)

    _record_admin_action(
        db,
        admin,
        log.target_type,
        log.target_id,
        "revert",
        f"Reverted {log.action} (log #{log.id})",
        before_state=_parse_state(log.after_state),
        after_state=before,
    )
    db.commit()
    return {
        "message": f"Reverted {log.action} (log #{log.id})",
        "audit_log_id": log.id,
    }
