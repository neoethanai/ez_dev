import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from difflib import SequenceMatcher
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote
from zoneinfo import ZoneInfo

from fastapi import HTTPException, status
from PIL import Image, ImageOps, UnidentifiedImageError
import httpx
from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from app.core.config import settings, uploads_root
from app.core.security import normalize_phone
from app.models.booking import Booking
from app.models.slot import Slot
from app.models.user import User, utc_now
from app.models.venue import (
    CustomerFollowUpLog,
    Facility,
    FacilityScheduleLog,
    PaymentTransaction,
    PlatformPricingPlan,
    SupportTicket,
    Venue,
    VenueStaff,
)
from app.schemas.cart import (
    AvailabilityCategoryOut,
    AvailabilityFacilityOut,
    AvailabilityGridOut,
    AvailabilitySlotOut,
    NextAvailableDateOut,
)
from app.schemas.venue import (
    FOLLOWUP_TRIGGER_KEYS,
    CategoryBulkUpdate,
    CategoryBulkUpdateOut,
    CounterFacilityOut,
    ExpiryAlertLevel,
    FacilityBulkCreate,
    FacilityCreate,
    FacilityDailyStatusOut,
    FacilityScheduleLogOut,
    FacilityUpdate,
    FollowUpItemOut,
    FollowUpLogCreate,
    FollowUpLogHistoryOut,
    FollowUpLogOut,
    FollowUpSettingsUpdate,
    FollowUpsOut,
    PaymentSettingsUpdateOut,
    PublicVenueDiscoveryOut,
    ScheduleAlertOut,
    SupportTicketCreate,
    SupportTicketOut,
    ScheduleOverviewOut,
    UnblockRangeOut,
    UpcomingHolidayOut,
    VenueCreate,
    VenueOut,
    VenuePaymentSettingsUpdate,
    VenuePresetCategoryOut,
    VenuePresetOut,
    VenueStaffCreate,
    VenueStaffOut,
    VenueUpdate,
)
from app.services.booking_service import (
    RESCHEDULE_TOPUP_PURPOSE,
    SLOT_BOOKING_PURPOSE,
    finalize_paid_transaction,
)
from app.services.pricing_service import (
    format_rupees,
    get_current_pricing,
    platform_upi_id,
    support_whatsapp_url,
    venue_fee_and_quota,
)
from app.services import (
    auth_service,
    availability_service,
    booking_pricing_service,
    invoice_service,
    staff_service,
    subscription_service,
)


OWNER_REGISTRATION_PURPOSE = "owner_venue_registration"
EXTRA_FACILITY_PURPOSE = "extra_facility_slot"
QUOTA_UNLOCK_PURPOSE = "category_quota_unlock"
MAX_UNITS_PER_CATEGORY = 8
DEFAULT_CATEGORY_QUOTA = 3
# Owner-facing booking mode -> stored facility payment mode.
BOOKING_MODE_TO_PAYMENT_MODE: dict[str, str] = {
    "ONLINE": "ONLINE_ONLY",
    "WALK_IN": "PAY_AT_VENUE",
    "BOTH": "BOTH",
}
PAYOUT_MODE_OWNER_UPI = "owner_upi_manual"
PAYOUT_MODE_GATEWAY_DIRECT = "gateway_direct"
WHATSAPP_DEFAULT_COUNTRY_CODE = "91"
FOLLOWUP_DEFAULT_RECALL_DAYS = 15
FOLLOWUP_DEFAULT_SNOOZE_DAYS = 7
FOLLOWUP_NO_SHOW_WINDOW_DAYS = 3
IST = ZoneInfo("Asia/Kolkata")
DEFAULT_FOLLOWUP_TEMPLATES: dict[str, str] = {
    "first_visit": (
        "Hi {name}, thanks for your first visit to {venue} ({visits})! "
        "Book your next slot here: {link}"
    ),
    "milestone_visit": (
        "Hi {name}, great to see you at {venue}! That's your {visits}. "
        "Book your next slot here: {link}"
    ),
    "recall_due": (
        "Hi {name}, we miss you at {venue}! Your last visit was {visits}. "
        "Book a slot here: {link}"
    ),
    "no_show_recovery": (
        "Hi {name}, we missed you at {venue}. {visits} so far — "
        "book your next slot here: {link}"
    ),
    "scheduled_followup": (
        "Hi {name}, thanks for visiting {venue}! This is your scheduled follow-up. "
        "Book your next slot here: {link}"
    ),
}
_FOLLOWUP_PLACEHOLDER_PATTERN = re.compile(r"\{(name|venue|visits|link)\}")
CONTACT_PHONE_CHANGE_COOLDOWN_DAYS = 15
MAPS_PROXIMITY_LIMIT_KM = 3.0
MAX_VENUE_PHOTOS = 5
MAX_PHOTO_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_PHOTO_WIDTH_PX = 1280
TARGET_WEBP_BYTES = 120 * 1024
ALLOWED_PHOTO_CONTENT_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
_GSTIN_STRUCTURE_PATTERN = re.compile(
    r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$", re.ASCII
)
_GSTIN_PREFIX_PATTERN = re.compile(r"^GSTIN\s*", re.IGNORECASE)
_UDYAM_PATTERN = re.compile(r"^UDYAM-[A-Z]{2}-\d{2}-\d{7}$", re.ASCII)
_GSTIN_MIN_STATE_CODE = 1
_GSTIN_MAX_STATE_CODE = 38
_MAPS_COORD_PATTERNS = (
    re.compile(r"@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)"),
    re.compile(r"[?&](?:q|query|destination|center)=(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)"),
    re.compile(r"!3d(-?\d+(?:\.\d+)?)!4d(-?\d+(?:\.\d+)?)"),
)
# Keep Python's quote() output identical to JavaScript's encodeURIComponent().
_WHATSAPP_URL_SAFE_CHARS = "-_.!~*'()"


def _clean_optional(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


DIRECT_PAYMENT_FIELDS: tuple[str, ...] = (
    "razorpay_account_id",
    "razorpay_key_id",
    "razorpay_key_secret",
    "upi_id",
    "upi_payee_name",
    "payment_mode",
    "business_reg_no",
    "payment_gateway",
    "gateway_merchant_id",
    "gateway_secret_key",
)

# Bait-and-switch guardrail: editing a venue's identity/registration fields on
# an already verified venue forces a fresh verification pass. Payment
# credentials are re-tested in _apply_verification_details without dropping an
# existing admin verification when GSTIN/Udyam is optional or blank.
VERIFICATION_SENSITIVE_FIELDS: frozenset[str] = frozenset(
    {
        "name",
        "city",
        "business_reg_no",
    }
)

EXTERNAL_URL_PATTERNS: tuple[str, ...] = (
    "http://",
    "https://",
    "www.",
    "bit.ly",
    "tinyurl",
    "wa.me",
    "upi://",
)
PHISHING_DETAIL = (
    "External links/URLs are not allowed in venue descriptions, rules, or unit names."
)


def _reset_verification_on_change(venue: Venue, data: dict[str, Any]) -> None:
    """Drop a venue's verified badge before re-checking after a sensitive edit."""
    if VERIFICATION_SENSITIVE_FIELDS & data.keys():
        venue.is_verified = False


def _reject_external_urls(*values: str | None) -> None:
    """Reject external links/URLs inside venue copy and unit names."""
    lowered = [pattern.casefold() for pattern in EXTERNAL_URL_PATTERNS]
    for value in values:
        if not value:
            continue
        text = str(value).casefold()
        if any(pattern in text for pattern in lowered):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=PHISHING_DETAIL,
            )


def _normalize_direct_payment_fields(data: dict[str, Any]) -> dict[str, Any]:
    """Trim credentials and drop blank secrets so existing ones are preserved."""
    cleaned = dict(data)
    for field in (
        "razorpay_account_id",
        "razorpay_key_id",
        "upi_id",
        "upi_payee_name",
        "business_reg_no",
        "gateway_merchant_id",
    ):
        if field in cleaned:
            cleaned[field] = _clean_optional(cleaned[field])
    for secret_field in ("razorpay_key_secret", "gateway_secret_key"):
        if secret_field in cleaned:
            secret = _clean_optional(cleaned[secret_field])
            if secret is None:
                cleaned.pop(secret_field)
            else:
                cleaned[secret_field] = secret
    if "payment_mode" in cleaned and cleaned["payment_mode"] is None:
        cleaned.pop("payment_mode")
    if "payment_gateway" in cleaned and cleaned["payment_gateway"] is None:
        cleaned.pop("payment_gateway")
    return cleaned


def _sync_legacy_payment_fields(venue: Venue, changed: dict[str, Any]) -> None:
    """Keep the existing booking/payout paths in step with the new settings."""
    if "razorpay_account_id" in changed:
        venue.gateway_linked_account_id = changed["razorpay_account_id"]
    if "upi_id" in changed:
        venue.owner_upi_id = changed["upi_id"]
    if "upi_id" in changed or "razorpay_key_id" in changed:
        key_id = changed.get("razorpay_key_id", venue.razorpay_key_id)
        upi_id = changed.get("upi_id", venue.upi_id)
        venue.payout_mode = (
            PAYOUT_MODE_OWNER_UPI if upi_id and not key_id else PAYOUT_MODE_GATEWAY_DIRECT
        )


def _apply_direct_payment_fields(venue: Venue, data: dict[str, Any]) -> None:
    """Apply normalized direct-payment fields without clearing a blank secret."""
    cleaned = _normalize_direct_payment_fields(data)
    for field in DIRECT_PAYMENT_FIELDS:
        if field in cleaned:
            setattr(venue, field, cleaned[field])
    _sync_legacy_payment_fields(venue, cleaned)


# Predefined guided-onboarding catalog: (category, default unit prefix, slot minutes).
VENUE_PRESET_CATALOG: dict[str, tuple[str, tuple[tuple[str, str, int], ...]]] = {
    "sports": (
        "Sports",
        (
            ("Badminton", "Court", 60),
            ("Box Cricket", "Turf", 60),
            ("Cricket Nets", "Pitch", 60),
            ("Football", "Turf", 60),
            ("Pickleball", "Court", 60),
            ("Padel", "Court", 60),
            ("Lawn Tennis", "Court", 60),
            ("Table Tennis", "Table", 30),
            ("Basketball", "Court", 60),
            ("Volleyball", "Court", 60),
            ("Squash", "Court", 45),
            ("Swimming Pool", "Lane", 30),
            ("Snooker & Pool", "Table", 60),
            ("Gaming & Simulators", "Bay", 60),
            ("Skating Rink", "Zone", 60),
        ),
    ),
    "salon": (
        "Salon & Beauty",
        (
            ("Hair Styling", "Chair", 30),
            ("Spa & Facial", "Room", 60),
            ("Nail & Lash Studio", "Station", 45),
            ("Bridal & Makeup", "Suite", 90),
            ("Barber & Grooming", "Chair", 30),
        ),
    ),
    "clinic": (
        "Clinic & Healthcare",
        (
            ("Doctor Consultation", "Room", 30),
            ("Dental Care", "Chair", 30),
            ("Physiotherapy", "Bay", 30),
            ("Dermatology & Aesthetics", "Room", 30),
            ("Diagnostics & Lab", "Machine", 20),
            ("Ayurveda & Wellness", "Therapy Room", 60),
        ),
    ),
    "fitness": (
        "Fitness & Wellness",
        (
            ("Personal Training", "Zone", 45),
            ("Yoga & Pilates", "Studio", 60),
            ("CrossFit & Functional", "Bay", 60),
        ),
    ),
    "coworking": (
        "Coworking & Studios",
        (
            ("Conference Room", "Room", 60),
            ("Private Cabin", "Cabin", 480),
            ("Hot Desk", "Desk", 480),
            ("Podcast & Photo Studio", "Studio", 60),
        ),
    ),
    "custom": ("Custom", ()),
}


def venue_presets() -> list[VenuePresetOut]:
    """Return the full structured venue-type/category catalog for guided setup."""
    return [
        VenuePresetOut(
            key=key,
            label=label,
            categories=[
                VenuePresetCategoryOut(
                    name=name,
                    unit_prefix=unit_prefix,
                    suggested_slot_duration_minutes=duration,
                )
                for name, unit_prefix, duration in categories
            ],
            free_text=key == "custom",
        )
        for key, (label, categories) in VENUE_PRESET_CATALOG.items()
    ]


def _gstin_char_value(char: str) -> int:
    """Map a GSTIN character to its Mod-36 value (0-9 → 0-9, A-Z → 10-35)."""
    return int(char) if char.isdigit() else ord(char) - ord("A") + 10


def is_valid_gstin(value: str | None) -> bool:
    """Validate a 15-character Indian GSTIN: structure, state code and Mod-36 check digit."""
    cleaned = _GSTIN_PREFIX_PATTERN.sub("", (value or "").strip()).upper()
    if _GSTIN_STRUCTURE_PATTERN.fullmatch(cleaned) is None:
        return False
    state_code = int(cleaned[:2])
    if state_code < _GSTIN_MIN_STATE_CODE or state_code > _GSTIN_MAX_STATE_CODE:
        return False
    # Official GSTN Mod-36 check digit on the 15th character: weights
    # alternate 1, 2, 1, 2, … from the left across the first 14 characters,
    # folding each product's quotient and remainder back into the total.
    total = 0
    for position, char in enumerate(cleaned[:-1]):
        product = _gstin_char_value(char) * (1 if position % 2 == 0 else 2)
        total += (product // 36) + (product % 36)
    expected = (36 - total % 36) % 36
    expected_char = str(expected) if expected < 10 else chr(ord("A") + expected - 10)
    return cleaned[-1] == expected_char


def is_valid_udyam(value: str | None) -> bool:
    """Validate the Udyam registration number format."""
    cleaned = (value or "").strip().upper()
    return _UDYAM_PATTERN.fullmatch(cleaned) is not None


def extract_maps_coordinates(url: str | None) -> tuple[float, float] | None:
    """Pull latitude/longitude out of a Google Maps link, if it contains any."""
    cleaned = _clean_optional(url)
    if not cleaned:
        return None
    parsed = unquote(cleaned)
    for pattern in _MAPS_COORD_PATTERNS:
        match = pattern.search(parsed)
        if match is None:
            continue
        try:
            latitude, longitude = float(match.group(1)), float(match.group(2))
        except ValueError:
            continue
        if -90 <= latitude <= 90 and -180 <= longitude <= 180:
            return latitude, longitude
    return None


def _maps_distance_km(first: tuple[float, float], second: tuple[float, float]) -> float:
    """Great-circle distance in kilometres between two coordinate pairs."""
    lat1, lon1 = map(math.radians, first)
    lat2, lon2 = map(math.radians, second)
    delta_lat, delta_lon = lat2 - lat1, lon2 - lon1
    haversine = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(delta_lon / 2) ** 2
    )
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(haversine)))


def _has_valid_coordinates(venue: Venue) -> bool:
    latitude, longitude = getattr(venue, "latitude", None), getattr(venue, "longitude", None)
    if latitude is None or longitude is None:
        return False
    try:
        return -90 <= float(latitude) <= 90 and -180 <= float(longitude) <= 180
    except (TypeError, ValueError):
        return False


def _has_location_proof(venue: Venue) -> bool:
    """Require a Google Maps link that agrees with the venue's own GPS point."""
    url = _clean_optional(getattr(venue, "google_maps_url", None))
    if not url or not _has_valid_coordinates(venue):
        return False
    host = (url.split("://", 1)[-1].split("/", 1)[0]).lower()
    if not (host.endswith("google.com") or host.endswith("goo.gl")):
        return False
    extracted = extract_maps_coordinates(url)
    if extracted is None:
        # Short links carry no coordinates, so there is nothing to compare.
        return True
    return _maps_distance_km(
        extracted, (float(venue.latitude), float(venue.longitude))
    ) <= MAPS_PROXIMITY_LIMIT_KM


def _has_verified_contact(db: Session, venue: Venue) -> bool:
    """A venue contact is trusted if it is the OTP-verified owner number or OTP-changed."""
    owner = db.get(User, venue.owner_id)
    if owner is None or not bool(getattr(owner, "is_verified", False)):
        return False
    phone = _clean_optional(getattr(venue, "contact_phone", None)) or owner.phone
    try:
        normalized = normalize_phone(phone)
        owner_phone = normalize_phone(owner.phone)
    except HTTPException:
        return False
    if normalized == owner_phone:
        return True
    if getattr(venue, "contact_phone_updated_at", None) is not None:
        return True
    matching_user = db.execute(select(User).where(User.phone == normalized)).scalars().first()
    return matching_user is not None and bool(matching_user.is_verified)


MAX_VERIFICATION_ATTEMPTS = 3
GATEWAY_VERIFICATION_AMOUNT_PAISE = 100  # Rs.1 order check - never charged.
INVALID_BUSINESS_REG_DETAIL = (
    "Invalid GSTIN checksum or Udyam format - please check your certificate."
)
MAX_ATTEMPTS_DETAIL = (
    "Maximum automated verification attempts (3) reached. "
    "Please contact support with your certificate."
)
CASHFREE_API_BASE_PROD = "https://api.cashfree.com/pg"
CASHFREE_API_BASE_SANDBOX = "https://sandbox.cashfree.com/pg"
PHONEPE_API_BASE_PROD = "https://api.phonepe.com/apis/pg"
PHONEPE_API_BASE_SANDBOX = "https://api-preprod.phonepe.com/apis/pg-sandbox"


def _cashfree_api_base(gateway_env: str | None = None, app_id: str | None = None) -> str:
    env = (gateway_env or "").strip().lower()
    key = (app_id or "").strip().upper()
    if env == "sandbox" or key.startswith("TEST"):
        return CASHFREE_API_BASE_SANDBOX
    return CASHFREE_API_BASE_PROD


def _phonepe_api_base(gateway_env: str | None = None) -> str:
    if (gateway_env or "").strip().lower() == "sandbox":
        return PHONEPE_API_BASE_SANDBOX
    return PHONEPE_API_BASE_PROD


def _verification_offline() -> bool:
    """Skip all external HTTP during automated tests so runs stay deterministic."""
    return (settings.APP_ENV or "").strip().lower() == "test" or bool(
        os.environ.get("PYTEST_CURRENT_TEST")
    )


def _has_live_gateway_keys(venue: Venue, gateway_env: str = "prod") -> bool:
    """Require gateway credentials; sandbox accepts test keys, prod requires live keys."""
    gateway = (getattr(venue, "payment_gateway", None) or "razorpay").strip().lower()
    env = (gateway_env or "prod").strip().lower()
    if gateway in {"cashfree", "phonepe"}:
        merchant_id = (getattr(venue, "gateway_merchant_id", None) or "").strip()
        secret = (getattr(venue, "gateway_secret_key", None) or "").strip()
        if not (merchant_id and secret):
            return False
        if env == "sandbox":
            return True
        return not merchant_id.upper().startswith("TEST")
    key_id = (getattr(venue, "razorpay_key_id", None) or "").strip()
    secret = (getattr(venue, "razorpay_key_secret", None) or "").strip()
    if not (key_id and secret):
        return False
    if env == "sandbox":
        return key_id.startswith("rzp_test_") or key_id.startswith("rzp_live_")
    return key_id.startswith("rzp_live_")


def _gateway_credentials_live(venue: Venue, gateway_env: str = "prod") -> bool:
    """Free Rs.1 order / auth check that the submitted gateway keys are real."""
    if _verification_offline():
        return True
    gateway = (getattr(venue, "payment_gateway", None) or "razorpay").strip().lower()
    receipt = f"verify_{venue.id}_{secrets.token_hex(4)}"
    try:
        if gateway == "cashfree":
            app_id = (getattr(venue, "gateway_merchant_id", None) or "").strip()
            secret = (getattr(venue, "gateway_secret_key", None) or "").strip()
            response = httpx.post(
                f"{_cashfree_api_base(gateway_env, app_id)}/orders",
                headers={
                    "x-api-version": "2023-08-01",
                    "x-client-id": app_id,
                    "x-client-secret": secret,
                },
                json={
                    "order_id": f"order_{secrets.token_hex(8)}",
                    "order_amount": GATEWAY_VERIFICATION_AMOUNT_PAISE / 100,
                    "order_currency": "INR",
                    "customer_details": {
                        "customer_id": str(venue.owner_id),
                        "customer_phone": "9999999999",
                    },
                },
                timeout=10,
            )
        elif gateway == "phonepe":
            merchant_id = (getattr(venue, "gateway_merchant_id", None) or "").strip()
            salt_key = (getattr(venue, "gateway_secret_key", None) or "").strip()
            body = {
                "merchantId": merchant_id,
                "merchantTransactionId": f"verify_{secrets.token_hex(8)}",
                "merchantUserId": str(venue.owner_id),
                "amount": GATEWAY_VERIFICATION_AMOUNT_PAISE,
                "redirectUrl": settings.FRONTEND_BASE_URL,
                "redirectMode": "POST",
                "callbackUrl": f"{settings.FRONTEND_BASE_URL}/payments/phonepe/webhook",
                "mobileNumber": "9999999999",
                "paymentInstrument": {"type": "PAY_PAGE"},
            }
            payload = base64.b64encode(json.dumps(body).encode("utf-8")).decode("utf-8")
            path = "/pg/v1/pay"
            checksum = hashlib.sha256((payload + path + salt_key).encode("utf-8")).hexdigest() + "###1"
            response = httpx.post(
                f"{_phonepe_api_base(gateway_env)}{path}",
                headers={"Content-Type": "application/json", "X-VERIFY": checksum},
                json={"request": payload},
                timeout=10,
            )
        else:
            response = httpx.post(
                f"{settings.RAZORPAY_API_URL.rstrip('/')}/orders",
                auth=(venue.razorpay_key_id, venue.razorpay_key_secret),
                json={
                    "amount": GATEWAY_VERIFICATION_AMOUNT_PAISE,
                    "currency": "INR",
                    "receipt": receipt,
                    "notes": {"venue_id": str(venue.id), "purpose": "gateway_verification"},
                },
                timeout=10,
            )
        response.raise_for_status()
        return True
    except httpx.HTTPError:
        return False


def _kyc_active(venue: Venue, reg_no: str) -> tuple[bool, str | None]:
    """Confirm the business registration is 'Active' at the configured KYC endpoint."""
    if _verification_offline():
        return True, None
    kind = "gstin" if is_valid_gstin(reg_no) else "udyam"
    try:
        response = httpx.post(
            settings.KYC_API_URL,
            headers={
                "Authorization": f"Bearer {settings.KYC_API_KEY}",
                "Content-Type": "application/json",
            },
            json={"registration_number": reg_no, "type": kind},
            timeout=15,
        )
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Business verification lookup failed. Please try again.",
        ) from exc
    active = str(
        data.get("status") or data.get("gstin_status") or data.get("udyam_status") or ""
    ).strip().lower() == "active"
    trade_name = str(
        data.get("trade_name") or data.get("legal_name") or data.get("name") or ""
    ).strip() or None
    return active, trade_name


_GENERIC_BUSINESS_WORDS = frozenset(
    {
        "PVT",
        "LTD",
        "LLP",
        "ENTERPRISES",
        "ENTERPRISE",
        "THE",
        "AND",
        "PRIVATE",
        "LIMITED",
        "COMPANY",
        "INC",
        "CORPORATION",
        "CORP",
    }
)
DUPLICATE_BUSINESS_REG_DETAIL = (
    "This GSTIN/Udyam is already registered under another owner account on EzziBook."
)
DUPLICATE_GATEWAY_MERCHANT_DETAIL = (
    "This payment gateway merchant ID is already linked to another EzziBook owner account."
)
TRADE_NAME_MISMATCH_DETAIL = (
    "The registered business name does not match your venue, UPI payee, or account name."
)


def _meaningful_words(value: str | None) -> set[str]:
    """Case-insensitive words of 3+ alphanumeric chars, minus legal-form noise."""
    words: set[str] = set()
    for word in re.findall(r"[A-Za-z0-9]+", (value or "").upper()):
        if len(word) >= 3 and word not in _GENERIC_BUSINESS_WORDS:
            words.add(word)
    return words


def _trade_name_matches_owner(trade_name: str, venue: Venue, owner: User) -> bool:
    """Require one meaningful word shared by the KYC name and venue/owner identity."""
    trade_words = _meaningful_words(trade_name)
    if not trade_words:
        return False
    candidates = _meaningful_words(venue.name)
    candidates |= _meaningful_words(getattr(venue, "upi_payee_name", None))
    candidates |= _meaningful_words(getattr(owner, "full_name", None))
    return bool(trade_words & candidates)


def _venue_has_active_facilities(db: Session, venue_id: int) -> bool:
    """True when the venue has at least one active facility."""
    return (
        db.scalar(
            select(Facility.id)
            .where(Facility.venue_id == venue_id, Facility.is_active.is_(True))
            .limit(1)
        )
        is not None
    )


def _venue_has_paid_facilities(db: Session, venue_id: int) -> bool:
    """True when the venue has any active facility with online per-slot pricing."""
    return (
        db.scalar(
            select(Facility.id)
            .where(
                Facility.venue_id == venue_id,
                Facility.is_active.is_(True),
                Facility.price_per_slot_paise > 0,
            )
            .limit(1)
        )
        is not None
    )


def _refresh_free_only_verification(db: Session, venue: Venue) -> None:
    """Auto-verify venues whose active units are all free (pay-at-clinic).

    Flushes pending facility writes first so the check sees this request's changes
    even though the session is configured with autoflush disabled. Venues with any
    paid online unit keep the strict GSTIN/Udyam + gateway verification path.
    """
    db.flush()
    if _venue_has_active_facilities(db, venue.id) and not _venue_has_paid_facilities(
        db, venue.id
    ):
        venue.is_verified = True


def _apply_verification_details(db: Session, venue: Venue, owner: User) -> None:
    """Zero-waste two-gate self-verification.

    Gate 1A validates the GSTIN/Udyam locally for free; Gate 2 tests the live
    gateway keys with a ₹1 order (₹0 charged); Gate 1B queries the optional paid
    KYC endpoint at most 3 times. An existing verification is never cleared here.

    Self-verification deliberately does NOT grant ``is_verified``: live gateway
    keys unlock direct QR/link bookings immediately, while public directory
    discovery stays behind a quick Admin approval (``/admin`` verify action).
    """
    # Anti-impersonation: a live merchant ID may be reused across one owner's
    # branches, but never across two different owner accounts.
    for key_field in ("razorpay_key_id", "gateway_merchant_id"):
        value = _clean_optional(getattr(venue, key_field, None))
        if not value:
            continue
        column = getattr(Venue, key_field)
        held_elsewhere = db.execute(
            select(Venue.id)
            .where(
                func.upper(func.trim(column)) == value.upper(),
                Venue.owner_id != owner.id,
            )
            .limit(1)
        ).first()
        if held_elsewhere is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=DUPLICATE_GATEWAY_MERCHANT_DETAIL,
            )

    # Free-slot-only venues (free consultation / pay-at-clinic) never move online
    # money, so GSTIN/Udyam and live gateway keys are irrelevant — auto-verify them.
    if _venue_has_active_facilities(db, venue.id) and not _venue_has_paid_facilities(
        db, venue.id
    ):
        venue.is_verified = True
        return

    reg_no = _clean_optional(getattr(venue, "business_reg_no", None))
    if not reg_no:
        # GSTIN/Udyam is optional: gateway keys and the venue UPI ID can still
        # be saved without forcing a registration number.
        return

    # Gate 1A — free local format/checksum validation before any network call.
    if not (is_valid_gstin(reg_no) or is_valid_udyam(reg_no)):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=INVALID_BUSINESS_REG_DETAIL,
        )

    # Anti-impersonation: a GSTIN/Udyam may be shared across one owner's branches,
    # but never across two different owner accounts.
    normalized_reg_no = reg_no.strip().upper()
    held_elsewhere = db.execute(
        select(Venue.id)
        .where(
            func.upper(func.trim(Venue.business_reg_no)) == normalized_reg_no,
            Venue.owner_id != owner.id,
        )
        .limit(1)
    ).first()
    if held_elsewhere is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=DUPLICATE_BUSINESS_REG_DETAIL,
        )

    # Self-verification still needs live gateway credentials; absent keys are not an error.
    if not _has_live_gateway_keys(venue):
        return

    # Gate 2 — free live gateway credential test (₹1 order check, ₹0 charged).
    if not _gateway_credentials_live(venue):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid live gateway credentials — please check your keys.",
        )

    if venue.is_verified:
        return

    # Gate 1B — deduplicated, rate-limited paid KYC (max 3 attempts per venue).
    if settings.KYC_API_KEY and settings.KYC_API_URL:
        attempts = int(getattr(venue, "verification_attempts", 0) or 0)
        if attempts >= MAX_VERIFICATION_ATTEMPTS:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=MAX_ATTEMPTS_DETAIL,
            )
        venue.verification_attempts = attempts + 1
        active, trade_name = _kyc_active(venue, reg_no)
        if not active:
            return
        if trade_name and not _trade_name_matches_owner(trade_name, venue, owner):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=TRADE_NAME_MISMATCH_DETAIL,
            )
        venue.verified_trade_name = trade_name

    # Live keys (and optional KYC) are confirmed, but ``is_verified`` stays admin
    # controlled so public directory listing still gets a quick Admin spot-check.
    # Direct QR/link bookings already work without it.


def _validate_payout_settings(payout_mode: str, owner_upi_id: str | None) -> None:
    if payout_mode == PAYOUT_MODE_OWNER_UPI and not owner_upi_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="owner_upi_id is required for owner_upi_manual payout mode",
        )


def _enforce_contact_phone_cooldown(venue: Venue) -> None:
    """Contact numbers are OTP-verified and may only change once every 15 days."""
    changed_at = venue.contact_phone_updated_at
    if changed_at is None:
        return
    if changed_at.tzinfo is None:
        changed_at = changed_at.replace(tzinfo=utc_now().tzinfo)
    elapsed = utc_now() - changed_at
    if elapsed < timedelta(days=CONTACT_PHONE_CHANGE_COOLDOWN_DAYS):
        remaining_days = (timedelta(days=CONTACT_PHONE_CHANGE_COOLDOWN_DAYS) - elapsed).days + 1
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Contact phone can be changed only once every 15 days. "
                f"Try again in {remaining_days} day(s)."
            ),
        )


def _require_owner(owner: User) -> None:
    if owner.role != "owner":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only owners can manage venues",
        )


def schedule_actor_name(user: User) -> str:
    """Human-readable actor stored on schedule audit rows."""
    return str(getattr(user, "full_name", None) or getattr(user, "phone", None) or "Owner")[:120]


def record_schedule_log(
    db: Session,
    *,
    venue_id: int,
    facility_id: int,
    actor_name: str,
    action_type: str,
    date_from: date | None,
    date_to: date | None,
    summary: str,
) -> FacilityScheduleLog:
    """Append one audit entry; the caller commits it with the slot mutation."""
    log = FacilityScheduleLog(
        venue_id=venue_id,
        facility_id=facility_id,
        actor_name=(actor_name or "Owner")[:120],
        action_type=action_type[:40],
        date_from=date_from,
        date_to=date_to,
        summary=summary[:255],
        created_at=utc_now(),
    )
    db.add(log)
    return log


def _generate_venue_code(db: Session) -> str:
    for _ in range(10):
        code = f"VN{secrets.randbelow(9000) + 1000}"
        exists = db.execute(select(Venue.id).where(Venue.venue_code == code)).first()
        if exists is None:
            return code
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Unable to generate a unique venue code",
    )


def _generate_gateway_order_id(db: Session) -> str:
    for _ in range(10):
        order_id = f"order_{secrets.token_hex(8)}"
        exists = db.execute(
            select(PaymentTransaction.id).where(PaymentTransaction.gateway_order_id == order_id)
        ).first()
        if exists is None:
            return order_id
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Unable to generate a unique gateway order id",
    )


def _get_owned_venue(db: Session, owner: User, venue_id: int) -> Venue:
    _require_owner(owner)
    venue = db.execute(
        select(Venue).where(Venue.id == venue_id, Venue.owner_id == owner.id)
    ).scalars().first()
    if venue is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Venue not found",
        )
    return venue



def _category_key(value: str | None) -> str:
    """Trim and collapse whitespace; empty categories are treated as one bucket."""
    return " ".join(str(value or "").split())


def _category_is_blank(category: str) -> bool:
    return not category.strip()


PRIVATE_APPOINTMENT_CATEGORIES: frozenset[str] = frozenset(
    {"CLINIC", "DENTAL", "MEDICAL", "SALON", "SPA", "CONSULTATION"}
)
APPOINTMENT_CATEGORY_KEYWORDS: tuple[str, ...] = (
    "clinic",
    "dental",
    "medical",
    "salon",
    "spa",
    "consultation",
)
SPORTS_RECREATION_CATEGORIES: frozenset[str] = frozenset(
    {"TURF", "POOL", "BADMINTON", "TENNIS", "CRICKET", "SPORTS"}
)


def default_player_joins(category: str | None) -> bool:
    """Private appointment units issue entry passes only; other units allow joins."""
    key = _category_key(category).upper()
    if key in PRIVATE_APPOINTMENT_CATEGORIES:
        return False
    if key in SPORTS_RECREATION_CATEGORIES:
        return True
    # Unknown services are treated as recreation unless the owner opts out.
    return True


def default_allow_duration_extend(category: str | None) -> bool:
    """Fixed/appointment modes do not extend by default; turf/court categories do."""
    key = _category_key(category).lower()
    if any(keyword in key for keyword in APPOINTMENT_CATEGORY_KEYWORDS):
        return False
    return True


def _active_category_rows(
    db: Session, venue_id: int, exclude_facility_id: int | None = None
) -> list[tuple[str | None, int]]:
    query = select(Facility.category, func.count(Facility.id)).where(
        Facility.venue_id == venue_id,
        Facility.is_active.is_(True),
    )
    if exclude_facility_id is not None:
        query = query.where(Facility.id != exclude_facility_id)
    rows = db.execute(query.group_by(Facility.category)).all()
    return [(row[0], int(row[1] or 0)) for row in rows]


def _active_category_count(
    db: Session, venue_id: int, exclude_facility_id: int | None = None
) -> tuple[int, set[str]]:
    """Count named categories case-insensitively and each blank-category unit separately."""
    total = 0
    named: set[str] = set()
    for category, quantity in _active_category_rows(db, venue_id, exclude_facility_id):
        key = _category_key(category)
        if not key:
            total += quantity
        else:
            named.add(key.casefold())
    return total + len(named), named


def _category_unit_count(
    db: Session, venue_id: int, category: str, exclude_facility_id: int | None = None
) -> int:
    key = _category_key(category)
    query = select(func.count(Facility.id)).where(
        Facility.venue_id == venue_id,
        Facility.is_active.is_(True),
    )
    if exclude_facility_id is not None:
        query = query.where(Facility.id != exclude_facility_id)
    if _category_is_blank(key):
        query = query.where(func.trim(Facility.category) == "")
    else:
        query = query.where(func.lower(func.trim(Facility.category)) == key.casefold())
    return int(db.scalar(query) or 0)


def _quota_limit(venue: Venue) -> int:
    return max(1, int(getattr(venue, "max_facilities", DEFAULT_CATEGORY_QUOTA) or DEFAULT_CATEGORY_QUOTA))


def _quota_unlock_price_paise(db: Session) -> int:
    """Read the category unlock fee from the plan that is active right now."""
    return int(get_current_pricing(db).additional_category_price)


def _category_quota_error(
    current_count: int, max_facilities: int, unlock_price_paise: int
) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_402_PAYMENT_REQUIRED,
        detail={
            "code": "FACILITY_QUOTA_EXCEEDED",
            "message": (
                f"Category quota reached ({current_count}/{max_facilities}). "
                f"Pay {format_rupees(unlock_price_paise)} to unlock 1 additional facility category."
            ),
            "unlock_price_paise": unlock_price_paise,
            "current_count": current_count,
            "max_facilities": max_facilities,
        },
    )


def _assert_category_quota(
    db: Session,
    venue: Venue,
    category: str,
    adding: int = 1,
    exclude_facility_id: int | None = None,
) -> None:
    current_count, named = _active_category_count(db, venue.id, exclude_facility_id)
    proposed = current_count
    key = _category_key(category)
    if _category_is_blank(key):
        proposed += adding
    elif key.casefold() not in named:
        proposed += 1
    max_facilities = _quota_limit(venue)
    if proposed > max_facilities:
        raise _category_quota_error(
            current_count, max_facilities, _quota_unlock_price_paise(db)
        )


def _assert_category_cap(
    db: Session,
    venue_id: int,
    category: str,
    adding: int = 1,
    exclude_facility_id: int | None = None,
) -> None:
    used = _category_unit_count(db, venue_id, category, exclude_facility_id)
    if used + adding > MAX_UNITS_PER_CATEGORY:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "CATEGORY_UNIT_LIMIT",
                "message": f"A category can have at most {MAX_UNITS_PER_CATEGORY} active units.",
            },
        )


def _grid_slot_price(facility: Facility, slot: Slot, slot_date: date) -> int:
    """Mirror the booking cart's exact paise price via the shared resolver."""
    return booking_pricing_service.effective_slot_price_paise(facility, slot, slot_date)


def _clean_duration_prices(value: Any) -> str | None:
    """Validate and normalize a facility's optional duration-tier price map."""
    try:
        parsed = booking_pricing_service.parse_duration_prices(value)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return booking_pricing_service.format_duration_prices(parsed)


def get_availability_grid(
    db: Session,
    venue_slug: str,
    slot_date: date,
    category: str | None = None,
) -> AvailabilityGridOut:
    """Return every active unit's slots and exact prices for one date, grouped by category."""
    venue = db.execute(
        select(Venue).where(
            func.upper(Venue.venue_code) == venue_slug.strip().upper(),
            Venue.is_paid_active.is_(True),
        )
    ).scalars().first()
    if venue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found")

    facilities = db.execute(
        select(Facility)
        .where(Facility.venue_id == venue.id, Facility.is_active.is_(True))
        .order_by(Facility.id)
    ).scalars().all()
    live_facility_ids = availability_service.facility_ids_with_upcoming_slots(
        db=db, venue_ids=[venue.id]
    )
    facilities = [facility for facility in facilities if facility.id in live_facility_ids]
    wanted = (category or "").strip().casefold()
    if wanted:
        facilities = [
            facility
            for facility in facilities
            if _category_key(getattr(facility, "category", None)).casefold() == wanted
        ]

    slots_by_facility: dict[int, list[Slot]] = {}
    active_booking_slot_ids: set[int] = set()
    facility_ids = [facility.id for facility in facilities]
    if facility_ids:
        rows = db.execute(
            select(Slot)
            .where(Slot.facility_id.in_(facility_ids), Slot.slot_date == slot_date)
            .order_by(Slot.start_time, Slot.id)
        ).scalars().all()
        for slot in rows:
            slots_by_facility.setdefault(slot.facility_id, []).append(slot)
        slot_ids = [slot.id for slot in rows]
        if slot_ids:
            # A row marked available must still not be offered when an active
            # booking/hold interval covers it (interval-overlap, not just status).
            active_booking_slot_ids = {
                int(slot_id)
                for slot_id in db.execute(
                    select(Booking.slot_id)
                    .where(
                        Booking.slot_id.in_(slot_ids),
                        func.upper(func.coalesce(Booking.status, "")).notin_(
                            ("CANCELLED", "NO_SHOW", "EXPIRED")
                        ),
                    )
                    .distinct()
                ).scalars().all()
            }

    grouped: dict[str, list[AvailabilityFacilityOut]] = {}
    for facility in facilities:
        label = (getattr(facility, "category", None) or "").strip() or "Other"
        slots_out: list[AvailabilitySlotOut] = []
        for slot in slots_by_facility.get(facility.id, []):
            expired = slot.reserved_until is not None and slot.reserved_until <= utc_now()
            available = (
                slot.status == "available" and slot.id not in active_booking_slot_ids
            ) or (slot.status == "booked" and expired)
            slots_out.append(
                AvailabilitySlotOut(
                    slot_id=slot.id,
                    start_time=slot.start_time,
                    end_time=slot.end_time,
                    available=available,
                    price_paise=_grid_slot_price(facility, slot, slot_date),
                    status="available" if available else slot.status,
                )
            )
        grouped.setdefault(label, []).append(
            AvailabilityFacilityOut(
                id=facility.id,
                name=facility.name,
                category=getattr(facility, "category", None),
                slot_duration_minutes=int(getattr(facility, "slot_duration_minutes", 60) or 60),
                booking_mode=getattr(facility, "booking_mode", "BOTH"),
                duration_prices_json=getattr(facility, "duration_prices_json", None),
                allow_duration_extend=bool(getattr(facility, "allow_duration_extend", True)),
                extension_step_minutes=getattr(facility, "extension_step_minutes", None),
                slots=slots_out,
            )
        )

    return AvailabilityGridOut(
        venue_code=venue.venue_code,
        venue_name=venue.name,
        slot_date=slot_date,
        categories=[
            AvailabilityCategoryOut(name=name, facilities=items)
            for name, items in sorted(grouped.items(), key=lambda entry: entry[0].casefold())
        ],
    )


def get_next_available_date(
    db: Session,
    venue_slug: str,
    category: str | None = None,
    facility_id: int | None = None,
) -> NextAvailableDateOut:
    """Earliest bookable date (IST) for a venue, category or single unit."""
    venue = db.execute(
        select(Venue).where(
            func.upper(Venue.venue_code) == venue_slug.strip().upper(),
            Venue.is_paid_active.is_(True),
        )
    ).scalars().first()
    if venue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found")

    earliest = availability_service.earliest_available_date(
        db=db,
        venue_id=venue.id,
        category=category,
        facility_id=facility_id,
    )
    return NextAvailableDateOut(
        venue_code=venue.venue_code,
        category=(category or "").strip() or None,
        date=earliest,
    )


def _require_paid_venue(venue: Venue) -> None:
    if not venue.is_paid_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Venue registration payment is not active",
        )


def _owner_venue_counts(db: Session, owner_id: int) -> tuple[int, int]:
    """Return (paid venues, unpaid pending venues) for an owner."""
    paid = db.scalar(
        select(func.count(Venue.id)).where(
            Venue.owner_id == owner_id,
            Venue.is_paid_active.is_(True),
        )
    )
    pending = db.scalar(
        select(func.count(Venue.id)).where(
            Venue.owner_id == owner_id,
            Venue.is_paid_active.is_(False),
        )
    )
    return int(paid or 0), int(pending or 0)


def _payment_response(payment: PaymentTransaction) -> dict[str, Any]:
    return {
        "gateway_order_id": payment.gateway_order_id,
        "amount_paise": payment.amount_paise,
        "status": payment.status,
        "purpose": payment.purpose,
    }


def record_consent(db: Session, user: User, version: str) -> dict[str, str]:
    user.consent_accepted_at = utc_now()
    user.privacy_policy_version = version
    db.add(user)
    db.commit()
    db.refresh(user)
    return {"message": "Consent recorded successfully"}


def erase_user_data(db: Session, user: User) -> dict[str, str]:
    user.phone = f"deleted_{user.id}"
    user.full_name = None
    user.hashed_password = None
    user.is_active = False
    db.add(user)
    if user.role == "owner":
        # Take the owner's venues offline while keeping payment/booking audit rows intact.
        venues = db.execute(select(Venue).where(Venue.owner_id == user.id)).scalars().all()
        for venue in venues:
            venue.is_paid_active = False
            db.add(venue)
    db.commit()
    db.refresh(user)
    return {"message": "User data erased successfully"}


EXTRA_VENUE_PURPOSE = "extra_venue_unlock"


def create_venue(db: Session, owner: User, payload: VenueCreate) -> Venue:
    _require_owner(owner)
    _reject_external_urls(
        _clean_optional(getattr(payload, "about_text", None)),
        _clean_optional(getattr(payload, "house_rules", None)),
    )
    subscription_service.assert_can_add_venue(db, owner)
    paid_count, pending_count = _owner_venue_counts(db, owner.id)
    if pending_count > 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Complete payment for your pending venue before creating another one",
        )

    plan = get_current_pricing(db)
    _, included_quota = venue_fee_and_quota(plan, paid_count)
    # Every new venue starts with 1 included category (strict pay-before-usage).
    included_quota = max(1, int(included_quota or 1))
    is_extra_venue = paid_count >= 1
    extra_venue_payment: PaymentTransaction | None = None
    if is_extra_venue:
        extra_venue_payment = db.execute(
            select(PaymentTransaction)
            .where(
                PaymentTransaction.user_id == owner.id,
                PaymentTransaction.venue_id.is_(None),
                PaymentTransaction.purpose == EXTRA_VENUE_PURPOSE,
                PaymentTransaction.status == "paid",
            )
            .order_by(PaymentTransaction.id.desc())
            .with_for_update()
        ).scalars().first()
        if extra_venue_payment is None:
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail={
                    "code": "EXTRA_VENUE_PAYMENT_REQUIRED",
                    "message": f"Pay ₹{int(plan.additional_venue_price) // 100:,} to add another venue before creating it.",
                    "amount_paise": int(plan.additional_venue_price),
                    "purpose": EXTRA_VENUE_PURPOSE,
                },
            )
    owner_upi_id = _clean_optional(payload.owner_upi_id)
    _validate_payout_settings(payload.payout_mode, owner_upi_id)
    contact_phone = _clean_optional(getattr(payload, "contact_phone", None)) or owner.phone
    venue = Venue(
        owner_id=owner.id,
        name=payload.name,
        venue_code=_generate_venue_code(db),
        address=payload.address,
        city=payload.city,
        latitude=payload.latitude,
        longitude=payload.longitude,
        google_maps_url=_clean_optional(payload.google_maps_url),
        business_category=_clean_optional(payload.business_category),
        registration_number=_clean_optional(payload.registration_number),
        about_text=_clean_optional(getattr(payload, "about_text", None)),
        gstin=_clean_optional(getattr(payload, "gstin", None)),
        venue_type=getattr(payload, "venue_type", None),
        photos_json=(
            json.dumps(payload.photos_json)
            if getattr(payload, "photos_json", None)
            else None
        ),
        house_rules=_clean_optional(getattr(payload, "house_rules", None)),
        is_verified=False,
        contact_phone=contact_phone,
        payout_mode=payload.payout_mode,
        gateway_linked_account_id=_clean_optional(
            getattr(payload, "razorpay_account_id", None)
        )
        or _clean_optional(payload.gateway_linked_account_id),
        owner_upi_id=_clean_optional(getattr(payload, "upi_id", None)) or owner_upi_id,
        razorpay_account_id=_clean_optional(getattr(payload, "razorpay_account_id", None)),
        razorpay_key_id=_clean_optional(getattr(payload, "razorpay_key_id", None)),
        razorpay_key_secret=_clean_optional(getattr(payload, "razorpay_key_secret", None)),
        upi_id=_clean_optional(getattr(payload, "upi_id", None)),
        upi_payee_name=_clean_optional(getattr(payload, "upi_payee_name", None)),
        payment_mode=getattr(payload, "payment_mode", "BOTH") or "BOTH",
        business_reg_no=_clean_optional(getattr(payload, "business_reg_no", None)),
        payment_gateway=getattr(payload, "payment_gateway", "razorpay") or "razorpay",
        gateway_merchant_id=_clean_optional(getattr(payload, "gateway_merchant_id", None)),
        gateway_secret_key=_clean_optional(getattr(payload, "gateway_secret_key", None)),
        cancellation_cutoff_hours=int(getattr(payload, "cancellation_cutoff_hours", 12) or 0)
        if getattr(payload, "cancellation_cutoff_hours", 12) is not None
        else 12,
        max_free_bookings_per_day=int(getattr(payload, "max_free_bookings_per_day", 1) or 0)
        if getattr(payload, "max_free_bookings_per_day", 1) is not None
        else 1,
        is_paid_active=False,
        included_facilities_quota=included_quota,
        paid_extra_facilities=0,
        max_facilities=1,
    )
    _apply_verification_details(db, venue, owner)
    db.add(venue)
    db.flush()
    if extra_venue_payment is not None:
        # Consume the one-time extra-venue unlock on the venue being created.
        extra_venue_payment.venue_id = venue.id
        db.add(extra_venue_payment)
    db.commit()
    db.refresh(venue)
    _notify_admin_phone(
        f"EzziBook SA Alert: New venue created '{venue.name}' (owner #{owner.id}, venue #{venue.id}, {venue.city})."
    )
    return venue


def request_contact_phone_otp(
    db: Session, owner: User, venue_id: int, phone: str
) -> dict[str, Any]:
    """Send an OTP to the proposed venue contact number."""
    venue = _get_owned_venue(db=db, owner=owner, venue_id=venue_id)
    _enforce_contact_phone_cooldown(venue)
    return auth_service.request_otp(
        db=db,
        phone=normalize_phone(phone),
        purpose=auth_service.CONTACT_PHONE_OTP_PURPOSE,
    )


def update_venue(db: Session, owner: User, venue_id: int, payload: VenueUpdate) -> Venue:
    """Update owner-provided venue details; the generated venue_code is immutable."""
    venue = _get_owned_venue(db=db, owner=owner, venue_id=venue_id)
    data = payload.model_dump(exclude_unset=True)
    otp_code = data.pop("contact_phone_otp", None)
    for field_name in (
        "gateway_linked_account_id",
        "owner_upi_id",
        "google_maps_url",
        "business_category",
        "registration_number",
        "about_text",
        "gstin",
        "house_rules",
        "razorpay_account_id",
        "razorpay_key_id",
        "upi_id",
        "upi_payee_name",
        "business_reg_no",
        "gateway_merchant_id",
    ):
        if field_name in data:
            data[field_name] = _clean_optional(data[field_name])

    for policy_field in ("cancellation_cutoff_hours", "max_free_bookings_per_day"):
        if policy_field in data and data[policy_field] is None:
            data.pop(policy_field)

    if "payment_gateway" in data and data["payment_gateway"] is None:
        data.pop("payment_gateway")

    # A blank secret in the owner form means "keep the saved secret".
    for secret_field in ("razorpay_key_secret", "gateway_secret_key"):
        if secret_field in data:
            secret = _clean_optional(data[secret_field])
            if secret is None:
                data.pop(secret_field)
            else:
                data[secret_field] = secret

    # Anti-phishing: descriptions and rules must not carry external links.
    for text_field in ("about_text", "house_rules"):
        if text_field in data:
            _reject_external_urls(data[text_field])

    if "photos_json" in data:
        photos = data["photos_json"] or []
        if len(photos) > MAX_VENUE_PHOTOS:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="A venue can have at most 5 photos",
            )
        data["photos_json"] = json.dumps(photos) if photos else None

    if "contact_phone" in data:
        data["contact_phone"] = _clean_optional(data["contact_phone"]) or owner.phone

    if "upi_id" in data and "owner_upi_id" not in data:
        data["owner_upi_id"] = data["upi_id"]
    if "razorpay_account_id" in data and "gateway_linked_account_id" not in data:
        data["gateway_linked_account_id"] = data["razorpay_account_id"]
    if "payout_mode" not in data and ("upi_id" in data or "razorpay_key_id" in data):
        key_id = data.get("razorpay_key_id", venue.razorpay_key_id)
        upi_id = data.get("upi_id", venue.upi_id)
        data["payout_mode"] = (
            PAYOUT_MODE_OWNER_UPI if upi_id and not key_id else PAYOUT_MODE_GATEWAY_DIRECT
        )

    merged_mode = data.get("payout_mode", venue.payout_mode)
    merged_upi_id = data.get("owner_upi_id", data.get("upi_id", venue.upi_id))
    _validate_payout_settings(merged_mode, merged_upi_id)

    requested_contact = data.get("contact_phone")
    contact_changed = "contact_phone" in data and (
        normalize_phone(requested_contact or "")
        != normalize_phone(venue.contact_phone or "")
    )
    if contact_changed:
        _enforce_contact_phone_cooldown(venue)
        if not otp_code:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="OTP is required to change the venue contact phone",
            )
        auth_service.consume_otp(
            db=db,
            phone=requested_contact or owner.phone,
            code=otp_code,
            purpose=auth_service.CONTACT_PHONE_OTP_PURPOSE,
        )
        venue.contact_phone_updated_at = utc_now()

    for field, value in data.items():
        setattr(venue, field, value)
    if not venue.contact_phone:
        venue.contact_phone = owner.phone
    _reset_verification_on_change(venue, data)
    _apply_verification_details(db, venue, owner)
    db.add(venue)
    db.commit()
    db.refresh(venue)
    return venue


def apply_payment_settings(
    db: Session, owner: User, payload: VenuePaymentSettingsUpdate
) -> PaymentSettingsUpdateOut:
    """Save one venue's payment settings and optionally copy them to all venues."""
    _require_owner(owner)
    if payload.apply_to_all_venues:
        venues = list(
            db.execute(
                select(Venue).where(Venue.owner_id == owner.id).order_by(Venue.id)
            ).scalars().all()
        )
    else:
        venues = [_get_owned_venue(db=db, owner=owner, venue_id=payload.venue_id)]

    data = payload.model_dump(
        exclude_unset=True,
        exclude={"venue_id", "apply_to_all_venues"},
    )
    cleaned = _normalize_direct_payment_fields(data)
    for venue in venues:
        _apply_direct_payment_fields(venue, cleaned)
        _reset_verification_on_change(venue, cleaned)
        _apply_verification_details(db, venue, owner)
    db.add_all(venues)
    db.commit()
    for venue in venues:
        db.refresh(venue)
    return PaymentSettingsUpdateOut(
        updated_count=len(venues),
        venues=[VenueOut.model_validate(venue, from_attributes=True) for venue in venues],
    )


def initiate_venue_registration_payment(
    db: Session,
    owner: User,
    venue_id: int,
) -> dict[str, Any]:
    """Price the registration from the current plan, never from client input."""
    venue = _get_owned_venue(db=db, owner=owner, venue_id=venue_id)
    if venue.is_paid_active:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Venue registration payment is already active",
        )

    paid_count, _ = _owner_venue_counts(db, owner.id)
    plan = get_current_pricing(db)
    amount_paise, included_quota = venue_fee_and_quota(plan, paid_count)

    # Store the quoted capacity on the venue so mock confirmation can activate it.
    venue.included_facilities_quota = included_quota
    payment = PaymentTransaction(
        user_id=owner.id,
        venue_id=venue.id,
        purpose=OWNER_REGISTRATION_PURPOSE,
        gateway_order_id=_generate_gateway_order_id(db),
        amount_paise=amount_paise,
        included_facilities_quota=included_quota,
        plan_id=plan.id,
        status="created",
    )
    db.add(venue)
    db.add(payment)
    db.commit()
    db.refresh(payment)
    return _payment_response(payment)


def initiate_extra_facility_payment(
    db: Session,
    owner: User,
    venue_id: int,
) -> dict[str, Any]:
    """Charge the current per-slot fee to unlock one more facility for a venue."""
    venue = _get_owned_venue(db=db, owner=owner, venue_id=venue_id)
    _require_paid_venue(venue)
    plan: PlatformPricingPlan = get_current_pricing(db)

    payment = PaymentTransaction(
        user_id=owner.id,
        venue_id=venue.id,
        purpose=EXTRA_FACILITY_PURPOSE,
        gateway_order_id=_generate_gateway_order_id(db),
        amount_paise=plan.additional_category_price,
        status="created",
    )
    db.add(payment)
    db.commit()
    db.refresh(payment)
    return _payment_response(payment)


def _auto_invoice_for_venue_payment(
    db: Session,
    payment: PaymentTransaction,
    *,
    purpose: str,
    description: str,
) -> None:
    """Issue the GST invoice for a registration / extra-slot payment once paid."""
    venue = db.get(Venue, payment.venue_id) if payment.venue_id is not None else None
    owner = db.get(User, payment.user_id)
    if venue is None or owner is None:
        return
    candidates = (
        (getattr(venue, "gstin", None) or "").strip(),
        (venue.registration_number or "").strip(),
        (getattr(owner, "gstin", None) or "").strip(),
    )
    gstin = next(
        (value.upper() for value in candidates if is_valid_gstin(value)), None
    )
    invoice_service.issue_invoice(
        db,
        recipient_legal_name=(owner.full_name or "").strip() or owner.phone,
        purpose=purpose,
        amount_paise=int(payment.amount_paise),
        venue=venue,
        recipient_gstin=gstin,
        recipient_state_code=gstin[:2] if gstin else None,
        recipient_address=venue.address,
        description=description,
        payment_id=payment.id,
        # The charged amount is what the owner paid, so the invoice total must
        # match it (GST is back-calculated, exactly like a subscription renewal).
        gst_inclusive=True,
    )


def confirm_mock_payment(db: Session, gateway_order_id: str) -> dict[str, Any]:
    if settings.APP_ENV not in {"dev", "test"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Mock payments are only available in dev/test",
        )

    payment = db.execute(
        select(PaymentTransaction).where(PaymentTransaction.gateway_order_id == gateway_order_id)
    ).scalars().first()
    if payment is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Payment transaction not found",
        )

    if payment.status == "paid":
        return _payment_response(payment)

    if payment.purpose in {SLOT_BOOKING_PURPOSE, RESCHEDULE_TOPUP_PURPOSE}:
        finalize_paid_transaction(
            db=db,
            gateway_order_id=payment.gateway_order_id,
            gateway_payment_id=payment.gateway_payment_id or f"pay_{secrets.token_hex(8)}",
        )
        db.commit()
        db.refresh(payment)
        return _payment_response(payment)

    payment.status = "paid"
    if payment.gateway_payment_id is None:
        payment.gateway_payment_id = f"pay_{secrets.token_hex(8)}"

    if payment.purpose == OWNER_REGISTRATION_PURPOSE and payment.venue_id is not None:
        venue = db.get(Venue, payment.venue_id)
        if venue is not None:
            venue.is_paid_active = True
            if payment.included_facilities_quota is not None:
                venue.included_facilities_quota = payment.included_facilities_quota
            db.add(venue)
            owner = db.get(User, payment.user_id)
            if owner is not None:
                # Paying the first registration starts the 30-day billing cycle so
                # Billing & GST and the venue share one active paid period.
                now = utc_now()
                current_end = subscription_service.subscription_period_end(owner)
                if current_end is None or current_end < now:
                    owner.subscription_ends_at = now + timedelta(
                        days=subscription_service.SUBSCRIPTION_PERIOD_DAYS
                    )
                    owner.last_reminder_stage = None
                    owner.last_reminder_sent_at = None
                    owner.last_reminder_period_end = None
                # The quoted registration price is the plan the owner just paid,
                # so Billing & GST does not ask them to accept it again.
                if payment.plan_id is not None:
                    owner.accepted_pricing_plan_id = payment.plan_id
                db.add(owner)
            _auto_invoice_for_venue_payment(
                db,
                payment,
                purpose="VENUE_REGISTRATION",
                description=f"Venue registration - {venue.name}",
            )
    elif payment.purpose == EXTRA_FACILITY_PURPOSE and payment.venue_id is not None:
        venue = db.get(Venue, payment.venue_id)
        if venue is not None:
            venue.paid_extra_facilities += 1
            # Legacy extra-slot purchases also unlock one category on the new quota model.
            venue.max_facilities = _quota_limit(venue) + 1
            db.add(venue)
            _auto_invoice_for_venue_payment(
                db,
                payment,
                purpose="EXTRA_FACILITY",
                description="Additional facility slot",
            )

    db.add(payment)
    db.commit()
    db.refresh(payment)
    return _payment_response(payment)


def add_facility(db: Session, owner: User, venue_id: int, payload: FacilityCreate) -> Facility:
    venue = staff_service.require_managed_venue(db=db, user=owner, venue_id=venue_id)
    _require_paid_venue(venue)
    _reject_external_urls(_clean_optional(payload.name))

    category = _clean_optional(getattr(payload, "category", None)) or ""
    _assert_category_quota(db, venue, category)
    _assert_category_cap(db, venue.id, category)

    allow_extend = (
        bool(payload.allow_duration_extend)
        if getattr(payload, "allow_duration_extend", None) is not None
        else default_allow_duration_extend(
            category or _category_key(getattr(payload, "sport_or_category", None))
        )
    )
    ext_step = getattr(payload, "extension_step_minutes", None)
    facility = Facility(
        venue_id=venue.id,
        name=payload.name,
        sport_or_category=payload.sport_or_category,
        category=category or None,
        is_paid_booking=payload.is_paid_booking,
        price_per_slot_paise=payload.price_per_slot_paise,
        slot_duration_minutes=payload.slot_duration_minutes,
        payment_mode=getattr(payload, "payment_mode", "BOTH") or "BOTH",
        weekend_price=getattr(payload, "weekend_price", None),
        duration_prices_json=_clean_duration_prices(
            getattr(payload, "duration_prices_json", None)
        ),
        is_active=True,
        allow_player_joins=(
            bool(payload.allow_player_joins)
            if payload.allow_player_joins is not None
            else default_player_joins(category)
        ),
        allow_duration_extend=allow_extend,
        extension_step_minutes=int(ext_step) if ext_step is not None else None,
    )
    db.add(facility)
    _refresh_free_only_verification(db, venue)
    db.commit()
    db.refresh(facility)
    return facility


def bulk_create_facilities(
    db: Session, owner: User, venue_id: int, payload: FacilityBulkCreate
) -> list[Facility]:
    """Create `count` numbered units atomically, with the same quota guard as single adds."""
    is_paid = bool(payload.is_paid)
    price_per_slot = int(payload.price_per_slot)
    if is_paid and price_per_slot <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Enter a price greater than ₹0 or uncheck Paid for free units.",
        )
    if not is_paid:
        price_per_slot = 0

    _reject_external_urls(payload.unit_prefix)
    venue = staff_service.require_managed_venue(db=db, user=owner, venue_id=venue_id)
    _require_paid_venue(venue)

    category = _category_key(payload.category)
    count = max(1, min(MAX_UNITS_PER_CATEGORY, int(payload.count)))
    _assert_category_quota(db, venue, category, adding=count)
    _assert_category_cap(db, venue.id, category, adding=count)
    allow_extend = bool(payload.allow_extension)
    extension_step = payload.extension_increment_mins

    prefix = payload.unit_prefix.strip()
    facilities: list[Facility] = []
    for offset in range(count):
        facilities.append(
            Facility(
                venue_id=venue.id,
                name=f"{prefix} {payload.start_number + offset}",
                sport_or_category=category,
                category=category,
                is_paid_booking=is_paid,
                price_per_slot_paise=price_per_slot,
                slot_duration_minutes=payload.slot_duration_minutes,
                payment_mode="BOTH",
                is_active=True,
                allow_player_joins=default_player_joins(category),
                allow_duration_extend=allow_extend,
                extension_step_minutes=(
                    int(extension_step) if extension_step is not None else None
                ),
            )
        )
    db.add_all(facilities)
    _refresh_free_only_verification(db, venue)
    db.commit()
    for facility in facilities:
        db.refresh(facility)
    return facilities


def bulk_update_category(
    db: Session,
    owner: User,
    venue_id: int,
    payload: CategoryBulkUpdate,
) -> CategoryBulkUpdateOut:
    """Apply pricing/rules to every active unit in one category.

    A price change can also pin the effective price onto future AVAILABLE slots
    so units that were generated as Free immediately sell at the new price.
    """
    venue = staff_service.require_managed_venue(db=db, user=owner, venue_id=venue_id)
    _require_paid_venue(venue)

    category_key = _category_key(payload.category)
    if _category_is_blank(category_key):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Choose a category to update",
        )

    data = payload.model_dump(exclude_unset=True)
    facilities = list(
        db.execute(
            select(Facility)
            .where(
                Facility.venue_id == venue.id,
                Facility.is_active.is_(True),
                func.lower(func.trim(Facility.category)) == category_key.casefold(),
            )
            .with_for_update()
            .order_by(Facility.id)
        ).scalars().all()
    )
    if not facilities:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No active facilities found in this category",
        )

    requested_price = data.get("price_per_slot")
    explicit_paid = data.get("is_paid_booking")
    # Naming a positive price is an explicit switch from Free to Paid.
    resulting_paid = (
        explicit_paid
        if explicit_paid is not None
        else (True if requested_price is not None and requested_price > 0 else None)
    )
    for facility in facilities:
        final_price = (
            int(requested_price)
            if requested_price is not None
            else int(facility.price_per_slot_paise or 0)
        )
        final_paid = resulting_paid if resulting_paid is not None else bool(facility.is_paid_booking)
        if final_paid and final_price <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Enter a price greater than ₹0 or uncheck Paid for free units.",
            )

    for facility in facilities:
        if "price_per_slot" in data and requested_price is not None:
            facility.price_per_slot_paise = int(requested_price)
        if "weekend_price_per_slot" in data:
            weekend = data["weekend_price_per_slot"]
            facility.weekend_price = Decimal(weekend) if weekend is not None else None
        if data.get("slot_duration_minutes") is not None:
            facility.slot_duration_minutes = int(data["slot_duration_minutes"])
        if data.get("booking_mode"):
            facility.payment_mode = BOOKING_MODE_TO_PAYMENT_MODE[str(data["booking_mode"])]
        if resulting_paid is not None:
            facility.is_paid_booking = resulting_paid
        if data.get("allow_player_joins") is not None:
            facility.allow_player_joins = bool(data["allow_player_joins"])
        if data.get("allow_duration_extend") is not None:
            facility.allow_duration_extend = bool(data["allow_duration_extend"])
        if "extension_step_minutes" in data:
            step = data.get("extension_step_minutes")
            facility.extension_step_minutes = int(step) if step is not None else None
        db.add(facility)

    changed: list[str] = []
    if "price_per_slot" in data and requested_price is not None:
        changed.append(f"Price {format_rupees(int(requested_price))}")
    if "weekend_price_per_slot" in data:
        weekend = data["weekend_price_per_slot"]
        changed.append("Weekend cleared" if weekend is None else f"Weekend {format_rupees(int(weekend))}")
    if data.get("slot_duration_minutes") is not None:
        changed.append(f"Duration {int(data['slot_duration_minutes'])}m")
    if data.get("booking_mode"):
        changed.append(f"Booking {data['booking_mode']}")
    if resulting_paid is not None:
        changed.append("Paid" if resulting_paid else "Free")
    if data.get("allow_player_joins") is not None:
        changed.append("Joins on" if data["allow_player_joins"] else "Joins off")
    if data.get("allow_duration_extend") is not None:
        changed.append("Extend on" if data["allow_duration_extend"] else "Extend off")
    if "extension_step_minutes" in data:
        step = data.get("extension_step_minutes")
        changed.append(f"Extend step {int(step)}m" if step is not None else "Extend step default")
    summary = "Category bulk edit: " + (", ".join(changed) or "no field changes")

    today = _ist_today()
    for facility in facilities:
        record_schedule_log(
            db,
            venue_id=venue.id,
            facility_id=facility.id,
            actor_name=schedule_actor_name(owner),
            action_type="PRICE_UPDATED",
            date_from=today,
            date_to=None,
            summary=summary,
        )

    price_changed = "price_per_slot" in data or "weekend_price_per_slot" in data
    updated_slot_count = 0
    if price_changed and payload.update_existing_available_slots:
        facilities_by_id = {facility.id: facility for facility in facilities}
        slots = db.execute(
            select(Slot)
            .where(
                Slot.facility_id.in_(list(facilities_by_id)),
                Slot.slot_date >= today,
                func.upper(Slot.status) == "AVAILABLE",
            )
            .with_for_update()
            .order_by(Slot.id)
        ).scalars().all()
        for slot in slots:
            facility = facilities_by_id[int(slot.facility_id)]
            if not facility.is_paid_booking:
                effective_price = 0
            elif slot.slot_date.weekday() >= 5 and facility.weekend_price is not None:
                effective_price = max(0, int(facility.weekend_price))
            else:
                effective_price = max(0, int(facility.price_per_slot_paise or 0))
            slot.custom_price_paise = effective_price
            db.add(slot)
            updated_slot_count += 1

    _refresh_free_only_verification(db, venue)
    db.commit()
    return CategoryBulkUpdateOut(
        updated_unit_count=len(facilities),
        updated_available_slot_count=updated_slot_count,
    )


def _platform_gateway_config(db: Session) -> dict[str, str]:
    from app.models.platform_setting import PlatformSetting

    def _s(key: str, default: str = "") -> str:
        row = db.execute(select(PlatformSetting).where(PlatformSetting.key == key)).scalars().first()
        return (row.value if row is not None and row.value is not None else default) or default

    gateway_env = (_s("gateway_env", "sandbox") or "sandbox").strip().lower()
    if gateway_env not in ("sandbox", "prod"):
        gateway_env = "sandbox"
    return {
        "gateway_env": gateway_env,
        "cashfree_app_id": _s("cashfree_app_id", "").strip(),
        "cashfree_secret_key": _s("cashfree_secret_key", "").strip(),
        "razorpay_key_id": _s("razorpay_key_id", settings.RAZORPAY_KEY_ID or "").strip(),
        "razorpay_key_secret": _s("razorpay_key_secret", settings.RAZORPAY_KEY_SECRET or "").strip(),
        "phonepe_merchant_id": _s("phonepe_merchant_id", "").strip(),
        "phonepe_salt_key": _s("phonepe_salt_key", "").strip(),
        "phonepe_salt_index": _s("phonepe_salt_index", "1").strip() or "1",
    }


def _platform_payment_offline() -> bool:
    env = (settings.APP_ENV or "").strip().lower()
    return env in {"dev", "test"} or bool(os.environ.get("PYTEST_CURRENT_TEST"))


def create_quota_unlock_order(
    db: Session, owner: User, venue_id: int, *, purpose: str = QUOTA_UNLOCK_PURPOSE, amount_paise: int | None = None
) -> dict[str, Any]:
    """Create (or reuse) a platform-gateway order for a paid unlock; fall back to manual UPI only when no gateway is configured.

    venue_id==0 is a special sentinel for extra-venue unlock (2nd/3rd venue fee).
    """
    if int(venue_id) == 0 and purpose == QUOTA_UNLOCK_PURPOSE:
        return create_extra_venue_unlock_order(db, owner)
    venue = _get_owned_venue(db=db, owner=owner, venue_id=venue_id)
    _require_paid_venue(venue)
    full_monthly_paise = _quota_unlock_price_paise(db) if purpose == QUOTA_UNLOCK_PURPOSE else int(amount_paise or 0)
    if purpose != QUOTA_UNLOCK_PURPOSE and full_monthly_paise <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid unlock amount")
    unlock_price_paise = full_monthly_paise
    remaining_days: int | None = None
    renewal_date: str | None = None
    if purpose == QUOTA_UNLOCK_PURPOSE:
        sub_end = getattr(owner, "subscription_ends_at", None)
        now = utc_now()
        if sub_end is not None:
            sub_end = sub_end if sub_end.tzinfo is not None else sub_end.replace(tzinfo=timezone.utc)
            if sub_end > now:
                remaining_days = max(1, min(30, math.ceil((sub_end - now).total_seconds() / 86400)))
                renewal_date = sub_end.date().isoformat()
                if remaining_days < 30:
                    unlock_price_paise = max(10000, int(round(full_monthly_paise * remaining_days / 30)))

    pending = db.execute(
        select(PaymentTransaction)
        .where(
            PaymentTransaction.venue_id == venue.id,
            PaymentTransaction.user_id == owner.id,
            PaymentTransaction.purpose == purpose,
            PaymentTransaction.status == "created",
        )
        .order_by(PaymentTransaction.id.desc())
    ).scalars().first()
    if pending is not None:
        # Cashfree session IDs are not stored; create a fresh order instead of reusing.
        # Also refresh if the pro-rated amount changed for the current cycle.
        stale_manual = False
        if str(pending.gateway_order_id or "").startswith("manual_") and not _platform_payment_offline():
            _cfg = _platform_gateway_config(db)
            stale_manual = bool(
                (_cfg["cashfree_app_id"] and _cfg["cashfree_secret_key"])
                or (_cfg["razorpay_key_id"] and _cfg["razorpay_key_secret"])
                or (_cfg.get("phonepe_merchant_id") and _cfg.get("phonepe_salt_key"))
            )
        if str(pending.gateway_order_id or "").startswith("cfquota_") or int(pending.amount_paise or 0) != int(unlock_price_paise) or stale_manual:
            pending.status = "expired"
            db.add(pending)
            db.flush()
        else:
            result = _quota_order_response(pending, db)
            result.update({
                "order_id": pending.gateway_order_id,
                "full_monthly_paise": full_monthly_paise,
                "remaining_days": remaining_days,
                "renewal_date": renewal_date,
            })
            if result.get("gateway") == "razorpay":
                result["key_id"] = result.get("razorpay_key_id")
            return result

    cfg = _platform_gateway_config(db)
    gateway_env = cfg["gateway_env"]
    is_prod = gateway_env == "prod"
    order_id = f"manual_quota_{uuid.uuid4().hex[:16]}"
    gateway = "manual_upi"
    gateway_mode = "production" if is_prod else "sandbox"
    payment_session_id: str | None = None
    razorpay_order_id: str | None = None
    razorpay_key_id: str | None = None
    phonepe_redirect_url: str | None = None

    if not _platform_payment_offline():
        # Prefer Cashfree when configured, then Razorpay, then PhonePe. No manual fallback when a gateway is configured.
        cf_id = cfg["cashfree_app_id"]
        cf_secret = cfg["cashfree_secret_key"]
        rz_id = cfg["razorpay_key_id"]
        rz_secret = cfg["razorpay_key_secret"]
        pp_mid = cfg.get("phonepe_merchant_id", "")
        pp_key = cfg.get("phonepe_salt_key", "")
        pp_index = cfg.get("phonepe_salt_index", "1")
        if cf_id and cf_secret:
            base = "https://sandbox.cashfree.com/pg" if gateway_env == "sandbox" else "https://api.cashfree.com/pg"
            cf_order_id = f"cfquota_{venue.id}_{secrets.token_hex(6)}"
            response = httpx.post(
                f"{base}/orders",
                headers={
                    "x-api-version": "2023-08-01",
                    "x-client-id": cf_id,
                    "x-client-secret": cf_secret,
                    "Content-Type": "application/json",
                },
                json={
                    "order_id": cf_order_id,
                    "order_amount": int(unlock_price_paise) / 100,
                    "order_currency": "INR",
                    "customer_details": {"customer_id": f"owner_{owner.id}", "customer_phone": (owner.phone or "9999999999").strip()},
                    "order_note": f"EzziBook quota unlock venue {venue.id}",
                },
                timeout=10,
            )
            response.raise_for_status()
            data = response.json() if response.content else {}
            session_id = str(data.get("payment_session_id") or "").strip() or None
            if not session_id:
                raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Cashfree did not return a payment session.")
            order_id = cf_order_id
            gateway = "cashfree"
            payment_session_id = session_id
        elif rz_id and rz_secret:
            response = httpx.post(
                f"{settings.RAZORPAY_API_URL.rstrip('/')}/orders",
                auth=(rz_id, rz_secret),
                json={
                    "amount": unlock_price_paise,
                    "currency": "INR",
                    "receipt": f"quota_{venue.id}_{secrets.token_hex(4)}",
                    "notes": {"venue_id": str(venue.id), "purpose": purpose},
                },
                timeout=10,
            )
            response.raise_for_status()
            order_id = str(response.json()["id"])
            gateway = "razorpay"
            razorpay_order_id = order_id
            razorpay_key_id = rz_id
        elif pp_mid and pp_key:
            phonepe_base = "https://api-preprod.phonepe.com/apis/pg-sandbox" if gateway_env == "sandbox" else "https://api.phonepe.com/apis/hermes"
            pp_order_id = f"ppquota_{venue.id}_{secrets.token_hex(6)}"
            payload = {
                "merchantId": pp_mid,
                "merchantTransactionId": pp_order_id,
                "merchantUserId": f"owner_{owner.id}",
                "amount": int(unlock_price_paise),
                "redirectUrl": f"{settings.FRONTEND_BASE_URL.rstrip('/')}/owner?quota_unlock=1&order_id={pp_order_id}&venue_id={venue.id}",
                "redirectMode": "REDIRECT",
                "callbackUrl": f"{settings.FRONTEND_BASE_URL.rstrip('/')}/payments/phonepe/webhook",
                "paymentInstrument": {"type": "PAY_PAGE"},
            }
            import base64, json as _json
            encoded = base64.b64encode(_json.dumps(payload).encode("utf-8")).decode("utf-8")
            checksum = hashlib.sha256(f"{encoded}/pg/v1/pay{pp_key}".encode("utf-8")).hexdigest() + f"###{pp_index}"
            resp = httpx.post(
                f"{phonepe_base}/pg/v1/pay",
                headers={"Content-Type": "application/json", "X-VERIFY": checksum, "accept": "application/json"},
                json={"request": encoded},
                timeout=10,
            )
            resp.raise_for_status()
            data_pp = resp.json() if resp.content else {}
            redirect_url = (((data_pp.get("data") or {}).get("instrumentResponse") or {}).get("redirectInfo") or {}).get("url")
            if not redirect_url:
                raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="PhonePe did not return a checkout URL.")
            order_id = pp_order_id
            gateway = "phonepe"
            phonepe_redirect_url = str(redirect_url)

    payment = PaymentTransaction(
        user_id=owner.id,
        venue_id=venue.id,
        purpose=purpose,
        gateway_order_id=order_id,
        amount_paise=unlock_price_paise,
        status="created",
    )
    db.add(payment)
    db.commit()
    db.refresh(payment)
    result = _quota_order_response(payment, db)
    # Enrich with gateway fields for multi-gateway frontend handling.
    if gateway == "cashfree" and payment_session_id:
        result.update({"mode": "cashfree", "gateway": "cashfree", "payment_session_id": payment_session_id, "gateway_mode": gateway_mode, "order_id": order_id})
    elif gateway == "razorpay":
        result.update({"mode": "razorpay", "gateway": "razorpay", "razorpay_order_id": razorpay_order_id or payment.gateway_order_id, "razorpay_key_id": razorpay_key_id or result.get("razorpay_key_id"), "key_id": razorpay_key_id or result.get("razorpay_key_id"), "order_id": order_id})
    elif gateway == "phonepe" and phonepe_redirect_url:
        result.update({"mode": "phonepe", "gateway": "phonepe", "redirect_url": phonepe_redirect_url, "gateway_mode": gateway_mode, "order_id": order_id})
    result.update({
        "amount_paise": int(unlock_price_paise),
        "full_monthly_paise": full_monthly_paise,
        "remaining_days": remaining_days,
        "renewal_date": renewal_date,
    })
    return result


def create_extra_venue_unlock_order(db: Session, owner: User) -> dict[str, Any]:
    """Platform-gateway order for paying the additional-venue fee before creating a 2nd+ venue."""
    _require_owner(owner)
    plan = get_current_pricing(db)
    full_monthly_paise = int(plan.additional_venue_price)
    amount = full_monthly_paise
    remaining_days: int | None = None
    renewal_date: str | None = None
    sub_end = getattr(owner, "subscription_ends_at", None)
    now = utc_now()
    if sub_end is not None:
        sub_end = sub_end if sub_end.tzinfo is not None else sub_end.replace(tzinfo=timezone.utc)
        if sub_end > now:
            remaining_days = max(1, min(30, math.ceil((sub_end - now).total_seconds() / 86400)))
            renewal_date = sub_end.date().isoformat()
            if remaining_days < 30:
                amount = max(10000, int(round(full_monthly_paise * remaining_days / 30)))

    pending = db.execute(
        select(PaymentTransaction)
        .where(
            PaymentTransaction.user_id == owner.id,
            PaymentTransaction.venue_id.is_(None),
            PaymentTransaction.purpose == EXTRA_VENUE_PURPOSE,
            PaymentTransaction.status == "created",
        )
        .order_by(PaymentTransaction.id.desc())
    ).scalars().first()
    if pending is not None:
        stale_manual = False
        if str(pending.gateway_order_id or "").startswith("manual_") and not _platform_payment_offline():
            _cfg = _platform_gateway_config(db)
            stale_manual = bool(
                (_cfg["cashfree_app_id"] and _cfg["cashfree_secret_key"])
                or (_cfg["razorpay_key_id"] and _cfg["razorpay_key_secret"])
                or (_cfg.get("phonepe_merchant_id") and _cfg.get("phonepe_salt_key"))
            )
        if str(pending.gateway_order_id or "").startswith("cfquota_") or int(pending.amount_paise or 0) != int(amount) or stale_manual:
            pending.status = "expired"
            db.add(pending)
            db.flush()
        else:
            result = _quota_order_response(pending, db)
            result.update({"order_id": pending.gateway_order_id, "full_monthly_paise": full_monthly_paise, "remaining_days": remaining_days, "renewal_date": renewal_date})
            if result.get("gateway") == "razorpay":
                result["key_id"] = result.get("razorpay_key_id")
            return result

    cfg = _platform_gateway_config(db)
    gateway_env = cfg["gateway_env"]
    gateway_mode = "production" if gateway_env == "prod" else "sandbox"
    order_id = f"manual_ev_{uuid.uuid4().hex[:16]}"
    payment_session_id = None
    razorpay_order_id = None
    razorpay_key_id = None
    phonepe_redirect_url = None
    gateway = "manual_upi"
    if not _platform_payment_offline():
        cf_id, cf_secret = cfg["cashfree_app_id"], cfg["cashfree_secret_key"]
        rz_id, rz_secret = cfg["razorpay_key_id"], cfg["razorpay_key_secret"]
        pp_mid = cfg.get("phonepe_merchant_id", "")
        pp_key = cfg.get("phonepe_salt_key", "")
        pp_index = cfg.get("phonepe_salt_index", "1")
        if cf_id and cf_secret:
            base = "https://sandbox.cashfree.com/pg" if gateway_env == "sandbox" else "https://api.cashfree.com/pg"
            cf_order_id = f"cfquota_ev_{owner.id}_{secrets.token_hex(6)}"
            resp = httpx.post(
                f"{base}/orders",
                headers={"x-api-version": "2023-08-01", "x-client-id": cf_id, "x-client-secret": cf_secret, "Content-Type": "application/json"},
                json={"order_id": cf_order_id, "order_amount": amount / 100, "order_currency": "INR",
                      "customer_details": {"customer_id": f"owner_{owner.id}", "customer_phone": (owner.phone or "9999999999").strip()},
                      "order_note": "EzziBook extra venue unlock"},
                timeout=10,
            )
            resp.raise_for_status()
            data = resp.json() if resp.content else {}
            session_id = str(data.get("payment_session_id") or "").strip() or None
            if not session_id:
                raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Cashfree did not return a payment session.")
            order_id, gateway, payment_session_id = cf_order_id, "cashfree", session_id
        elif rz_id and rz_secret:
            resp = httpx.post(
                f"{settings.RAZORPAY_API_URL.rstrip('/')}/orders",
                auth=(rz_id, rz_secret),
                json={"amount": amount, "currency": "INR", "receipt": f"exvenue_{owner.id}_{secrets.token_hex(4)}", "notes": {"purpose": EXTRA_VENUE_PURPOSE, "owner_id": str(owner.id)}},
                timeout=10,
            )
            resp.raise_for_status()
            order_id = str(resp.json()["id"])
            gateway, razorpay_order_id, razorpay_key_id = "razorpay", order_id, rz_id
        elif pp_mid and pp_key:
            phonepe_base = "https://api-preprod.phonepe.com/apis/pg-sandbox" if gateway_env == "sandbox" else "https://api.phonepe.com/apis/hermes"
            pp_order_id = f"ppquota_ev_{owner.id}_{secrets.token_hex(6)}"
            payload = {
                "merchantId": pp_mid,
                "merchantTransactionId": pp_order_id,
                "merchantUserId": f"owner_{owner.id}",
                "amount": int(amount),
                "redirectUrl": f"{settings.FRONTEND_BASE_URL.rstrip('/')}/owner?quota_unlock=1&order_id={pp_order_id}&venue_id=0",
                "redirectMode": "REDIRECT",
                "callbackUrl": f"{settings.FRONTEND_BASE_URL.rstrip('/')}/payments/phonepe/webhook",
                "paymentInstrument": {"type": "PAY_PAGE"},
            }
            import base64, json as _json
            encoded = base64.b64encode(_json.dumps(payload).encode("utf-8")).decode("utf-8")
            checksum = hashlib.sha256(f"{encoded}/pg/v1/pay{pp_key}".encode("utf-8")).hexdigest() + f"###{pp_index}"
            resp = httpx.post(
                f"{phonepe_base}/pg/v1/pay",
                headers={"Content-Type": "application/json", "X-VERIFY": checksum, "accept": "application/json"},
                json={"request": encoded},
                timeout=10,
            )
            resp.raise_for_status()
            data_pp = resp.json() if resp.content else {}
            redirect_url = (((data_pp.get("data") or {}).get("instrumentResponse") or {}).get("redirectInfo") or {}).get("url")
            if not redirect_url:
                raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="PhonePe did not return a checkout URL.")
            order_id, gateway, phonepe_redirect_url = pp_order_id, "phonepe", str(redirect_url)

    payment = PaymentTransaction(user_id=owner.id, venue_id=None, purpose=EXTRA_VENUE_PURPOSE, gateway_order_id=order_id, amount_paise=amount, status="created")
    db.add(payment)
    db.commit()
    db.refresh(payment)
    result = _quota_order_response(payment, db)
    if gateway == "cashfree" and payment_session_id:
        result.update({"mode": "cashfree", "gateway": "cashfree", "payment_session_id": payment_session_id, "gateway_mode": gateway_mode, "order_id": order_id})
    elif gateway == "razorpay":
        result.update({"mode": "razorpay", "gateway": "razorpay", "razorpay_order_id": razorpay_order_id or payment.gateway_order_id, "razorpay_key_id": razorpay_key_id or result.get("razorpay_key_id"), "key_id": razorpay_key_id or result.get("razorpay_key_id"), "order_id": order_id})
    elif gateway == "phonepe" and phonepe_redirect_url:
        result.update({"mode": "phonepe", "gateway": "phonepe", "redirect_url": phonepe_redirect_url, "gateway_mode": gateway_mode, "order_id": order_id})
    result.update({"amount_paise": int(amount), "full_monthly_paise": full_monthly_paise, "remaining_days": remaining_days, "renewal_date": renewal_date})
    return result


def verify_extra_venue_unlock(db: Session, owner: User, payload: Any) -> dict[str, Any]:
    """Verify extra-venue unlock payment; consumed when the venue is created."""
    _require_owner(owner)
    data = payload.model_dump(exclude_none=True)
    order_id = str(data.get("razorpay_order_id") or data.get("order_id") or "").strip()
    if not order_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="order_id is required")
    payment = db.execute(
        select(PaymentTransaction)
        .where(PaymentTransaction.gateway_order_id == order_id, PaymentTransaction.user_id == owner.id, PaymentTransaction.purpose == EXTRA_VENUE_PURPOSE)
        .with_for_update()
    ).scalars().first()
    if payment is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Extra venue unlock order not found")
    if payment.status == "paid":
        return {"status": "already_unlocked", "gateway_order_id": order_id}

    manual = str(payment.gateway_order_id or "").startswith("manual_")
    is_cashfree = str(payment.gateway_order_id or "").startswith("cfquota_")
    is_phonepe = str(payment.gateway_order_id or "").startswith("ppquota_")
    gateway_payment_id = str(data.get("razorpay_payment_id") or "").strip()
    if manual:
        utr = str(data.get("utr") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9]{12,35}", utr):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Enter a valid 12-character UTR / Transaction Reference")
        payment.manual_utr = utr
        gateway_payment_id = gateway_payment_id or f"manual_{utr}"
    elif is_cashfree:
        cfg = _platform_gateway_config(db)
        base = "https://sandbox.cashfree.com/pg" if cfg.get("gateway_env") == "sandbox" else "https://api.cashfree.com/pg"
        resp = httpx.get(f"{base}/orders/{order_id}", headers={"x-api-version": "2023-08-01", "x-client-id": cfg.get("cashfree_app_id", ""), "x-client-secret": cfg.get("cashfree_secret_key", "")}, timeout=10)
        resp.raise_for_status()
        data_cf = resp.json() if resp.content else {}
        if str(data_cf.get("order_status") or "").upper() != "PAID":
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cashfree payment is not confirmed yet.")
        gateway_payment_id = gateway_payment_id or f"cf_{order_id}"
    elif is_phonepe:
        cfg = _platform_gateway_config(db)
        pp_mid = cfg.get("phonepe_merchant_id", "")
        pp_key = cfg.get("phonepe_salt_key", "")
        pp_index = cfg.get("phonepe_salt_index", "1")
        if not pp_mid or not pp_key:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="PhonePe gateway is not configured")
        phonepe_base = "https://api-preprod.phonepe.com/apis/pg-sandbox" if cfg.get("gateway_env") == "sandbox" else "https://api.phonepe.com/apis/hermes"
        path = f"/pg/v1/status/{pp_mid}/{order_id}"
        checksum = hashlib.sha256(f"{path}{pp_key}".encode("utf-8")).hexdigest() + f"###{pp_index}"
        resp = httpx.get(f"{phonepe_base}{path}", headers={"Content-Type": "application/json", "X-VERIFY": checksum, "X-MERCHANT-ID": pp_mid, "accept": "application/json"}, timeout=10)
        resp.raise_for_status()
        data_pp = resp.json() if resp.content else {}
        code = str(data_pp.get("code") or "").upper()
        state_pp = str(((data_pp.get("data") or {}).get("state")) or "").upper()
        if code != "PAYMENT_SUCCESS" and state_pp != "COMPLETED":
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="PhonePe payment is not confirmed yet.")
        gateway_payment_id = gateway_payment_id or str(((data_pp.get("data") or {}).get("transactionId")) or f"pp_{order_id}")
    else:
        signature = str(data.get("razorpay_signature") or "").strip()
        if not gateway_payment_id or not signature:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="razorpay_payment_id and razorpay_signature are required")
        cfg = _platform_gateway_config(db)
        rz_secret = cfg.get("razorpay_key_secret") or settings.RAZORPAY_KEY_SECRET or ""
        expected = hmac.new(rz_secret.encode("utf-8"), f"{order_id}|{gateway_payment_id}".encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid Razorpay signature")

    payment.status = "paid"
    payment.gateway_payment_id = gateway_payment_id
    db.add(payment)
    invoice_service.issue_invoice(
        db,
        recipient_legal_name=(owner.full_name or "").strip() or owner.phone,
        purpose="EXTRA_VENUE_UNLOCK",
        amount_paise=int(payment.amount_paise),
        venue=None,
        description="Extra venue unlock",
        payment_id=payment.id,
        user_id=owner.id,
    )
    db.commit()
    _notify_admin_phone(f"EzziBook SA Alert: Extra venue unlock paid by owner #{owner.id} (order {order_id}, amount Rs.{int(payment.amount_paise)//100}).")
    return {"status": "unlocked", "gateway_order_id": order_id, "amount_paise": int(payment.amount_paise)}


def _notify_admin_phone(message: str) -> None:
    """SA WhatsApp alert in prod only; DRY-RUN log otherwise (never breaks flow)."""
    try:
        from app.services import whatsapp_service

        env = (settings.APP_ENV or "").strip().lower()
        token = (settings.WHATSAPP_ACCESS_TOKEN or "").strip()
        to_phone = (settings.ADMIN_PHONE or "").strip()
        if env in ("prod", "production") and token and to_phone:
            whatsapp_service.send_whatsapp_text(to_phone, message)
        else:
            logging.getLogger(__name__).info("DRY-RUN SA alert: %s", message)
    except Exception:
        return


def _quota_order_response(payment: PaymentTransaction, db: Session) -> dict[str, Any]:
    order_id = payment.gateway_order_id or ""
    if order_id.startswith("manual_"):
        mode = "manual_upi"
    elif order_id.startswith("cfquota_"):
        mode = "cashfree"
    else:
        mode = "razorpay"
    result: dict[str, Any] = {
        "mode": mode,
        "gateway": mode,
        "gateway_order_id": order_id,
        "amount_paise": int(payment.amount_paise),
        "amount_inr": int(payment.amount_paise) / 100,
    }
    support_url = support_whatsapp_url()
    live_vpa = platform_upi_id(db)
    result.update(
        platform_upi_id=live_vpa,
        support_whatsapp=support_url,
    )
    if mode == "razorpay":
        cfg = _platform_gateway_config(db)
        result["razorpay_key_id"] = cfg.get("razorpay_key_id") or settings.RAZORPAY_KEY_ID
        result["razorpay_order_id"] = order_id
    elif mode == "manual_upi":
        result.update(
            # Legacy alias kept for older clients; it is the platform VPA, never an owner VPA.
            upi_id=live_vpa or "",
            whatsapp_support_url=settings.WHATSAPP_SUPPORT_URL or support_url,
        )
    return result


def verify_quota_unlock(
    db: Session, owner: User, venue_id: int, payload: Any
) -> dict[str, Any]:
    """Verify the gateway payment (Razorpay/Cashfree/manual UPI) and add +1 category slot.

    venue_id==0 is a special sentinel for extra-venue unlock (2nd/3rd venue fee).
    """
    if int(venue_id) == 0:
        return verify_extra_venue_unlock(db, owner, payload)
    venue = _get_owned_venue(db=db, owner=owner, venue_id=venue_id)
    data = payload.model_dump(exclude_none=True)
    order_id = str(data.get("razorpay_order_id") or data.get("order_id") or "").strip()
    if not order_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="order_id is required",
        )
    payment = db.execute(
        select(PaymentTransaction)
        .where(
            PaymentTransaction.gateway_order_id == order_id,
            PaymentTransaction.venue_id == venue.id,
            PaymentTransaction.user_id == owner.id,
            PaymentTransaction.purpose == QUOTA_UNLOCK_PURPOSE,
        )
        .with_for_update()
    ).scalars().first()
    if payment is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Quota unlock order not found",
        )

    manual = str(payment.gateway_order_id or "").startswith("manual_")
    is_cashfree = str(payment.gateway_order_id or "").startswith("cfquota_")
    is_phonepe = str(payment.gateway_order_id or "").startswith("ppquota_")
    utr = ""
    gateway_payment_id = str(data.get("razorpay_payment_id") or "").strip()
    if manual:
        utr = str(data.get("utr") or "").strip()
        if not utr:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="A valid UTR / Transaction Reference is required to unlock",
            )
        if not re.fullmatch(r"[A-Za-z0-9]{12,35}", utr):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Enter a valid 12-character UTR / Transaction Reference",
            )
        gateway_payment_id = gateway_payment_id or f"manual_{utr}"
    elif is_cashfree:
        cfg = _platform_gateway_config(db)
        cf_id = cfg.get("cashfree_app_id") or ""
        cf_secret = cfg.get("cashfree_secret_key") or ""
        if not cf_id or not cf_secret:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cashfree gateway is not configured")
        base = "https://sandbox.cashfree.com/pg" if cfg.get("gateway_env") == "sandbox" else "https://api.cashfree.com/pg"
        try:
            resp = httpx.get(
                f"{base}/orders/{order_id}",
                headers={"x-api-version": "2023-08-01", "x-client-id": cf_id, "x-client-secret": cf_secret},
                timeout=10,
            )
            resp.raise_for_status()
            data_cf = resp.json() if resp.content else {}
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Cashfree payment verification failed. Please try again.") from exc
        if str(data_cf.get("order_status") or "").upper() != "PAID":
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cashfree payment is not confirmed yet.")
        gateway_payment_id = gateway_payment_id or f"cf_{order_id}"
    elif is_phonepe:
        cfg = _platform_gateway_config(db)
        pp_mid = cfg.get("phonepe_merchant_id", "")
        pp_key = cfg.get("phonepe_salt_key", "")
        pp_index = cfg.get("phonepe_salt_index", "1")
        if not pp_mid or not pp_key:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="PhonePe gateway is not configured")
        phonepe_base = "https://api-preprod.phonepe.com/apis/pg-sandbox" if cfg.get("gateway_env") == "sandbox" else "https://api.phonepe.com/apis/hermes"
        path = f"/pg/v1/status/{pp_mid}/{order_id}"
        checksum = hashlib.sha256(f"{path}{pp_key}".encode("utf-8")).hexdigest() + f"###{pp_index}"
        try:
            resp = httpx.get(f"{phonepe_base}{path}", headers={"Content-Type": "application/json", "X-VERIFY": checksum, "X-MERCHANT-ID": pp_mid, "accept": "application/json"}, timeout=10)
            resp.raise_for_status()
            data_pp = resp.json() if resp.content else {}
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="PhonePe payment verification failed. Please try again.") from exc
        code = str(data_pp.get("code") or "").upper()
        state_pp = str(((data_pp.get("data") or {}).get("state")) or "").upper()
        if code != "PAYMENT_SUCCESS" and state_pp != "COMPLETED":
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="PhonePe payment is not confirmed yet.")
        gateway_payment_id = gateway_payment_id or str(((data_pp.get("data") or {}).get("transactionId")) or f"pp_{order_id}")
    else:
        # Razorpay signature verification (platform keys; config fallback to env).
        signature = str(data.get("razorpay_signature") or "").strip()
        if not gateway_payment_id or not signature:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="razorpay_payment_id and razorpay_signature are required",
            )
        cfg = _platform_gateway_config(db)
        rz_secret = cfg.get("razorpay_key_secret") or settings.RAZORPAY_KEY_SECRET or ""
        if not rz_secret:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Razorpay gateway is not configured")
        expected = hmac.new(
            rz_secret.encode("utf-8"),
            f"{order_id}|{gateway_payment_id}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid Razorpay signature",
            )

    locked_venue = db.execute(
        select(Venue).where(Venue.id == venue.id).with_for_update()
    ).scalars().first()
    if locked_venue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found")

    if payment.status == "paid":
        return {
            "status": "already_unlocked",
            "max_facilities": _quota_limit(locked_venue),
            "gateway_order_id": order_id,
        }
    if payment.status == "expired":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This quota unlock order expired. Please create a new one.",
        )

    payment.status = "paid"
    payment.gateway_payment_id = gateway_payment_id
    if manual:
        payment.manual_utr = utr
    locked_venue.max_facilities = _quota_limit(locked_venue) + 1
    db.add(payment)
    db.add(locked_venue)
    # A verified payment always produces exactly one platform invoice. The
    # invoice shares this transaction, so a failed issue rolls back the unlock.
    invoice_service.auto_invoice_for_quota_unlock(
        db, payment.id, locked_venue, owner, int(payment.amount_paise)
    )
    db.commit()
    _notify_admin_phone(
        f"EzziBook SA Alert: Extra category unlocked for venue '{locked_venue.name}' "
        f"(owner #{owner.id}, venue #{locked_venue.id}, max_facilities={_quota_limit(locked_venue)})."
    )
    return {
        "status": "unlocked",
        "max_facilities": _quota_limit(locked_venue),
        "gateway_order_id": order_id,
    }


def delete_facility(
    db: Session, owner: User, venue_id: int, facility_id: int
) -> dict[str, str]:
    """Hard-delete an unused unit; archive a used unit; block upcoming confirmed bookings."""
    venue = _get_owned_venue(db=db, owner=owner, venue_id=venue_id)
    facility = db.execute(
        select(Facility).where(Facility.id == facility_id, Facility.venue_id == venue.id)
    ).scalars().first()
    if facility is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Facility not found")

    today = _ist_today()
    bookings = db.execute(
        select(Booking.id, Booking.status, Booking.slot_date).where(
            Booking.facility_id == facility.id
        )
    ).all()
    upcoming = [
        row
        for row in bookings
        if str(row[1]).lower() in {"confirmed", "pending", "pending_payment"}
        and row[2] is not None
        and row[2] >= today
    ]
    if upcoming:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "UPCOMING_BOOKINGS",
                "message": "Cancel or reassign upcoming bookings first",
                "upcoming_count": len(upcoming),
            },
        )
    if bookings:
        # A real booking history is audit data: keep the unit but take it offline.
        facility.is_active = False
        db.add(facility)
        _refresh_free_only_verification(db, venue)
        db.commit()
        return {"status": "archived"}

    # No real bookings: generated AVAILABLE/BLOCKED slots are just setup noise.
    db.execute(delete(Slot).where(Slot.facility_id == facility.id))
    db.execute(delete(FacilityScheduleLog).where(FacilityScheduleLog.facility_id == facility.id))
    db.delete(facility)
    _refresh_free_only_verification(db, venue)
    db.commit()
    return {"status": "deleted"}


def _stored_venue_photos(venue: Venue) -> list[str]:
    raw = getattr(venue, "photos_json", None)
    if not raw:
        return []
    try:
        decoded: Any = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(decoded, list):
        return []
    return [str(item).strip() for item in decoded if str(item).strip()][:MAX_VENUE_PHOTOS]


def _venue_photo_disk_path(url: str, venue_id: int) -> Path:
    prefix = f"/uploads/venues/{venue_id}/"
    if not url.startswith(prefix):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Photo not found")
    filename = url[len(prefix) :]
    if not filename or "/" in filename or "\\" in filename or not filename.endswith(".webp"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Photo not found")
    return uploads_root() / "venues" / str(venue_id) / filename


def save_venue_photo(
    db: Session,
    owner: User,
    venue_id: int,
    raw_bytes: bytes,
    content_type: str,
) -> list[str]:
    """Resize and compress one upload to WebP; PostgreSQL keeps only its URL."""
    venue = _get_owned_venue(db=db, owner=owner, venue_id=venue_id)
    if not raw_bytes or len(raw_bytes) > MAX_PHOTO_UPLOAD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Image must be between 1 byte and 5 MB",
        )
    if (content_type or "").lower() not in ALLOWED_PHOTO_CONTENT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Only JPEG, PNG and WebP images are supported",
        )
    photos = _stored_venue_photos(venue)
    if len(photos) >= MAX_VENUE_PHOTOS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A venue can have at most 5 photos",
        )

    try:
        with Image.open(BytesIO(raw_bytes)) as source:
            source_format = (source.format or "").upper()
            if source_format not in {"JPEG", "PNG", "WEBP"}:
                raise ValueError("Unsupported image format")
            source.load()
            image = ImageOps.exif_transpose(source)
            if image.width > MAX_PHOTO_WIDTH_PX:
                height = max(1, round(image.height * MAX_PHOTO_WIDTH_PX / image.width))
                image = image.resize((MAX_PHOTO_WIDTH_PX, height), Image.Resampling.LANCZOS)
            image = image.convert("RGB")
            encoded = b""
            for quality in (80, 70, 60, 50):
                buffer = BytesIO()
                image.save(buffer, format="WEBP", quality=quality, method=6)
                encoded = buffer.getvalue()
                if len(encoded) <= TARGET_WEBP_BYTES:
                    break
    except (UnidentifiedImageError, ValueError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Upload is not a valid JPEG, PNG or WebP image",
        ) from exc

    directory = uploads_root() / "venues" / str(venue_id)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{uuid.uuid4().hex}.webp"
    path.write_bytes(encoded)
    photos.append(f"/uploads/venues/{venue_id}/{path.name}")
    venue.photos_json = json.dumps(photos)
    db.add(venue)
    try:
        db.commit()
    except Exception:
        db.rollback()
        path.unlink(missing_ok=True)
        raise
    db.refresh(venue)
    return _stored_venue_photos(venue)


def delete_venue_photo(db: Session, owner: User, venue_id: int, url: str) -> list[str]:
    """Remove one stored photo URL and its WebP file."""
    venue = _get_owned_venue(db=db, owner=owner, venue_id=venue_id)
    photos = _stored_venue_photos(venue)
    if url not in photos:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Photo not found")
    path = _venue_photo_disk_path(url=url, venue_id=venue_id)
    if path.exists():
        path.unlink()
    remaining = [item for item in photos if item != url]
    venue.photos_json = json.dumps(remaining) if remaining else None
    db.add(venue)
    db.commit()
    db.refresh(venue)
    return _stored_venue_photos(venue)


def update_facility(
    db: Session,
    owner: User,
    venue_id: int,
    facility_id: int,
    payload: FacilityUpdate,
) -> Facility:
    venue = staff_service.require_managed_venue(db=db, user=owner, venue_id=venue_id)
    _require_paid_venue(venue)

    facility = db.execute(
        select(Facility).where(Facility.id == facility_id, Facility.venue_id == venue.id)
    ).scalars().first()
    if facility is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Facility not found",
        )

    data = payload.model_dump(exclude_unset=True)
    if "duration_prices_json" in data:
        data["duration_prices_json"] = _clean_duration_prices(data["duration_prices_json"])
    if "name" in data:
        _reject_external_urls(data["name"])
    if "category" in data:
        data["category"] = _clean_optional(data["category"])
    will_be_active = bool(data.get("is_active", facility.is_active))
    proposed_category = _category_key(data.get("category", facility.category))
    if "allow_player_joins" in data and data["allow_player_joins"] is None:
        data.pop("allow_player_joins")
    if "category" in data and "allow_player_joins" not in data:
        data["allow_player_joins"] = default_player_joins(proposed_category)
    if "allow_duration_extend" in data and data["allow_duration_extend"] is None:
        data["allow_duration_extend"] = default_allow_duration_extend(proposed_category)
    if "category" in data and "allow_duration_extend" not in data:
        data["allow_duration_extend"] = default_allow_duration_extend(proposed_category)
    if "extension_step_minutes" in data:
        step = data.get("extension_step_minutes")
        data["extension_step_minutes"] = int(step) if step is not None else None
    if will_be_active:
        _assert_category_quota(
            db,
            venue,
            proposed_category,
            exclude_facility_id=facility.id if facility.is_active else None,
        )
        _assert_category_cap(
            db,
            venue.id,
            proposed_category,
            exclude_facility_id=facility.id if facility.is_active else None,
        )
    duration_touched = data.get("slot_duration_minutes") is not None
    if duration_touched:
        new_duration = data.get("slot_duration_minutes")
        if not isinstance(new_duration, int) or new_duration <= 0 or new_duration > 1440:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="slot_duration_minutes must be between 1 and 1440",
            )

    for field, value in data.items():
        setattr(facility, field, value)

    db.add(facility)
    if duration_touched:
        # Idempotent: a matching grid is left untouched, while a stale grid
        # (rows from an earlier duration) is pruned and rebuilt. Local import
        # avoids the venue_service <-> slot_service import cycle.
        from app.services import slot_service

        try:
            slot_service.regrid_facility_slots(db, facility)
        except HTTPException:
            db.rollback()
            raise
        except Exception:
            db.rollback()
            raise
    _refresh_free_only_verification(db, venue)
    db.commit()
    db.refresh(facility)
    return facility


def list_facilities(db: Session, owner: User, venue_id: int) -> list[Facility]:
    venue = staff_service.require_managed_venue(db=db, user=owner, venue_id=venue_id)
    facilities = db.execute(
        select(Facility).where(Facility.venue_id == venue.id).order_by(Facility.id)
    ).scalars().all()
    return list(facilities)


def list_my_venues(db: Session, owner: User) -> list[Venue]:
    """Return venues this user may manage: owned venues, or an assigned manager's set."""
    if owner.role == "staff":
        venue_ids = staff_service.managed_venue_ids(db, owner)
        if not venue_ids:
            return []
        venues = db.execute(
            select(Venue).where(Venue.id.in_(venue_ids)).order_by(Venue.id)
        ).scalars().all()
        return list(venues)
    _require_owner(owner)
    venues = db.execute(
        select(Venue).where(Venue.owner_id == owner.id).order_by(Venue.id)
    ).scalars().all()
    return list(venues)


def _support_ticket_out(ticket: SupportTicket, venue: Venue | None = None) -> SupportTicketOut:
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
    )


def create_support_ticket(
    db: Session, owner: User, payload: SupportTicketCreate
) -> SupportTicketOut:
    """Raise a billing/technical issue from the owner portal for one owned venue."""
    venue = _get_owned_venue(db=db, owner=owner, venue_id=payload.venue_id)
    ticket = SupportTicket(
        venue_id=venue.id,
        owner_id=owner.id,
        subject=payload.subject.strip(),
        message=payload.message.strip(),
        status="OPEN",
    )
    db.add(ticket)
    db.commit()
    db.refresh(ticket)
    return _support_ticket_out(ticket, venue)


def list_owner_support_tickets(db: Session, owner: User) -> list[SupportTicketOut]:
    """Only the signed-in owner's tickets are visible in /owner."""
    _require_owner(owner)
    rows = db.execute(
        select(SupportTicket, Venue)
        .join(Venue, Venue.id == SupportTicket.venue_id)
        .where(SupportTicket.owner_id == owner.id)
        .order_by(SupportTicket.created_at.desc(), SupportTicket.id.desc())
    ).all()
    return [_support_ticket_out(ticket, venue) for ticket, venue in rows]


MAX_PUBLIC_DISCOVERY_VENUES = 24
MAX_PUBLIC_SEARCH_CANDIDATES = 600
PUBLIC_FUZZY_TOKEN_LENGTH = 3
PUBLIC_FUZZY_RATIO = 0.72


def _searchable_text(value: Any) -> str:
    """Normalize one searchable field for both exact and fuzzy comparisons."""
    return " ".join(str(value or "").split()).casefold()


def _text_matches_fuzzy(token: str, texts: list[str]) -> bool:
    """Match a token exactly, or fuzzily against a full field or one of its words."""
    if any(token in text for text in texts):
        return True
    if len(token) < PUBLIC_FUZZY_TOKEN_LENGTH:
        return False
    words = {
        word
        for text in texts
        for word in re.split(r"\W+", text)
        if len(word) >= PUBLIC_FUZZY_TOKEN_LENGTH
    }
    return any(
        SequenceMatcher(None, token, word).ratio() >= PUBLIC_FUZZY_RATIO for word in words
    )


def _venue_matches_search(term: str, venue: Venue, categories: list[str]) -> bool:
    """Every query token must match a name, locality, address or category value.

    Multi-word queries are ANDed across tokens; a mistyped token such as
    "sanjeevni" still matches "Sanjeevani" through SequenceMatcher similarity.
    """
    texts = [
        _searchable_text(venue.name),
        _searchable_text(venue.city),
        _searchable_text(venue.address),
        *(_searchable_text(category) for category in categories),
    ]
    tokens = [token for token in re.split(r"\W+", term.casefold()) if token]
    if not tokens:
        return True
    return all(_text_matches_fuzzy(token, texts) for token in tokens)


def list_public_venues(
    db: Session, q: str | None = None, limit: int = 12
) -> list[PublicVenueDiscoveryOut]:
    """Build the storefront's live venue cards for anonymous visitors.

    Only paid, unsuspended venues are discoverable. Typo-tolerant search checks
    every query token against the venue name, city/locality, address and active
    unit categories. No credentials, contact numbers or booking history leave
    this service.
    """
    term = _clean_optional(q)
    conditions = [
        Venue.is_paid_active.is_(True),
        # Anti-impersonation: only verified venues appear on the public homepage
        # directory. Direct /venues/code/{code} lookup still works so owners can
        # share their own /book/VNXXXX link before verification completes.
        Venue.is_verified.is_(True),
        or_(
            Venue.suspension_reason.is_(None),
            func.trim(Venue.suspension_reason) == "",
        ),
    ]
    candidates = list(
        db.execute(
            select(Venue)
            .where(*conditions)
            .order_by(Venue.is_verified.desc(), Venue.name.asc(), Venue.id.asc())
            .limit(MAX_PUBLIC_SEARCH_CANDIDATES)
        )
        .scalars()
        .all()
    )
    if not candidates:
        return []

    venue_ids = [venue.id for venue in candidates]
    rows = db.execute(
        select(
            Facility.id,
            Facility.venue_id,
            Facility.category,
            Facility.sport_or_category,
            Facility.price_per_slot_paise,
            Facility.is_paid_booking,
        )
        .where(Facility.venue_id.in_(venue_ids), Facility.is_active.is_(True))
        .order_by(Facility.id)
    ).all()

    live_facility_ids = availability_service.facility_ids_with_upcoming_slots(
        db=db, venue_ids=venue_ids
    )
    categories: dict[int, list[str]] = {}
    paid_prices: dict[int, list[int]] = {}
    venues_with_open_slots: set[int] = set()
    for facility_id, venue_id, category, sport_or_category, price_paise, is_paid in rows:
        if int(facility_id) not in live_facility_ids:
            continue
        venues_with_open_slots.add(int(venue_id))
        label = _category_key(category) or _category_key(sport_or_category)
        labels = categories.setdefault(int(venue_id), [])
        if label and label.casefold() not in {item.casefold() for item in labels}:
            labels.append(label)
        if is_paid:
            paid_prices.setdefault(int(venue_id), []).append(max(0, int(price_paise or 0)))

    venues = [
        venue for venue in candidates if venue.id in venues_with_open_slots
    ]
    if term:
        venues = [
            venue
            for venue in venues
            if _venue_matches_search(term, venue, categories.get(venue.id, []))
        ]
    capped = max(1, min(MAX_PUBLIC_DISCOVERY_VENUES, int(limit)))
    return [
        PublicVenueDiscoveryOut(
            slug=venue.venue_code,
            venue_code=venue.venue_code,
            name=venue.name,
            city=venue.city,
            address=venue.address,
            about_text=_clean_optional(getattr(venue, "about_text", None)),
            is_verified=bool(getattr(venue, "is_verified", False)),
            cover_photo_url=(_stored_venue_photos(venue) or [None])[0],
            categories=categories.get(venue.id, []),
            starting_price_paise=min(paid_prices.get(venue.id, [0])),
        )
        for venue in venues[:capped]
    ]


def get_public_venue_by_code(db: Session, venue_code: str) -> tuple[Venue, list[Facility]]:
    """Load an active venue and its active facilities for the booking page."""
    code = venue_code.strip().upper()
    venue = db.execute(
        select(Venue).where(
            func.upper(Venue.venue_code) == code,
            Venue.is_paid_active.is_(True),
        )
    ).scalars().first()
    if venue is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Venue not found or inactive",
        )

    facilities = db.execute(
        select(Facility)
        .where(Facility.venue_id == venue.id, Facility.is_active.is_(True))
        .order_by(Facility.id)
    ).scalars().all()
    # A unit with zero upcoming open slots is invisible to customers.
    live_facility_ids = availability_service.facility_ids_with_upcoming_slots(
        db=db, venue_ids=[venue.id]
    )
    return venue, [facility for facility in facilities if facility.id in live_facility_ids]


def _whatsapp_digits(phone: str | None) -> str:
    """Return E.164 digits, adding India's country code to local numbers."""
    digits = "".join(char for char in (phone or "") if char.isdigit())
    if not digits:
        return ""
    if len(digits) == 10:
        return WHATSAPP_DEFAULT_COUNTRY_CODE + digits
    if len(digits) == 11 and digits.startswith("0"):
        return WHATSAPP_DEFAULT_COUNTRY_CODE + digits[1:]
    return digits


def _whatsapp_digits_for_venue(venue: Venue, owner: User | None) -> str:
    """Use EzziBook's configured business number only (never the venue owner's mobile)."""
    return _whatsapp_digits(settings.WHATSAPP_BUSINESS_NUMBER)


def resolve_venue_contact_phone(db: Session, venue: Venue) -> str | None:
    """Return the venue contact phone, falling back to the owning user's phone."""
    contact_phone = getattr(venue, "contact_phone", None)
    if contact_phone:
        return str(contact_phone)
    owner = db.get(User, venue.owner_id)
    return owner.phone if owner is not None else None


def build_whatsapp_booking_link(venue: Venue, owner: User | None = None) -> str | None:
    """Build the wa.me deep link used by the owner QR standee and public venue page."""
    digits = _whatsapp_digits_for_venue(venue=venue, owner=owner)
    if not digits:
        return None
    message = f"Hi {venue.name} ({venue.venue_code})"
    return f"https://wa.me/{digits}?text={quote(message, safe=_WHATSAPP_URL_SAFE_CHARS)}"


def build_whatsapp_booking_link_for_venue(db: Session, venue: Venue) -> str | None:
    """Build the venue's wa.me link without putting DB lookups in the router."""
    owner = db.get(User, venue.owner_id)
    return build_whatsapp_booking_link(venue=venue, owner=owner)


def get_owner_whatsapp_link(
    db: Session, owner: User, venue_id: int
) -> dict[str, str | None]:
    """Return the number and wa.me link for one of the owner's venues."""
    venue = _get_owned_venue(db=db, owner=owner, venue_id=venue_id)
    digits = _whatsapp_digits_for_venue(venue=venue, owner=owner)
    return {
        "whatsapp_number": digits or None,
        "whatsapp_link": build_whatsapp_booking_link(venue=venue, owner=owner),
    }


def list_venue_staff(db: Session, owner: User, venue_id: int) -> list[VenueStaffOut]:
    _get_owned_venue(db=db, owner=owner, venue_id=venue_id)
    rows = db.execute(
        select(VenueStaff)
        .where(VenueStaff.venue_id == venue_id, VenueStaff.is_active.is_(True))
        .order_by(VenueStaff.id)
    ).scalars().all()
    return [
        VenueStaffOut(
            id=row.id,
            venue_id=row.venue_id,
            user_id=row.user_id,
            staff_name=row.staff_name,
            staff_phone=row.staff_phone,
            staff_role=getattr(row, "staff_role", "desk") or "desk",
            is_active=row.is_active,
            created_at=row.created_at,
        )
        for row in rows
    ]


def add_venue_staff(
    db: Session, owner: User, venue_id: int, payload: VenueStaffCreate
) -> VenueStaffOut:
    """Assign a named phone number as counter staff for one owned venue."""
    venue = _get_owned_venue(db=db, owner=owner, venue_id=venue_id)
    phone = normalize_phone(payload.staff_phone)
    staff_role = (getattr(payload, "staff_role", None) or "desk").strip().lower()
    if staff_role not in {"manager", "desk"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="staff_role must be 'manager' or 'desk'",
        )
    if phone == normalize_phone(owner.phone):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Venue owner already has full access to this venue",
        )
    user = db.execute(select(User).where(User.phone == phone)).scalars().first()
    if user is None:
        user = User(
            phone=phone,
            full_name=payload.staff_name.strip(),
            role="staff",
            is_verified=True,
            is_active=True,
        )
        db.add(user)
        db.flush()
    elif not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This phone number is not an active account",
        )
    # An existing owner/admin keeps their role; the VenueStaff row below only
    # adds counter access to this venue, it never demotes the account.

    existing = db.execute(
        select(VenueStaff).where(
            VenueStaff.venue_id == venue_id, VenueStaff.user_id == user.id
        )
    ).scalars().first()
    if existing is not None and existing.is_active:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This staff member is already assigned to the venue",
        )
    if existing is None:
        existing = VenueStaff(
            venue_id=venue_id,
            user_id=user.id,
            staff_name=payload.staff_name.strip(),
            staff_phone=phone,
            staff_role=staff_role,
            is_active=True,
        )
        db.add(existing)
    else:
        existing.is_active = True
        existing.staff_name = payload.staff_name.strip()
        existing.staff_phone = phone
        existing.staff_role = staff_role
        db.add(existing)
    db.commit()
    db.refresh(existing)
    return VenueStaffOut(
        id=existing.id,
        venue_id=existing.venue_id,
        user_id=existing.user_id,
        staff_name=existing.staff_name,
        staff_phone=existing.staff_phone,
        staff_role=getattr(existing, "staff_role", "desk") or "desk",
        is_active=existing.is_active,
        created_at=existing.created_at,
    )


def remove_venue_staff(db: Session, owner: User, venue_id: int, staff_id: int) -> VenueStaffOut:
    _get_owned_venue(db=db, owner=owner, venue_id=venue_id)
    staff = db.execute(
        select(VenueStaff).where(
            VenueStaff.id == staff_id,
            VenueStaff.venue_id == venue_id,
            VenueStaff.is_active.is_(True),
        )
    ).scalars().first()
    if staff is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Staff member not found")
    staff.is_active = False
    db.add(staff)
    db.commit()
    return VenueStaffOut(
        id=staff.id,
        venue_id=staff.venue_id,
        user_id=staff.user_id,
        staff_name=staff.staff_name,
        staff_phone=staff.staff_phone,
        staff_role=getattr(staff, "staff_role", "desk") or "desk",
        is_active=staff.is_active,
        created_at=staff.created_at,
    )


def list_counter_facilities(db: Session, user: User) -> list[CounterFacilityOut]:
    """Return facilities in the caller's counter scope (owned or staff-assigned)."""
    rows = db.execute(
        select(Facility, Venue)
        .join(Venue, Facility.venue_id == Venue.id)
        .where(staff_service.venue_access_clause(db, user))
        .order_by(Venue.id, Facility.id)
    ).all()
    return [
        CounterFacilityOut(
            id=facility.id,
            venue_id=venue.id,
            venue_name=venue.name,
            name=facility.name,
            sport_or_category=facility.sport_or_category,
            category=getattr(facility, "category", None),
            is_paid_booking=facility.is_paid_booking,
            price_per_slot_paise=facility.price_per_slot_paise,
            slot_duration_minutes=facility.slot_duration_minutes,
            payment_mode=getattr(facility, "payment_mode", None) or "BOTH",
            booking_mode=getattr(facility, "booking_mode", "BOTH"),
            weekend_price=getattr(facility, "weekend_price", None),
            duration_prices_json=getattr(facility, "duration_prices_json", None),
            is_active=facility.is_active,
            allow_player_joins=bool(getattr(facility, "allow_player_joins", True)),
            allow_duration_extend=bool(getattr(facility, "allow_duration_extend", True)),
            extension_step_minutes=getattr(facility, "extension_step_minutes", None),
        )
        for facility, venue in rows
    ]


# ---------- CUSTOMER FOLLOW-UPS ----------


@dataclass
class _CustomerFollowUpSummary:
    phone: str
    customer_name: str = ""
    bookings: list[Booking] = field(default_factory=list)


def _ist_today(now: datetime | None = None) -> date:
    current = now or utc_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(IST).date()


def _ist_day_bounds(today: date) -> tuple[datetime, datetime]:
    """UTC bounds for one Asia/Kolkata calendar day."""
    start = datetime.combine(today, time.min, tzinfo=IST)
    end = start + timedelta(days=1)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _ordinal_visit(value: int) -> str:
    """Render 1 -> '1st Visit', 2 -> '2nd Visit', 3 -> '3rd Visit', etc."""
    if 10 <= value % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(value % 10, "th")
    return f"{value}{suffix} Visit"


def render_followup_template(template: str, values: dict[str, str]) -> str:
    """Replace supported placeholders only, leaving stray braces untouched."""
    return _FOLLOWUP_PLACEHOLDER_PATTERN.sub(
        lambda match: values.get(match.group(1), match.group(0)), template or ""
    )


def effective_followup_templates(venue: Venue) -> dict[str, str]:
    """Merge saved overrides with defaults so all four triggers always render."""
    raw = getattr(venue, "followup_templates_json", None)
    overrides: dict[str, str] = {}
    if raw:
        try:
            decoded = json.loads(raw)
        except (TypeError, ValueError):
            decoded = {}
        if isinstance(decoded, dict):
            overrides = {
                str(key): str(value).strip()
                for key, value in decoded.items()
                if key in FOLLOWUP_TRIGGER_KEYS and str(value).strip()
            }
    return {**DEFAULT_FOLLOWUP_TEMPLATES, **overrides}


def _require_followup_venue(db: Session, user: User, venue_id: int) -> Venue:
    """Venue owner or actively assigned counter staff only."""
    staff_service.require_venue_access(db=db, user=user, venue_id=venue_id)
    venue = db.get(Venue, venue_id)
    if venue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found")
    return venue


def _canonical_followup_phone(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return normalize_phone(str(value))
    except HTTPException:
        # Legacy/dirty booking phones must not break the whole queue.
        return None


def _collect_followup_summaries(
    db: Session, venue_id: int
) -> dict[str, _CustomerFollowUpSummary]:
    rows = db.execute(
        select(Booking)
        .where(
            Booking.venue_id == venue_id,
            Booking.customer_phone.is_not(None),
            func.upper(func.coalesce(Booking.booking_source, "")) != "WALK_IN",
        )
        .order_by(Booking.created_at.desc(), Booking.id.desc())
    ).scalars().all()
    summaries: dict[str, _CustomerFollowUpSummary] = {}
    for booking in rows:
        phone = _canonical_followup_phone(booking.customer_phone)
        if phone is None:
            continue
        summary = summaries.setdefault(phone, _CustomerFollowUpSummary(phone=phone))
        if not summary.customer_name and booking.customer_name and booking.customer_name.strip():
            summary.customer_name = booking.customer_name.strip()
        summary.bookings.append(booking)
    return summaries


def _suppressed_followup_phones(
    db: Session, venue_id: int, phones: list[str], now: datetime
) -> set[str]:
    """Suppress customers already sent to today (IST) or still snoozed."""
    if not phones:
        return set()
    logs = db.execute(
        select(CustomerFollowUpLog).where(
            CustomerFollowUpLog.venue_id == venue_id,
            CustomerFollowUpLog.customer_phone.in_(phones),
        )
    ).scalars().all()
    today = _ist_today(now)
    suppressed: set[str] = set()
    for log in logs:
        if log.status == "sent":
            created_at = _as_utc(log.created_at)
            if created_at is not None and _ist_today(created_at) == today:
                suppressed.add(log.customer_phone)
        elif log.status == "snoozed" and log.snooze_until is not None:
            snooze_until = _as_utc(log.snooze_until)
            if snooze_until is not None and snooze_until > now:
                suppressed.add(log.customer_phone)
    return suppressed


def _due_followup_triggers(
    summary: _CustomerFollowUpSummary, today: date, recall_days: int
) -> list[tuple[str, str, str, int, date | None, bool]]:
    completed = [
        booking
        for booking in summary.bookings
        if booking.slot_date is not None
        and booking.slot_date < today
        and (booking.status or "").upper() == "CONFIRMED"
    ]
    total_completed = len(completed)
    last_visit_date = max(
        (booking.slot_date for booking in completed if booking.slot_date is not None),
        default=None,
    )
    has_upcoming = any(
        booking.slot_date is not None
        and booking.slot_date >= today
        and (booking.status or "").upper() == "CONFIRMED"
        for booking in summary.bookings
    )
    due: list[tuple[str, str, str, int, date | None, bool]] = []

    yesterday = today - timedelta(days=1)
    if any(booking.slot_date == yesterday for booking in completed):
        if total_completed == 1:
            due.append(("first_visit", "1st Visit", "1st visit completed yesterday", total_completed, last_visit_date, has_upcoming))
        else:
            label = _ordinal_visit(total_completed)
            due.append(("milestone_visit", label, f"{label} completed yesterday", total_completed, last_visit_date, has_upcoming))

    if (
        last_visit_date is not None
        and last_visit_date <= today - timedelta(days=recall_days)
        and not has_upcoming
    ):
        label = _ordinal_visit(total_completed) if total_completed else "New Visitor"
        due.append((
            "recall_due",
            label,
            f"No upcoming booking for {recall_days}+ days",
            total_completed,
            last_visit_date,
            has_upcoming,
        ))

    window_start = today - timedelta(days=FOLLOWUP_NO_SHOW_WINDOW_DAYS)
    for booking in summary.bookings:
        if booking.slot_date is None or (booking.status or "").upper() not in {"NO_SHOW", "CANCELLED"}:
            continue
        if not window_start <= booking.slot_date <= today:
            continue
        newer_confirmed = any(
            other.slot_date is not None
            and other.slot_date > booking.slot_date
            and (other.status or "").upper() == "CONFIRMED"
            for other in summary.bookings
        )
        if newer_confirmed:
            continue
        label = _ordinal_visit(total_completed) if total_completed else "New Visitor"
        due.append((
            "no_show_recovery",
            label,
            f"{(booking.status or '').upper()} on {booking.slot_date.isoformat()}",
            total_completed,
            last_visit_date,
            has_upcoming,
        ))
        break
    return due


def _customer_whatsapp_link(phone: str, message: str) -> str:
    digits = "".join(char for char in phone if char.isdigit())
    return f"https://wa.me/{digits}?text={quote(message, safe=_WHATSAPP_URL_SAFE_CHARS)}"


def _completed_followups_today(
    db: Session, venue_id: int, today: date, names: dict[str, str]
) -> list[FollowUpLogHistoryOut]:
    """Sent/snoozed logs created in the current IST day, newest first."""
    start, end = _ist_day_bounds(today)
    logs = db.execute(
        select(CustomerFollowUpLog)
        .where(
            CustomerFollowUpLog.venue_id == venue_id,
            CustomerFollowUpLog.status.in_(("sent", "snoozed")),
            CustomerFollowUpLog.created_at >= start,
            CustomerFollowUpLog.created_at < end,
        )
        .order_by(CustomerFollowUpLog.created_at.desc(), CustomerFollowUpLog.id.desc())
    ).scalars().all()
    return [
        FollowUpLogHistoryOut(
            id=log.id,
            customer_name=names.get(log.customer_phone, "Customer"),
            customer_phone=log.customer_phone,
            trigger_type=log.trigger_type,  # type: ignore[arg-type]
            status=log.status,  # type: ignore[arg-type]
            snooze_until=_as_utc(log.snooze_until),
            created_at=log.created_at,
        )
        for log in logs
    ]


def get_venue_followups(
    db: Session, user: User, venue_id: int
) -> FollowUpsOut:
    """Build the due follow-up queue for one accessible venue."""
    venue = _require_followup_venue(db=db, user=user, venue_id=venue_id)
    now = utc_now()
    today = _ist_today(now)
    summaries = _collect_followup_summaries(db=db, venue_id=venue_id)
    suppressed = _suppressed_followup_phones(
        db=db,
        venue_id=venue_id,
        phones=list(summaries),
        now=now,
    )
    templates = effective_followup_templates(venue)
    booking_link = build_whatsapp_booking_link_for_venue(db=db, venue=venue) or ""
    customer_names = {
        phone: summary.customer_name
        for phone, summary in summaries.items()
        if summary.customer_name
    }

    items: list[FollowUpItemOut] = []
    for phone, summary in summaries.items():
        if phone in suppressed:
            continue
        for trigger, label, reason, count, last_visit, has_upcoming in _due_followup_triggers(
            summary=summary, today=today, recall_days=venue.followup_recall_days
        ):
            message = render_followup_template(
                templates[trigger],
                {
                    "name": summary.customer_name or "there",
                    "venue": venue.name,
                    "visits": label,
                    "link": booking_link,
                },
            )
            items.append(
                FollowUpItemOut(
                    customer_name=summary.customer_name or "Customer",
                    customer_phone=phone,
                    trigger_type=trigger,  # type: ignore[arg-type]
                    trigger_reason=reason,
                    milestone_label=label,
                    total_completed_visits=count,
                    last_visit_date=last_visit,
                    has_upcoming_booking=has_upcoming,
                    message=message,
                    whatsapp_link=_customer_whatsapp_link(phone, message),
                )
            )

    # Per-booking scheduled follow-ups (1-tap "+ Follow-up" on checked-in cards).
    scheduled_bookings = db.execute(
        select(Booking)
        .where(
            Booking.venue_id == venue_id,
            Booking.followup_date.is_not(None),
            Booking.followup_date <= today.isoformat(),
            func.upper(func.coalesce(Booking.status, "")) != "CANCELLED",
        )
        .order_by(Booking.followup_date.asc(), Booking.id.asc())
    ).scalars().all()
    for booking in scheduled_bookings:
        phone = _canonical_followup_phone(booking.customer_phone)
        if phone is None or phone in suppressed:
            continue
        name = (booking.customer_name or "").strip() or "Customer"
        message = render_followup_template(
            templates["scheduled_followup"],
            {
                "name": name,
                "venue": venue.name,
                "visits": "Scheduled Follow-Up",
                "link": booking_link,
            },
        )
        items.append(
            FollowUpItemOut(
                customer_name=name,
                customer_phone=phone,
                trigger_type="scheduled_followup",  # type: ignore[arg-type]
                trigger_reason="Scheduled Follow-Up",
                milestone_label="Scheduled",
                total_completed_visits=0,
                last_visit_date=booking.slot_date,
                has_upcoming_booking=False,
                message=message,
                whatsapp_link=_customer_whatsapp_link(phone, message),
            )
        )

    order = {key: index for index, key in enumerate(FOLLOWUP_TRIGGER_KEYS)}
    items.sort(key=lambda item: (order.get(item.trigger_type, 99), item.customer_phone))
    return FollowUpsOut(
        venue_id=venue.id,
        venue_name=venue.name,
        followup_recall_days=venue.followup_recall_days,
        followup_templates=templates,
        due_count=len(items),
        items=items,
        completed_today=_completed_followups_today(
            db=db, venue_id=venue.id, today=today, names=customer_names
        ),
    )


def update_followup_settings(
    db: Session, user: User, venue_id: int, payload: FollowUpSettingsUpdate
) -> dict[str, Any]:
    """Save the recall interval and any partial template overrides."""
    venue = _require_followup_venue(db=db, user=user, venue_id=venue_id)
    data = payload.model_dump(exclude_unset=True)
    if "followup_recall_days" in data:
        venue.followup_recall_days = data["followup_recall_days"]
    if "followup_templates" in data:
        overrides = data["followup_templates"]
        if overrides is None:
            venue.followup_templates_json = None
        else:
            merged = {
                **DEFAULT_FOLLOWUP_TEMPLATES,
                **{key: value for key, value in overrides.items() if value},
            }
            venue.followup_templates_json = json.dumps(merged, ensure_ascii=False)
    db.add(venue)
    db.commit()
    db.refresh(venue)
    return {
        "followup_recall_days": venue.followup_recall_days,
        "followup_templates": effective_followup_templates(venue),
    }


def log_customer_followup(
    db: Session, user: User, venue_id: int, payload: FollowUpLogCreate
) -> FollowUpLogOut:
    """Record a sent/snoozed follow-up so the customer leaves the active queue."""
    venue = _require_followup_venue(db=db, user=user, venue_id=venue_id)
    phone = _canonical_followup_phone(payload.customer_phone)
    if phone is None:
        raise HTTPException(
            status_code=422,
            detail="Please enter a valid mobile number with country code.",
        )
    now = utc_now()
    log = CustomerFollowUpLog(
        venue_id=venue.id,
        customer_phone=phone,
        trigger_type=payload.trigger_type,
        status=payload.status,
        snooze_until=(
            now + timedelta(days=payload.snooze_days) if payload.status == "snoozed" else None
        ),
        created_at=now,
    )
    db.add(log)
    db.commit()
    db.refresh(log)
    return FollowUpLogOut(
        id=log.id,
        venue_id=log.venue_id,
        customer_phone=log.customer_phone,
        trigger_type=log.trigger_type,  # type: ignore[arg-type]
        status=log.status,  # type: ignore[arg-type]
        snooze_until=log.snooze_until,
        created_at=log.created_at,
    )


def undo_customer_followup(
    db: Session, user: User, venue_id: int, log_id: int
) -> dict[str, Any]:
    """Remove a sent/snoozed log so its customer is due again."""
    _require_followup_venue(db=db, user=user, venue_id=venue_id)
    log = db.execute(
        select(CustomerFollowUpLog)
        .where(
            CustomerFollowUpLog.id == log_id,
            CustomerFollowUpLog.venue_id == venue_id,
        )
        .with_for_update()
    ).scalars().first()
    if log is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Follow-up log not found",
        )
    db.delete(log)
    db.commit()
    return {
        "message": "Follow-up undone; customer restored to the due queue",
        "id": log_id,
    }


# ---------- SCHEDULE COVERAGE, EXPIRY ALERTS & ACTIVE HOLIDAYS ----------


def _require_schedule_venue(db: Session, user: User, venue_id: int) -> Venue:
    """Venue owners and actively assigned counter staff can read schedules."""
    staff_service.require_venue_access(db=db, user=user, venue_id=venue_id)
    venue = db.get(Venue, venue_id)
    if venue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found")
    return venue


def _require_schedule_facility(db: Session, venue: Venue, facility_id: int) -> Facility:
    facility = db.execute(
        select(Facility).where(Facility.id == facility_id, Facility.venue_id == venue.id)
    ).scalars().first()
    if facility is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Facility not found")
    return facility


def _expiry_alert_level(days_remaining: int) -> ExpiryAlertLevel:
    if days_remaining <= 0:
        return "expired"
    if days_remaining <= 7:
        return "urgent"
    if days_remaining <= 30:
        return "warning"
    return "ok"


def _schedule_log_out(log: FacilityScheduleLog) -> FacilityScheduleLogOut:
    return FacilityScheduleLogOut(
        id=log.id,
        venue_id=log.venue_id,
        facility_id=log.facility_id,
        actor_name=log.actor_name,
        action_type=log.action_type,
        date_from=log.date_from,
        date_to=log.date_to,
        summary=log.summary,
        created_at=log.created_at,
    )


def _group_blocked_dates(slots: list[Slot]) -> list[UpcomingHolidayOut]:
    """Merge consecutive BLOCKED dates with the same reason into date ranges."""
    by_reason: dict[str, dict[date, int]] = {}
    for slot in slots:
        if slot.status != "blocked":
            continue
        reason = (slot.block_reason or "").strip() or "Blocked"
        dates = by_reason.setdefault(reason, {})
        dates[slot.slot_date] = dates.get(slot.slot_date, 0) + 1

    holidays: list[UpcomingHolidayOut] = []
    for reason, dates in by_reason.items():
        ordered = sorted(dates)
        range_start = ordered[0]
        range_end = range_start
        count = dates[range_start]
        for current in ordered[1:]:
            if current == range_end + timedelta(days=1):
                range_end = current
                count += dates[current]
                continue
            holidays.append(
                UpcomingHolidayOut(
                    date_from=range_start,
                    date_to=range_end,
                    reason=reason,
                    blocked_slots_count=count,
                )
            )
            range_start, range_end, count = current, current, dates[current]
        holidays.append(
            UpcomingHolidayOut(
                date_from=range_start,
                date_to=range_end,
                reason=reason,
                blocked_slots_count=count,
            )
        )
    holidays.sort(key=lambda item: (item.date_from, item.reason))
    return holidays


def get_facility_schedule_overview(
    db: Session,
    user: User,
    venue_id: int,
    facility_id: int,
    days: int = 30,
) -> ScheduleOverviewOut:
    """Coverage, daily status, active holidays and audit trail for one unit."""
    venue = _require_schedule_venue(db=db, user=user, venue_id=venue_id)
    facility = _require_schedule_facility(db=db, venue=venue, facility_id=facility_id)
    horizon_days = max(1, min(90, int(days)))
    today = _ist_today()
    horizon = today + timedelta(days=horizon_days - 1)

    slots = db.execute(
        select(Slot)
        .where(Slot.facility_id == facility.id, Slot.slot_date >= today)
        .order_by(Slot.slot_date, Slot.start_time, Slot.id)
    ).scalars().all()
    slots_by_day: dict[date, list[Slot]] = {}
    for slot in slots:
        if slot.slot_date <= horizon:
            slots_by_day.setdefault(slot.slot_date, []).append(slot)

    coverage_dates = [slot.slot_date for slot in slots]
    coverage_start = min(coverage_dates) if coverage_dates else None
    coverage_end = max(coverage_dates) if coverage_dates else None
    days_remaining = (coverage_end - today).days if coverage_end is not None else 0

    daily_status: list[FacilityDailyStatusOut] = []
    for offset in range(horizon_days):
        day = today + timedelta(days=offset)
        day_slots = slots_by_day.get(day, [])
        prices = [_grid_slot_price(facility, slot, day) for slot in day_slots]
        block_reason = next(
            (
                (slot.block_reason or "").strip()
                for slot in day_slots
                if slot.status == "blocked" and (slot.block_reason or "").strip()
            ),
            None,
        )
        daily_status.append(
            FacilityDailyStatusOut(
                date=day,
                available_count=sum(1 for slot in day_slots if slot.status == "available"),
                booked_count=sum(1 for slot in day_slots if slot.status == "booked"),
                blocked_count=sum(1 for slot in day_slots if slot.status == "blocked"),
                min_price_paise=min(prices) if prices else None,
                max_price_paise=max(prices) if prices else None,
                block_reason=block_reason,
            )
        )

    logs = db.execute(
        select(FacilityScheduleLog)
        .where(FacilityScheduleLog.facility_id == facility.id)
        .order_by(FacilityScheduleLog.created_at.desc(), FacilityScheduleLog.id.desc())
        .limit(50)
    ).scalars().all()
    return ScheduleOverviewOut(
        venue_id=venue.id,
        facility_id=facility.id,
        facility_name=facility.name,
        coverage_start=coverage_start,
        coverage_end=coverage_end,
        days_remaining=days_remaining,
        expiry_alert_level=_expiry_alert_level(days_remaining),
        daily_status=daily_status,
        upcoming_holidays=[
            holiday
            for holiday in _group_blocked_dates(slots)
            if holiday.date_to >= today
        ],
        recent_logs=[_schedule_log_out(log) for log in logs],
    )


def get_venue_schedule_alerts(
    db: Session,
    user: User,
    venue_id: int,
    alert_days: int = 30,
) -> list[ScheduleAlertOut]:
    """Active units whose coverage ends within the next month (including empty)."""
    venue = _require_schedule_venue(db=db, user=user, venue_id=venue_id)
    today = _ist_today()
    threshold = max(0, int(alert_days))
    facilities = db.execute(
        select(Facility)
        .where(Facility.venue_id == venue.id, Facility.is_active.is_(True))
        .order_by(Facility.id)
    ).scalars().all()
    facility_ids = [facility.id for facility in facilities]

    coverage: dict[int, tuple[date, date]] = {}
    if facility_ids:
        rows = db.execute(
            select(Slot.facility_id, func.min(Slot.slot_date), func.max(Slot.slot_date))
            .where(Slot.facility_id.in_(facility_ids), Slot.slot_date >= today)
            .group_by(Slot.facility_id)
        ).all()
        for facility_id, first_date, last_date in rows:
            if first_date is not None and last_date is not None:
                coverage[int(facility_id)] = (first_date, last_date)

    alerts: list[ScheduleAlertOut] = []
    for facility in facilities:
        span = coverage.get(facility.id)
        coverage_start = span[0] if span is not None else None
        coverage_end = span[1] if span is not None else None
        days_remaining = (coverage_end - today).days if coverage_end is not None else 0
        if days_remaining > threshold:
            continue
        alerts.append(
            ScheduleAlertOut(
                venue_id=venue.id,
                facility_id=facility.id,
                facility_name=facility.name,
                category=getattr(facility, "category", None),
                coverage_start=coverage_start,
                coverage_end=coverage_end,
                days_remaining=days_remaining,
                expiry_alert_level=_expiry_alert_level(days_remaining),
            )
        )
    return alerts


def unblock_slots_range(
    db: Session,
    user: User,
    venue_id: int,
    facility_id: int,
    date_from: date,
    date_to: date,
) -> UnblockRangeOut:
    """Restore BLOCKED slots in a range to AVAILABLE and audit the change."""
    venue = _require_schedule_venue(db=db, user=user, venue_id=venue_id)
    facility = _require_schedule_facility(db=db, venue=venue, facility_id=facility_id)
    if date_to < date_from:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="date_to must be on or after date_from",
        )

    slots = db.execute(
        select(Slot)
        .where(
            Slot.facility_id == facility.id,
            Slot.slot_date >= date_from,
            Slot.slot_date <= date_to,
            Slot.status == "blocked",
        )
        .with_for_update()
    ).scalars().all()
    reason = next(
        (value for value in ((slot.block_reason or "").strip() for slot in slots) if value),
        "",
    )
    for slot in slots:
        slot.status = "available"
        slot.block_reason = None
        db.add(slot)

    record_schedule_log(
        db,
        venue_id=venue.id,
        facility_id=facility.id,
        actor_name=schedule_actor_name(user),
        action_type="HOLIDAY_UNBLOCKED",
        date_from=date_from,
        date_to=date_to,
        summary=(
            f"Unblocked: {reason}"
            if reason
            else f"Unblocked {date_from.isoformat()} to {date_to.isoformat()}"
        ),
    )
    db.commit()
    return UnblockRangeOut(
        venue_id=venue.id,
        facility_id=facility.id,
        date_from=date_from,
        date_to=date_to,
        updated_count=len(slots),
    )
