import logging
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models.platform_setting import PlatformSetting
from app.models.user import User, utc_now
from app.models.venue import PaymentTransaction, PlatformPricingPlan, Venue
from app.schemas.subscription import (
    OwnerInvoiceHistoryItem,
    OwnerSubscriptionStatusOut,
    SubscriptionConsentIn,
    SubscriptionOut,
    SubscriptionPaymentOut,
    SubscriptionPaymentVerifyIn,
)
from app.services import invoice_service, pricing_service, whatsapp_service

logger = logging.getLogger(__name__)

STANDARD_PLAN_CODE = "STANDARD"
SUBSCRIPTION_RENEWAL_PURPOSE = "subscription_renewal"
SUBSCRIPTION_PERIOD_DAYS = 30
REMINDER_STAGE_ORDER = {"10d": 1, "3d": 2, "1d": 3}
DEFAULT_REMINDER_TEMPLATE = "subscription_renewal_reminder"
DEFAULT_AUTOPAY_TEMPLATE = "subscription_autopay_predebit_notice"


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


# ---------------------------------------------------------------------------
# Billing cycle, AutoPay consent and renewal payments
# ---------------------------------------------------------------------------


def _as_utc(value: datetime | None) -> datetime | None:
    """Treat naive DB timestamps as UTC so comparisons never raise."""
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def subscription_period_end(owner: User) -> datetime | None:
    """Current paid-period end, falling back to the legacy trial expiry."""
    return _as_utc(getattr(owner, "subscription_ends_at", None)) or _as_utc(
        getattr(owner, "trial_ends_at", None)
    )


def _days_remaining(period_end: datetime | None) -> int | None:
    if period_end is None:
        return None
    seconds = (period_end - utc_now()).total_seconds()
    return max(0, -(-int(seconds) // 86400)) if seconds > 0 else 0


def _subscription_status_label(period_end: datetime | None, days: int | None) -> str:
    """Human-readable cycle state used by the Billing & GST card."""
    if period_end is None:
        return "Not Started"
    if days is None:
        return "Active"
    if days <= 0:
        return "Expired"
    if days <= 10:
        return "Expiring Soon"
    return "Active"


def _first_venue(db: Session, owner: User) -> Venue | None:
    return db.execute(
        select(Venue).where(Venue.owner_id == owner.id).order_by(Venue.id.asc())
    ).scalars().first()


def owner_monthly_amount_paise(db: Session, owner: User) -> int:
    """Live modular total (venues + extra categories) for this owner."""
    return int(pricing_service.get_owner_pricing_info(db, owner).monthly_total_paise)


def subscription_status(db: Session, owner: User) -> OwnerSubscriptionStatusOut:
    snapshot = pricing_service.get_pricing_snapshot(db)
    plan = snapshot.current
    upcoming = snapshot.upcoming
    period_end = subscription_period_end(owner)
    days = _days_remaining(period_end)
    accepted = getattr(owner, "accepted_pricing_plan_id", None)
    return OwnerSubscriptionStatusOut(
        plan_name="Pay-per-Venue",
        plan_id=plan.id,
        amount_due_paise=owner_monthly_amount_paise(db, owner),
        period_end=period_end,
        days_remaining=days,
        status=_subscription_status_label(period_end, days),
        # Prorated venue/category add-ons are not billed separately yet; the
        # field lets the UI keep Pay Now available when one is pending later.
        addon_due_paise=0,
        gstin=(getattr(owner, "gstin", None) or None),
        accepted_pricing_plan_id=accepted,
        needs_pricing_consent=accepted is None or int(accepted) != int(plan.id),
        autopay_enabled=bool(getattr(owner, "autopay_enabled", False)),
        upcoming_plan=pricing_service.to_plan_out(upcoming) if upcoming is not None else None,
        upcoming_notice=pricing_service.build_pricing_notice(upcoming) if upcoming is not None else None,
        last_reminder_stage=getattr(owner, "last_reminder_stage", None),
        last_reminder_sent_at=_as_utc(getattr(owner, "last_reminder_sent_at", None)),
    )


def accept_pricing_consent(
    db: Session, owner: User, payload: SubscriptionConsentIn
) -> OwnerSubscriptionStatusOut:
    """Record the plan snapshot the owner accepted (and optionally AutoPay)."""
    plan = pricing_service.get_current_pricing(db)
    if payload.accepted_pricing_plan_id is not None:
        if int(payload.accepted_pricing_plan_id) != int(plan.id):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The platform plan changed. Review the new price and accept it again.",
            )
        owner.accepted_pricing_plan_id = plan.id
    if payload.autopay_enabled is not None:
        owner.autopay_enabled = bool(payload.autopay_enabled)
    if payload.gstin is not None:
        owner.gstin = payload.gstin.strip().upper() or None
    db.add(owner)
    db.commit()
    db.refresh(owner)
    return subscription_status(db, owner)


def _require_pricing_consent(db: Session, owner: User) -> PlatformPricingPlan:
    plan = pricing_service.get_current_pricing(db)
    accepted = getattr(owner, "accepted_pricing_plan_id", None)
    if accepted is None or int(accepted) != int(plan.id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Please review and accept the current plan price before paying.",
        )
    return plan


def initiate_subscription_payment(db: Session, owner: User) -> SubscriptionPaymentOut:
    """Create one renewal transaction at the live plan price."""
    plan = _require_pricing_consent(db, owner)
    amount_paise = owner_monthly_amount_paise(db, owner)
    if amount_paise <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="There are no active venues to renew yet.",
        )
    current = subscription_status(db, owner)
    if (
        current.status == "Active"
        and (current.days_remaining or 0) > 10
        and not current.addon_due_paise
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This billing cycle is already paid. Pay Now reopens 10 days "
                "before the renewal date."
            ),
        )
    payment = PaymentTransaction(
        user_id=owner.id,
        venue_id=None,
        purpose=SUBSCRIPTION_RENEWAL_PURPOSE,
        gateway_order_id=f"sub_{uuid.uuid4().hex[:20]}",
        amount_paise=amount_paise,
        plan_id=plan.id,
        status="created",
    )
    db.add(payment)
    db.commit()
    db.refresh(payment)
    return SubscriptionPaymentOut(
        gateway_order_id=payment.gateway_order_id,
        amount_paise=int(payment.amount_paise),
        status=payment.status,
        plan_id=payment.plan_id,
        period_end=subscription_period_end(owner),
    )


def _find_renewal_payment(
    db: Session, owner: User, gateway_order_id: str, *, lock: bool = False
) -> PaymentTransaction | None:
    query = select(PaymentTransaction).where(
        PaymentTransaction.gateway_order_id == gateway_order_id,
        PaymentTransaction.user_id == owner.id,
        PaymentTransaction.purpose == SUBSCRIPTION_RENEWAL_PURPOSE,
    )
    if lock:
        query = query.with_for_update()
    return db.execute(query).scalars().first()


def record_subscription_payment_failure(
    db: Session,
    owner: User,
    gateway_order_id: str,
    reason: str | None,
) -> SubscriptionPaymentOut:
    """Persist a failed renewal instead of silently dropping the attempt."""
    payment = _find_renewal_payment(db, owner, gateway_order_id, lock=True)
    if payment is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Subscription renewal order not found",
        )
    if payment.status == "paid":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This renewal is already paid.",
        )
    payment.status = "failed"
    payment.failure_reason = (reason or "Payment failed")[:300]
    db.add(payment)
    db.commit()
    return SubscriptionPaymentOut(
        gateway_order_id=payment.gateway_order_id,
        amount_paise=int(payment.amount_paise),
        status=payment.status,
        plan_id=payment.plan_id,
        period_end=subscription_period_end(owner),
    )


def verify_subscription_payment(
    db: Session, owner: User, payload: SubscriptionPaymentVerifyIn
) -> SubscriptionPaymentOut:
    """Verify a renewal; a failed result is stored with its reason."""
    wanted_status = (payload.status or "paid").strip().lower()
    if wanted_status in {"failed", "failure", "cancelled", "canceled", "error"}:
        return record_subscription_payment_failure(
            db, owner, payload.gateway_order_id, payload.failure_reason
        )

    payment = _find_renewal_payment(db, owner, payload.gateway_order_id, lock=True)
    if payment is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Subscription renewal order not found",
        )
    if payment.status == "failed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This renewal attempt failed. Start a fresh payment.",
        )
    if payment.status == "paid":
        return SubscriptionPaymentOut(
            gateway_order_id=payment.gateway_order_id,
            amount_paise=int(payment.amount_paise),
            status=payment.status,
            plan_id=payment.plan_id,
            period_end=subscription_period_end(owner),
        )

    payment.status = "paid"
    payment.gateway_payment_id = payload.gateway_payment_id or f"pay_{uuid.uuid4().hex[:12]}"
    base = subscription_period_end(owner)
    now = utc_now()
    if base is None or base < now:
        base = now
    owner.subscription_ends_at = base + timedelta(days=SUBSCRIPTION_PERIOD_DAYS)
    # A new cycle starts clean so T-10d / T-3d / T-1d can fire again.
    owner.last_reminder_stage = None
    owner.last_reminder_sent_at = None
    owner.last_reminder_period_end = None

    venue = _first_venue(db, owner)
    owner_gstin = (getattr(owner, "gstin", None) or "").strip().upper()
    venue_gstin = (
        (getattr(venue, "gstin", None) or "").strip().upper() if venue else ""
    )
    gstin = owner_gstin or venue_gstin or None
    invoice_service.issue_invoice(
        db,
        recipient_legal_name=(owner.full_name or "").strip() or owner.phone,
        purpose="SUBSCRIPTION_RENEWAL",
        amount_paise=int(payment.amount_paise),
        venue=venue,
        user_id=owner.id if venue is None else None,
        recipient_gstin=gstin,
        recipient_state_code=gstin[:2] if gstin else None,
        recipient_address=venue.address if venue is not None else None,
        description="Pay-per-Venue subscription renewal",
        payment_id=payment.id,
        gst_inclusive=True,
    )
    db.add(payment)
    db.add(owner)
    db.commit()
    db.refresh(owner)
    return SubscriptionPaymentOut(
        gateway_order_id=payment.gateway_order_id,
        amount_paise=int(payment.amount_paise),
        status=payment.status,
        plan_id=payment.plan_id,
        period_end=subscription_period_end(owner),
    )


def _failure_payment_mode(payment: PaymentTransaction) -> str:
    """Failed renewals still record which payment channel was attempted."""
    if (payment.manual_utr or "").strip():
        return "Manual UPI"
    if (payment.gateway_payment_id or "").strip():
        return "Online Gateway"
    return "Gateway Order"


def owner_invoice_history(db: Session, owner: User) -> list[OwnerInvoiceHistoryItem]:
    """Paid GST invoices plus failed renewal attempts, newest first."""
    from app.models.platform_invoice import PlatformInvoice

    invoices = db.execute(
        select(PlatformInvoice)
        .where(PlatformInvoice.user_id == owner.id)
        .order_by(PlatformInvoice.invoice_date.desc(), PlatformInvoice.id.desc())
    ).scalars().all()
    failed = db.execute(
        select(PaymentTransaction)
        .where(
            PaymentTransaction.user_id == owner.id,
            PaymentTransaction.purpose == SUBSCRIPTION_RENEWAL_PURPOSE,
            PaymentTransaction.status == "failed",
        )
        .order_by(PaymentTransaction.id.desc())
    ).scalars().all()

    rows: list[OwnerInvoiceHistoryItem] = [
        OwnerInvoiceHistoryItem(
            kind="invoice",
            reference=invoice.invoice_number,
            invoice_date=invoice.invoice_date,
            plan=invoice.description,
            amount_paise=int(invoice.total_paise),
            taxable_value_paise=int(invoice.taxable_value_paise),
            cgst_amount_paise=int(invoice.cgst_amount_paise),
            sgst_amount_paise=int(invoice.sgst_amount_paise),
            igst_amount_paise=int(invoice.igst_amount_paise),
            status="PAID",
            invoice_id=invoice.id,
            payment_mode=invoice.payment_mode,
            transaction_id=invoice.transaction_id,
        )
        for invoice in invoices
    ]
    rows.extend(
        OwnerInvoiceHistoryItem(
            kind="payment",
            reference=payment.gateway_order_id,
            invoice_date=(_as_utc(payment.created_at) or utc_now()).date(),
            plan="Subscription renewal",
            amount_paise=int(payment.amount_paise),
            status="FAILED",
            payment_mode=_failure_payment_mode(payment),
            transaction_id=payment.manual_utr or payment.gateway_payment_id or payment.gateway_order_id,
            failure_reason=payment.failure_reason or "Payment failed",
        )
        for payment in failed
    )
    rows.sort(key=lambda row: (row.invoice_date, row.reference), reverse=True)
    return rows


# ---------------------------------------------------------------------------
# WhatsApp Utility renewal reminders (T-10d / T-3d / T-1d)
# ---------------------------------------------------------------------------


def _setting(db: Session, key: str, default: str) -> str:
    row = db.execute(
        select(PlatformSetting).where(PlatformSetting.key == key)
    ).scalars().first()
    return row.value if row is not None else default


def _reminder_stage(days: int | None) -> str | None:
    if days is None:
        return None
    if days <= 1:
        return "1d"
    if days <= 3:
        return "3d"
    if days <= 10:
        return "10d"
    return None


def _rupees(paise: int) -> str:
    return f"₹{paise // 100}"


def process_subscription_reminders(db: Session) -> int:
    """Send each reminder stage at most once per billing cycle.

    Utility templates only: venue name, plan name, expiry date, amount due and
    the Pay Now link. AutoPay owners get an RBI pre-debit notice at T-1d.
    """
    owners = db.execute(
        select(User).where(
            User.role == "owner",
            User.is_active.is_(True),
            or_(User.subscription_ends_at.is_not(None), User.trial_ends_at.is_not(None)),
        )
    ).scalars().all()
    renewal_template = _setting(db, "subscription_reminder_template", DEFAULT_REMINDER_TEMPLATE)
    autopay_template = _setting(db, "subscription_autopay_template", DEFAULT_AUTOPAY_TEMPLATE)
    pay_link = whatsapp_service.public_base_url().rstrip("/") + "/owner?tab=billing&pay=1"

    sent = 0
    for owner in owners:
        period_end = subscription_period_end(owner)
        if period_end is None or period_end <= utc_now():
            continue
        days = _days_remaining(period_end)
        stage = _reminder_stage(days)
        if stage is None:
            continue

        last_stage = getattr(owner, "last_reminder_stage", None)
        last_period = _as_utc(getattr(owner, "last_reminder_period_end", None))
        same_cycle = last_period is not None and last_period == period_end
        if (
            same_cycle
            and last_stage in REMINDER_STAGE_ORDER
            and REMINDER_STAGE_ORDER[last_stage] >= REMINDER_STAGE_ORDER[stage]
        ):
            continue

        venue = _first_venue(db, owner)
        venue_name = venue.name if venue is not None else "your venue"
        expiry_label = period_end.astimezone(timezone(timedelta(hours=5, minutes=30))).strftime(
            "%d %b %Y"
        )
        amount_paise = owner_monthly_amount_paise(db, owner)
        autopay = bool(getattr(owner, "autopay_enabled", False))
        if autopay and stage == "1d":
            template_name = autopay_template
            last_parameter = f"AutoPay mandate will be debited on {expiry_label}."
        else:
            template_name = renewal_template
            last_parameter = pay_link
        parameters = [
            venue_name,
            "Pay-per-Venue",
            expiry_label,
            _rupees(amount_paise),
            last_parameter,
        ]

        try:
            result = whatsapp_service.send_whatsapp_utility_template(
                phone=owner.phone,
                template_name=template_name,
                parameters=parameters,
            )
        except Exception:
            logger.exception("Subscription reminder failed for owner %s", owner.id)
            continue

        result_status = str(result.get("status", "")).lower() if isinstance(result, dict) else ""
        if result_status == "error":
            logger.warning(
                "Subscription reminder rejected for owner %s (%s)",
                owner.id,
                result.get("error"),
            )
            continue

        owner.last_reminder_stage = stage
        owner.last_reminder_sent_at = utc_now()
        owner.last_reminder_period_end = period_end
        db.add(owner)
        sent += 1

    db.commit()
    return sent
