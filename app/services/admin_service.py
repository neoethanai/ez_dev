from collections import defaultdict
from datetime import datetime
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
from app.models.venue import AdminAuditLog, Facility, PlatformPricingPlan, SupportTicket, Venue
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


def create_pricing_plan(
    db: Session,
    admin: User,
    payload: PricingPlanCreate,
) -> PricingMutationOut:
    """Publish an immediate or scheduled plan and notify every registered owner."""
    _require_admin(admin)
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


def _record_admin_action(
    db: Session,
    admin: User,
    target_type: str,
    target_id: int,
    action: str,
    reason: str,
) -> AdminAuditLog:
    entry = AdminAuditLog(
        admin_id=admin.id,
        target_type=target_type,
        target_id=target_id,
        action=action,
        reason=reason,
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

    owner.is_active = payload.is_active
    db.add(owner)
    if not payload.is_active:
        venues = db.execute(select(Venue).where(Venue.owner_id == owner.id)).scalars().all()
        for venue in venues:
            venue.is_paid_active = False
            venue.suspension_reason = payload.reason
            db.add(venue)

    action = "restore" if payload.is_active else "suspend"
    upcoming = _upcoming_confirmed_bookings_count(db, owner_id=owner.id)
    _record_admin_action(db, admin, "owner", owner.id, action, payload.reason)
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

    venue.is_paid_active = payload.is_paid_active
    venue.suspension_reason = None if payload.is_paid_active else payload.reason
    if payload.is_verified is not None:
        venue.is_verified = payload.is_verified
    elif payload.is_paid_active and getattr(venue, "registration_number", None):
        # Restoring a venue with a submitted registration number is Super-Admin approval.
        venue.is_verified = True
    db.add(venue)

    action = "restore" if payload.is_paid_active else "suspend"
    upcoming = _upcoming_confirmed_bookings_count(db, venue_id=venue.id)
    _record_admin_action(db, admin, "venue", venue.id, action, payload.reason)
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

    venue.is_verified = True
    venue.verification_attempts = 0
    db.add(venue)
    _record_admin_action(db, admin, "venue", venue.id, "verify", "Documents checked by admin")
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
    _record_admin_action(db, admin, "venue", venue.id, "unverify", "Verification revoked by admin")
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

    facility.is_active = payload.is_active
    db.add(facility)

    action = "restore" if payload.is_active else "suspend"
    upcoming = _upcoming_confirmed_bookings_count(db, facility_id=facility.id)
    _record_admin_action(db, admin, "facility", facility.id, action, payload.reason)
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
            max_venues=subscription_service.owner_max_venues(owner),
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
