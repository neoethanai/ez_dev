import hashlib
import hmac
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.config import settings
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
AUTOPAY_GRACE_DAYS = 3
CASHFREE_API_BASE_PROD = "https://api.cashfree.com/pg"
CASHFREE_API_BASE_SANDBOX = "https://sandbox.cashfree.com/pg"
REMINDER_STAGE_ORDER = {"10d": 1, "7d": 2, "3d": 3, "1d": 4}
DEFAULT_REMINDER_TEMPLATE = "subscription_renewal_reminder"
DEFAULT_AUTOPAY_TEMPLATE = "subscription_autopay_predebit_notice"


def _cashfree_api_base(gateway_env: str | None = None, app_id: str | None = None) -> str:
    env = (gateway_env or "").strip().lower()
    key = (app_id or "").strip().upper()
    if env == "sandbox" or key.startswith("TEST"):
        return CASHFREE_API_BASE_SANDBOX
    return CASHFREE_API_BASE_PROD

# SA-configurable billing / AutoPay lifecycle defaults (overridable via the
# ``platform_settings`` key-value store and the policy-settings admin API).
EARLY_RENEWAL_WINDOW_DAYS = 10
AUTOPAY_RETRY_INTERVAL_HOURS = 24
DEFAULT_AUTOPAY_REMINDER_DAYS = "7,1"
DEFAULT_MANUAL_REMINDER_DAYS = "10,3,1"
DEFAULT_OWNER_MAX_VENUES = 3


def global_platform_setting(db: Session, key: str, default: str) -> str:
    """Read one Super-Admin platform setting, falling back to ``default``.

    Shared helper so billing, booking and admin code resolve the same
    ``platform_settings`` value with the same fallback.
    """
    row = db.execute(
        select(PlatformSetting).where(PlatformSetting.key == key)
    ).scalars().first()
    return row.value if row is not None else default


def _int_platform_setting(
    db: Session, key: str, default: int, lo: int, hi: int
) -> int:
    """Read and clamp one integer platform setting with a safe default."""
    try:
        value = int(global_platform_setting(db, key, str(default)) or default)
    except (TypeError, ValueError):
        value = default
    return min(max(value, lo), hi)


def _csv_platform_setting(
    db: Session, key: str, default: str, lo: int, hi: int
) -> list[int]:
    """Read a CSV-of-ints platform setting, clamping each value to ``lo..hi``."""
    raw = global_platform_setting(db, key, default)
    values: list[int] = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            values.append(min(max(int(part), lo), hi))
        except ValueError:
            continue
    if values:
        return values
    return [min(max(int(p.strip()), lo), hi) for p in default.split(",") if p.strip()]


def subscription_period_days(db: Session) -> int:
    """Paid cycle length in days (default 30, bounds 7..90)."""
    return _int_platform_setting(db, "subscription_period_days", SUBSCRIPTION_PERIOD_DAYS, 7, 90)


def early_renewal_window_days(db: Session) -> int:
    """Days before renewal when Pay Now reopens (default 10, bounds 1..28)."""
    return _int_platform_setting(db, "early_renewal_window_days", EARLY_RENEWAL_WINDOW_DAYS, 1, 28)


def autopay_grace_days(db: Session) -> int:
    """Low-balance grace window in days (default 3, bounds 0..14)."""
    return _int_platform_setting(db, "autopay_grace_days", AUTOPAY_GRACE_DAYS, 0, 14)


def autopay_retry_interval_hours(db: Session) -> int:
    """Minimum hours between AutoPay debit retries (default 24, bounds 1..72)."""
    return _int_platform_setting(db, "autopay_retry_interval_hours", AUTOPAY_RETRY_INTERVAL_HOURS, 1, 72)


def autopay_reminder_days(db: Session) -> list[int]:
    """Pre-debit reminder milestones for AutoPay owners (default 7,1)."""
    return _csv_platform_setting(db, "autopay_reminder_days", DEFAULT_AUTOPAY_REMINDER_DAYS, 0, 30)


def manual_reminder_days(db: Session) -> list[int]:
    """Renewal reminder milestones for manual-pay owners (default 10,3,1)."""
    return _csv_platform_setting(db, "manual_reminder_days", DEFAULT_MANUAL_REMINDER_DAYS, 0, 30)


def default_owner_max_venues(db: Session) -> int:
    """Default per-owner venue cap (default 3, bounds 1..100)."""
    return _int_platform_setting(db, "default_owner_max_venues", DEFAULT_OWNER_MAX_VENUES, 1, 100)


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


def owner_max_venues(db: Session, owner: User) -> int:
    """Return the owner's venue cap, falling back to the SA-configured default."""
    raw = getattr(owner, "max_venues", None)
    if raw is None:
        raw = default_owner_max_venues(db)
    try:
        cap = int(raw)
    except (TypeError, ValueError):
        cap = default_owner_max_venues(db)
    return max(1, cap)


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
        max_venues=owner_max_venues(db, owner),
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
    max_venues = owner_max_venues(db, owner)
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


def _subscription_status_label(
    period_end: datetime | None, days: int | None, renewal_window: int = EARLY_RENEWAL_WINDOW_DAYS
) -> str:
    """Human-readable cycle state used by the Billing & GST card."""
    if period_end is None:
        return "Not Started"
    if days is None:
        return "Active"
    if days <= 0:
        return "Expired"
    if days <= renewal_window:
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
    ends_at = _as_utc(getattr(owner, "subscription_ends_at", None))
    pending_verification = False
    if ends_at is None or ends_at <= utc_now():
        pending_verification = (
            db.execute(
                select(PaymentTransaction.id).where(
                    PaymentTransaction.user_id == owner.id,
                    PaymentTransaction.status == "paid_pending_qc",
                )
            ).first()
            is not None
        )
    return OwnerSubscriptionStatusOut(
        plan_name="Pay-per-Venue",
        plan_id=plan.id,
        amount_due_paise=owner_monthly_amount_paise(db, owner),
        period_end=period_end,
        days_remaining=days,
        status=_subscription_status_label(period_end, days, early_renewal_window_days(db)),
        # Prorated venue/category add-ons are not billed separately yet; the
        # field lets the UI keep Pay Now available when one is pending later.
        addon_due_paise=0,
        gstin=(getattr(owner, "gstin", None) or None),
        accepted_pricing_plan_id=accepted,
        needs_pricing_consent=accepted is None or int(accepted) != int(plan.id),
        autopay_enabled=bool(getattr(owner, "autopay_enabled", True)),
        pending_verification=pending_verification,
        upcoming_plan=pricing_service.to_plan_out(upcoming) if upcoming is not None else None,
        upcoming_notice=pricing_service.build_pricing_notice(upcoming) if upcoming is not None else None,
        last_reminder_stage=getattr(owner, "last_reminder_stage", None),
        last_reminder_sent_at=_as_utc(getattr(owner, "last_reminder_sent_at", None)),
    )


def accept_pricing_consent(
    db: Session, owner: User, payload: SubscriptionConsentIn
) -> OwnerSubscriptionStatusOut:
    """Record the plan snapshot the owner accepted; AutoPay is default-ON."""
    plan = pricing_service.get_current_pricing(db)
    if payload.accepted_pricing_plan_id is not None:
        if int(payload.accepted_pricing_plan_id) != int(plan.id):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The platform plan changed. Review the new price and accept it again.",
            )
        owner.accepted_pricing_plan_id = plan.id
    # AutoPay defaults to True; only an explicit False opts the owner out.
    owner.autopay_enabled = payload.autopay_enabled is not False
    if not owner.autopay_enabled:
        # Cancel/pause any active Cashfree mandate so no further auto-debits occur.
        owner.cashfree_mandate_status = "cancelled"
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


def _platform_gateway_config(db: Session) -> dict[str, str]:
    return {
        "gateway_env": (_setting(db, "gateway_env", "sandbox") or "sandbox").strip().lower(),
        "cashfree_app_id": (_setting(db, "cashfree_app_id", "") or "").strip(),
        "cashfree_secret_key": (_setting(db, "cashfree_secret_key", "") or "").strip(),
        "razorpay_key_id": (_setting(db, "razorpay_key_id", "") or "").strip(),
        "razorpay_key_secret": (_setting(db, "razorpay_key_secret", "") or "").strip(),
    }


def _subscription_offline() -> bool:
    return _renewal_offline()


def _create_platform_cashfree_order(db: Session, payment: PaymentTransaction, owner: User) -> dict[str, str] | None:
    cfg = _platform_gateway_config(db)
    app_id = cfg["cashfree_app_id"]
    secret = cfg["cashfree_secret_key"]
    if _subscription_offline() or not app_id or not secret:
        return None
    base = _cashfree_api_base(cfg["gateway_env"], app_id)
    order_id = payment.gateway_order_id
    try:
        resp = httpx.post(
            f"{base}/orders",
            headers={"x-api-version": "2023-08-01", "x-client-id": app_id, "x-client-secret": secret, "Content-Type": "application/json"},
            json={"order_id": order_id, "order_amount": int(payment.amount_paise) / 100, "order_currency": "INR", "customer_details": {"customer_id": f"owner_{owner.id}", "customer_phone": (owner.phone or "9999999999").strip()}, "order_note": "EzziBook subscription renewal"},
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json() if resp.content else {}
        session_id = str(data.get("payment_session_id") or "").strip() or None
        if not session_id:
            return None
        return {"gateway": "cashfree", "payment_session_id": session_id, "gateway_mode": "sandbox" if base == CASHFREE_API_BASE_SANDBOX else "production"}
    except Exception as exc:  # noqa: BLE001
        logger.warning("Cashfree subscription order create failed: %s", exc)
        return None


def _create_platform_razorpay_order(db: Session, payment: PaymentTransaction) -> dict[str, str] | None:
    cfg = _platform_gateway_config(db)
    key_id = cfg["razorpay_key_id"]
    key_secret = cfg["razorpay_key_secret"]
    if _subscription_offline() or not key_id or not key_secret:
        return None
    try:
        resp = httpx.post(
            f"{settings.RAZORPAY_API_URL.rstrip('/')}/orders",
            auth=(key_id, key_secret),
            json={"amount": int(payment.amount_paise), "currency": "INR", "receipt": payment.gateway_order_id, "notes": {"purpose": SUBSCRIPTION_RENEWAL_PURPOSE, "user_id": str(payment.user_id)}},
            headers={"Idempotency-Key": payment.gateway_order_id},
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json() if resp.content else {}
        rp_order_id = str(data.get("id") or "").strip()
        if not rp_order_id:
            return None
        payment.gateway_order_id = rp_order_id
        return {"gateway": "razorpay", "razorpay_order_id": rp_order_id, "razorpay_key_id": key_id}
    except Exception as exc:  # noqa: BLE001
        logger.warning("Razorpay subscription order create failed: %s", exc)
        return None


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
    renewal_window = early_renewal_window_days(db)
    if (
        current.status == "Active"
        and (current.days_remaining or 0) > renewal_window
        and not current.addon_due_paise
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This billing cycle is already paid. Pay Now reopens "
                f"{renewal_window} days before the renewal date."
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
    owner.autopay_enabled = True
    db.add(payment)
    db.add(owner)
    db.flush()

    gateway_fields: dict[str, str] | None = None
    gateway_fields = _create_platform_cashfree_order(db, payment, owner)
    if gateway_fields is None:
        gateway_fields = _create_platform_razorpay_order(db, payment)
    db.add(payment)
    db.commit()
    db.refresh(payment)
    return SubscriptionPaymentOut(
        gateway_order_id=payment.gateway_order_id,
        amount_paise=int(payment.amount_paise),
        status=payment.status,
        plan_id=payment.plan_id,
        period_end=subscription_period_end(owner),
        gateway=(gateway_fields or {}).get("gateway"),
        gateway_mode=(gateway_fields or {}).get("gateway_mode"),
        payment_session_id=(gateway_fields or {}).get("payment_session_id"),
        razorpay_order_id=(gateway_fields or {}).get("razorpay_order_id"),
        razorpay_key_id=(gateway_fields or {}).get("razorpay_key_id"),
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
    if payment.status in {"paid", "paid_pending_qc"}:
        return SubscriptionPaymentOut(
            gateway_order_id=payment.gateway_order_id,
            amount_paise=int(payment.amount_paise),
            status=payment.status,
            plan_id=payment.plan_id,
            period_end=subscription_period_end(owner),
        )

    payment.gateway_payment_id = payload.gateway_payment_id or f"pay_{uuid.uuid4().hex[:12]}"
    owner.autopay_enabled = True
    has_verified_venue = (
        db.execute(
            select(Venue.id)
            .where(Venue.owner_id == owner.id, Venue.is_verified.is_(True))
            .limit(1)
        ).first()
        is not None
    )
    venue = _first_venue(db, owner)
    if has_verified_venue:
        payment.status = "paid"
        base = subscription_period_end(owner)
        now = utc_now()
        if base is None or base < now:
            base = now
        owner.subscription_ends_at = base + timedelta(days=subscription_period_days(db))
        # A new cycle starts clean so T-10d / T-3d / T-1d can fire again.
        owner.last_reminder_stage = None
        owner.last_reminder_sent_at = None
        owner.last_reminder_period_end = None
    else:
        # Payment is confirmed, but the 30-day period only starts on SA unlock.
        payment.status = "paid_pending_qc"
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
    _notify_sa_subscription_payment(db, owner, venue, payment)
    return SubscriptionPaymentOut(
        gateway_order_id=payment.gateway_order_id,
        amount_paise=int(payment.amount_paise),
        status=payment.status,
        plan_id=payment.plan_id,
        period_end=subscription_period_end(owner),
    )


def _notify_sa_subscription_payment(
    db: Session, owner: User, venue: Venue | None, payment: PaymentTransaction
) -> None:
    """Alert SA on WhatsApp in prod only; log a DRY-RUN in dev/local."""
    venue_name = venue.name if venue is not None else "No venue"
    amount_display = f"₹{int(payment.amount_paise) / 100:,.2f}"
    status_note = (
        "Status: paid_pending_qc — awaiting QC unlock."
        if payment.status == "paid_pending_qc"
        else "Status: paid (venue already verified)."
    )
    message = (
        f"EzziBook SA Alert: Subscription payment received from "
        f"{(owner.full_name or '').strip() or 'Owner'} ({owner.phone}), "
        f"venue '{venue_name}', amount {amount_display}. {status_note}"
    )
    env = (settings.APP_ENV or "").strip().lower()
    token = (settings.WHATSAPP_ACCESS_TOKEN or "").strip()
    to_phone = (settings.ADMIN_PHONE or "").strip() or (
        settings.WHATSAPP_BUSINESS_NUMBER or ""
    ).strip()
    if env in ("prod", "production") and token and to_phone:
        try:
            whatsapp_service.send_whatsapp_text(to_phone, message)
        except Exception as exc:  # noqa: BLE001 - never fail a paid renewal on alerts
            logger.warning("SA WhatsApp alert failed: %s", exc)
    else:
        logger.info("DRY-RUN SA alert: %s", message)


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
    return global_platform_setting(db, key, default)


def _reminder_stage(db: Session, days: int | None, autopay: bool = False) -> str | None:
    """Return the next upcoming reminder milestone, driven by SA-configured days."""
    if days is None:
        return None
    milestones = autopay_reminder_days(db) if autopay else manual_reminder_days(db)
    for milestone in sorted(milestones, reverse=True):
        if days <= milestone:
            return f"{milestone}d"
    return None


def _reminder_stage_rank(stage: str | None) -> int | None:
    """Days-left rank for a stage label (``"3d"`` -> 3); lower is closer to expiry."""
    if not stage:
        return None
    try:
        return int(stage.rstrip("d"))
    except ValueError:
        return None


def _rupees(paise: int) -> str:
    return f"₹{paise // 100}"


def process_subscription_reminders(db: Session) -> int:
    """Send each reminder stage at most once per billing cycle.

    Utility templates only: venue name, plan name, expiry date, amount due and
    the Pay Now link. AutoPay owners get a pre-debit notice at T-7d and T-1d.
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
        autopay = bool(getattr(owner, "autopay_enabled", True))
        stage = _reminder_stage(db, days, autopay)
        if stage is None:
            continue

        last_stage = getattr(owner, "last_reminder_stage", None)
        last_period = _as_utc(getattr(owner, "last_reminder_period_end", None))
        same_cycle = last_period is not None and last_period == period_end
        last_rank = _reminder_stage_rank(last_stage)
        stage_rank = _reminder_stage_rank(stage)
        if same_cycle and last_rank is not None and stage_rank is not None and last_rank <= stage_rank:
            continue

        venue = _first_venue(db, owner)
        venue_name = venue.name if venue is not None else "your venue"
        expiry_label = period_end.astimezone(timezone(timedelta(hours=5, minutes=30))).strftime(
            "%d %b %Y"
        )
        amount_paise = owner_monthly_amount_paise(db, owner)
        if autopay:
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


# ---------------------------------------------------------------------------
# AutoPay automatic renewal debit + 3-day low-balance grace window
# ---------------------------------------------------------------------------


def _platform_autopay_enabled(db: Session) -> bool:
    raw = (_setting(db, "platform_autopay_enabled", "true") or "true").strip().lower()
    return raw not in ("false", "0", "no", "off")


def _owner_has_verified_venue(db: Session, owner: User) -> bool:
    return (
        db.execute(
            select(Venue.id)
            .where(Venue.owner_id == owner.id, Venue.is_verified.is_(True))
            .limit(1)
        ).first()
        is not None
    )


def _renewal_offline() -> bool:
    """No live Cashfree AutoPay debit outside production (dev/test/sandbox)."""
    return (settings.APP_ENV or "").strip().lower() in {"dev", "test"} or bool(
        os.environ.get("PYTEST_CURRENT_TEST")
    )


def _cashfree_renewal_charge(
    db: Session, owner: User, sub_id: str, amount_paise: int
) -> dict:
    """Attempt one Cashfree on-demand subscription debit, offline-guarded.

    Returns ``{"status": "paid"}`` on success, ``{"status": "offline"}`` for a
    sandbox/offline DRY-RUN, or ``{"status": "error", ...}`` on a live failure.
    """
    gateway_env = (_setting(db, "gateway_env", "sandbox") or "sandbox").strip().lower()
    app_id = (_setting(db, "cashfree_app_id", "") or "").strip()
    secret = (_setting(db, "cashfree_secret_key", "") or "").strip()
    if _renewal_offline() or gateway_env != "prod" or not app_id or not secret or not sub_id:
        logger.info(
            "DRY-RUN Cashfree AutoPay debit: owner=%s sub=%s amount_paise=%s",
            owner.id,
            sub_id,
            amount_paise,
        )
        return {"status": "offline"}
    try:
        response = httpx.post(
            f"{CASHFREE_API_BASE}/subscriptions/{sub_id}/charge",
            headers={
                "x-api-version": "2023-08-01",
                "x-client-id": app_id,
                "x-client-secret": secret,
                "Content-Type": "application/json",
            },
            json={
                "subscription_id": sub_id,
                "subscription_session_id": "",
                "amount": amount_paise / 100,
            },
            timeout=10,
        )
        response.raise_for_status()
        return {"status": "paid"}
    except httpx.HTTPError as exc:
        logger.warning("Cashfree AutoPay debit failed for owner %s: %s", owner.id, exc)
        return {"status": "error", "error": str(exc)}


def _apply_autopay_renewal_success(db: Session, owner: User, amount_paise: int) -> None:
    """Extend the paid period + issue a GST invoice after a successful AutoPay debit."""
    payment = PaymentTransaction(
        user_id=owner.id,
        venue_id=None,
        purpose=SUBSCRIPTION_RENEWAL_PURPOSE,
        gateway_order_id=f"autopay_{uuid.uuid4().hex[:20]}",
        amount_paise=amount_paise,
        plan_id=getattr(owner, "accepted_pricing_plan_id", None),
        status="paid",
        gateway_payment_id=f"cf_{uuid.uuid4().hex[:12]}",
    )
    db.add(payment)
    db.flush()
    now = utc_now()
    base = _as_utc(getattr(owner, "subscription_ends_at", None)) or now
    if base < now:
        base = now
    owner.subscription_ends_at = base + timedelta(days=subscription_period_days(db))
    owner.last_reminder_stage = None
    owner.last_reminder_sent_at = None
    owner.last_reminder_period_end = None
    owner.last_autopay_debit_at = None
    owner.autopay_grace_ends_at = None
    venue = _first_venue(db, owner)
    gstin = (getattr(owner, "gstin", None) or "").strip().upper() or (
        (getattr(venue, "gstin", None) or "").strip().upper() if venue else ""
    ) or None
    invoice_service.issue_invoice(
        db,
        recipient_legal_name=(owner.full_name or "").strip() or owner.phone,
        purpose="SUBSCRIPTION_RENEWAL",
        amount_paise=amount_paise,
        venue=venue,
        user_id=owner.id if venue is None else None,
        recipient_gstin=gstin,
        recipient_state_code=gstin[:2] if gstin else None,
        recipient_address=venue.address if venue is not None else None,
        description="Pay-per-Venue subscription renewal (AutoPay)",
        payment_id=payment.id,
        gst_inclusive=True,
    )
    db.add(owner)


def _send_autopay_failed_notice(db: Session, owner: User, amount_paise: int) -> None:
    """WhatsApp payment-failed notice with the manual pay link (prod only)."""
    pay_link = whatsapp_service.public_base_url().rstrip("/") + "/owner?tab=billing&pay=1"
    amount_display = f"₹{amount_paise / 100:,.2f}"
    message = (
        f"EzziBook: your AutoPay renewal of {amount_display} could not be debited "
        f"(low balance or mandate failed). Please pay manually to keep your venues "
        f"live: {pay_link}"
    )
    env = (settings.APP_ENV or "").strip().lower()
    token = (settings.WHATSAPP_ACCESS_TOKEN or "").strip()
    if env in ("prod", "production") and token:
        try:
            whatsapp_service.send_whatsapp_text(owner.phone, message)
        except Exception as exc:  # noqa: BLE001 - never fail the sweep on alerts
            logger.warning("AutoPay failure WhatsApp failed for owner %s: %s", owner.id, exc)
    else:
        logger.info("DRY-RUN AutoPay failure notice: %s", message)


def _pause_owner_venues(db: Session, owner: User) -> None:
    """Take the owner's venues offline once the grace window lapses unpaid."""
    venues = db.execute(select(Venue).where(Venue.owner_id == owner.id)).scalars().all()
    for venue in venues:
        if getattr(venue, "is_paid_active", False):
            venue.is_paid_active = False
            db.add(venue)


def process_subscription_autopay_renewals(db: Session) -> int:
    """Auto-debit verified AutoPay owners at expiry, then retry through a 3-day grace.

    Only owners with an ACTIVE Cashfree mandate are debited, at most once every
    24 hours per cycle. Sandbox/offline mode is a DRY-RUN (never a live Cashfree
    call). A failed live debit opens a 3-day grace window with a daily retry and
    a WhatsApp payment-failed notice; after 3 days unpaid the owner's venues go
    offline. Non-AutoPay / cancelled owners expire at ``subscription_ends_at``
    as before and are left untouched here.
    """
    if not _platform_autopay_enabled(db):
        return 0
    owners = db.execute(
        select(User).where(
            User.role == "owner",
            User.is_active.is_(True),
            User.autopay_enabled.is_(True),
            User.cashfree_mandate_status == "ACTIVE",
            User.cashfree_subscription_id.is_not(None),
            User.subscription_ends_at.is_not(None),
            User.subscription_ends_at <= utc_now(),
        )
    ).scalars().all()

    processed = 0
    for owner in owners:
        if not _owner_has_verified_venue(db, owner):
            continue
        amount_paise = owner_monthly_amount_paise(db, owner)
        if amount_paise <= 0:
            continue
        now = utc_now()
        last_debit = _as_utc(getattr(owner, "last_autopay_debit_at", None))
        retry_hours = autopay_retry_interval_hours(db)
        if last_debit is not None and now - last_debit < timedelta(hours=retry_hours):
            continue
        grace_ends = _as_utc(getattr(owner, "autopay_grace_ends_at", None))
        if grace_ends is not None and now >= grace_ends:
            _pause_owner_venues(db, owner)
            owner.cashfree_mandate_status = "cancelled"
            db.add(owner)
            processed += 1
            continue

        result = _cashfree_renewal_charge(
            db, owner, getattr(owner, "cashfree_subscription_id", "") or "", amount_paise
        )
        owner.last_autopay_debit_at = now
        if result.get("status") == "paid":
            _apply_autopay_renewal_success(db, owner, amount_paise)
        elif result.get("status") == "offline":
            db.add(owner)
        else:
            if grace_ends is None:
                base = _as_utc(getattr(owner, "subscription_ends_at", None)) or now
                owner.autopay_grace_ends_at = base + timedelta(days=autopay_grace_days(db))
            _send_autopay_failed_notice(db, owner, amount_paise)
            db.add(owner)
        processed += 1

    db.commit()
    return processed
