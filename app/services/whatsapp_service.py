import logging
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import timedelta
from time import monotonic
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import create_access_token, decode_access_token, normalize_phone
from app.models.venue import Facility, Venue

logger = logging.getLogger(__name__)

INVALID_VENUE_REPLY = "Invalid or inactive venue code. Please check and reply HI <VENUE_CODE>."
SELECT_CATEGORY_MARKER = "SELECT_CATEGORY"
SELECT_FACILITY_MARKER = "SELECT_FACILITY"
WHATSAPP_SESSION_MINUTES = 30
WHATSAPP_SESSION_PURPOSE = "wa_booking_session"
WHATSAPP_SELECTION_TTL_SECONDS = 30 * 60
_VENUE_CODE_PATTERN = re.compile(r"\bVN\d+\b", re.IGNORECASE)


@dataclass
class _SelectionSession:
    """Short-lived two-step menu state for one WhatsApp sender."""

    venue_code: str
    step: str = SELECT_CATEGORY_MARKER
    category: str | None = None
    created_at: float = field(default_factory=monotonic)


_SELECTION_SESSIONS: dict[str, _SelectionSession] = {}


def _selection_key(phone: str, venue_code: str) -> str:
    return f"{phone}|{venue_code}"


def _forget_selection(phone: str, venue_code: str | None = None) -> None:
    prefix = f"{phone}|"
    for key in list(_SELECTION_SESSIONS):
        if key.startswith(prefix) and (venue_code is None or key.endswith(f"|{venue_code}")):
            _SELECTION_SESSIONS.pop(key, None)


def _active_selection(phone: str) -> _SelectionSession | None:
    prefix = f"{phone}|"
    now = monotonic()
    matches = [
        (key, session)
        for key, session in _SELECTION_SESSIONS.items()
        if key.startswith(prefix)
    ]
    current = [pair for pair in matches if now - pair[1].created_at <= WHATSAPP_SELECTION_TTL_SECONDS]
    for key, _ in matches:
        if (key, _SELECTION_SESSIONS.get(key)) not in current:
            _SELECTION_SESSIONS.pop(key, None)
    if not current:
        return None
    return max(current, key=lambda pair: pair[1].created_at)[1]


def clear_whatsapp_selections() -> None:
    """Test helper: drop all in-flight category/facility menus."""
    _SELECTION_SESSIONS.clear()


def _is_test_mode() -> bool:
    """Detect automated tests so no outbound Meta request can escape a test run."""
    testing_flag = os.getenv("TESTING", "").strip().lower()
    return (
        settings.APP_ENV.strip().lower() == "test"
        or testing_flag in {"1", "true", "yes", "test"}
        or "PYTEST_CURRENT_TEST" in os.environ
        or "pytest" in sys.modules
    )


def _send_cloud_api_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Send a payload to the Meta Cloud API, or just log it in offline/test mode."""
    test_mode = _is_test_mode()
    if test_mode or not settings.WHATSAPP_ACCESS_TOKEN or not settings.WHATSAPP_PHONE_NUMBER_ID:
        logger.info(
            "WhatsApp Cloud API offline (test_mode=%s); payload: %s", test_mode, payload
        )
        return {"status": "offline", "payload": payload}

    url = (
        f"https://graph.facebook.com/{settings.WHATSAPP_API_VERSION}/"
        f"{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
    )
    headers = {
        "Authorization": f"Bearer {settings.WHATSAPP_ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }
    try:
        response = httpx.post(url, headers=headers, json=payload, timeout=10.0)
        response.raise_for_status()
        result: Any = response.json()
        return result if isinstance(result, dict) else {"status": "sent"}
    except (httpx.HTTPError, ValueError) as exc:
        # Delivery failures must never break the booking or OTP flow.
        logger.warning("WhatsApp Cloud API request failed: %s", exc)
        return {"status": "error", "error": str(exc)}


def send_whatsapp_otp(phone: str, otp_code: str) -> dict[str, Any]:
    """Send the configured authentication template containing `otp_code`."""
    payload: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "to": phone,
        "type": "template",
        "template": {
            "name": settings.WHATSAPP_OTP_TEMPLATE_NAME,
            "language": {"code": "en"},
            "components": [
                {
                    "type": "body",
                    "parameters": [{"type": "text", "text": otp_code}],
                },
                {
                    "type": "button",
                    "sub_type": "url",
                    "index": "0",
                    "parameters": [{"type": "payload", "payload": otp_code}],
                },
            ],
        },
    }
    return _send_cloud_api_payload(payload)


def send_whatsapp_text(phone: str, text: str) -> dict[str, Any]:
    """Send a standard WhatsApp text message via the Cloud API."""
    payload: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "to": phone,
        "type": "text",
        "text": {"body": text},
    }
    return _send_cloud_api_payload(payload)


def create_whatsapp_booking_token(phone: str, venue_code: str) -> str:
    """Issue a short-lived signed token bound to the WhatsApp sender phone."""
    return create_access_token(
        {
            "sub": phone,
            "purpose": WHATSAPP_SESSION_PURPOSE,
            "venue_code": venue_code.strip().upper(),
        },
        expires_delta=timedelta(minutes=WHATSAPP_SESSION_MINUTES),
    )


def decode_whatsapp_booking_token(wa_token: str) -> dict[str, Any]:
    """Validate a WhatsApp booking token and return its claims."""
    payload = decode_access_token(wa_token)
    subject = payload.get("sub")
    if payload.get("purpose") != WHATSAPP_SESSION_PURPOSE or not isinstance(subject, str) or not subject:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid WhatsApp booking session token",
        )
    return payload


def build_whatsapp_booking_url(
    venue_code: str,
    wa_token: str,
    facility_id: int | None = None,
    category: str | None = None,
) -> str:
    """Build the seamless booking URL carrying the signed WhatsApp session token."""
    base_url = settings.FRONTEND_BASE_URL.rstrip("/")
    facility_param = f"&facility_id={facility_id}" if facility_id is not None else ""
    category_param = f"&category={quote(category.strip(), safe='')}" if category and category.strip() else ""
    return (
        f"{base_url}/book/{venue_code.strip().upper()}"
        f"?source=whatsapp&wa_token={quote(wa_token, safe='')}{facility_param}{category_param}"
    )


def build_booking_cta_payload(
    phone: str,
    body_text: str,
    url: str,
    button_text: str = "Book Slot Now",
) -> dict[str, Any]:
    """Build a Meta Cloud API interactive CTA URL button payload."""
    return {
        "messaging_product": "whatsapp",
        "to": phone,
        "type": "interactive",
        "interactive": {
            "type": "cta_url",
            "header": {"type": "text", "text": "EzziBook"},
            "body": {"text": body_text},
            "footer": {"text": "Secure your slot in under a minute"},
            "action": {
                "name": "cta_url",
                "parameters": {"display_text": button_text, "url": url},
            },
        },
    }


def send_whatsapp_booking_cta(
    phone: str,
    body_text: str,
    url: str,
    button_text: str = "Book Slot Now",
) -> dict[str, Any]:
    """Send the interactive booking button, falling back to plain text in dev/offline mode."""
    offline = not settings.WHATSAPP_ACCESS_TOKEN or not settings.WHATSAPP_PHONE_NUMBER_ID
    if settings.APP_ENV in {"dev", "test"} or offline:
        return send_whatsapp_text(phone=phone, text=f"{body_text}\n{url}")
    return _send_cloud_api_payload(
        build_booking_cta_payload(
            phone=phone,
            body_text=body_text,
            url=url,
            button_text=button_text,
        )
    )


def active_categories(db: Session, venue: Venue) -> list[str]:
    """Distinct non-empty categories among this venue's active facilities."""
    rows = db.execute(
        select(Facility.category)
        .where(
            Facility.venue_id == venue.id,
            Facility.is_active.is_(True),
            Facility.category.is_not(None),
            func.trim(Facility.category) != "",
        )
        .distinct()
    ).scalars().all()
    return sorted({str(value).strip() for value in rows if str(value).strip()}, key=str.casefold)


def active_facilities_for_category(db: Session, venue: Venue, category: str) -> list[Facility]:
    """Active units belonging to one category, ordered for numbered replies."""
    rows = db.execute(
        select(Facility)
        .where(
            Facility.venue_id == venue.id,
            Facility.is_active.is_(True),
            func.lower(func.trim(Facility.category)) == category.strip().lower(),
        )
        .order_by(Facility.id)
    ).scalars().all()
    return list(rows)


def _numbered_choices(labels: list[str]) -> str:
    return "\n".join(f"{index}. {label}" for index, label in enumerate(labels, start=1))


def _choose_reply(reply: str, labels: list[str]) -> str | None:
    cleaned = reply.strip()
    if cleaned.isdigit():
        index = int(cleaned) - 1
        return labels[index] if 0 <= index < len(labels) else None
    for label in labels:
        if cleaned.casefold() == label.casefold():
            return label
    return None


def _send_category_prompt(
    phone: str, venue: Venue, categories: list[str], note: str = ""
) -> str:
    prefix = f"{note}\n" if note else ""
    text = (
        f"{prefix}{SELECT_CATEGORY_MARKER}: {venue.name} has {len(categories)} categories. "
        "Reply with a number or the category name:\n"
        + _numbered_choices(categories)
    )
    send_whatsapp_text(phone=phone, text=text)
    return text


def _send_facility_prompt(
    phone: str, venue: Venue, category: str, facilities: list[Facility], note: str = ""
) -> str:
    prefix = f"{note}\n" if note else ""
    text = (
        f"{prefix}{SELECT_FACILITY_MARKER}: {category} at {venue.name}. "
        "Reply with a number or the unit name:\n"
        + _numbered_choices([facility.name for facility in facilities])
    )
    send_whatsapp_text(phone=phone, text=text)
    return text


def _send_booking_link(
    db: Session,
    phone: str,
    venue: Venue,
    facility: Facility | None = None,
    category: str | None = None,
) -> str:
    body_text = (
        f"Welcome to {venue.name}! Choose a date, then a time, then add one or more units "
        "to your cart. You can add multiple slots and pay once."
    )
    if facility is not None:
        body_text += f" Selected: {facility.name}."
    if category:
        body_text += f" Category: {category}."
    wa_token = create_whatsapp_booking_token(phone, venue.venue_code)
    booking_url = build_whatsapp_booking_url(
        venue.venue_code,
        wa_token,
        facility.id if facility is not None else None,
        category=category,
    )
    send_whatsapp_booking_cta(phone=phone, body_text=body_text, url=booking_url)
    return body_text


def _active_venue_by_code(db: Session, venue_code: str) -> Venue | None:
    return db.execute(
        select(Venue).where(
            func.upper(Venue.venue_code) == venue_code.strip().upper(),
            Venue.is_paid_active.is_(True),
        )
    ).scalars().first()


def handle_incoming_whatsapp_message(db: Session, sender_phone: str, message_text: str) -> str:
    """Resolve a HI code; venues with 2+ categories send a numbered web-cart link."""
    sender_phone = normalize_phone(sender_phone)
    match = _VENUE_CODE_PATTERN.search(message_text)
    if match is not None:
        venue_code = match.group(0).upper()
        venue = _active_venue_by_code(db, venue_code)
        _forget_selection(sender_phone)
        if venue is None:
            send_whatsapp_text(phone=sender_phone, text=INVALID_VENUE_REPLY)
            return INVALID_VENUE_REPLY

        categories = active_categories(db=db, venue=venue)
        if len(categories) >= 2:
            _SELECTION_SESSIONS[_selection_key(sender_phone, venue.venue_code)] = _SelectionSession(
                venue_code=venue.venue_code
            )
            return _send_category_prompt(phone=sender_phone, venue=venue, categories=categories)
        # Zero or one category keeps the legacy one-step booking link flow intact.
        return _send_booking_link(db=db, phone=sender_phone, venue=venue)

    session = _active_selection(sender_phone)
    if session is None:
        send_whatsapp_text(phone=sender_phone, text=INVALID_VENUE_REPLY)
        return INVALID_VENUE_REPLY

    venue = _active_venue_by_code(db, session.venue_code)
    if venue is None:
        _forget_selection(sender_phone)
        send_whatsapp_text(phone=sender_phone, text=INVALID_VENUE_REPLY)
        return INVALID_VENUE_REPLY

    if session.step == SELECT_CATEGORY_MARKER:
        categories = active_categories(db=db, venue=venue)
        chosen = _choose_reply(message_text, categories)
        if chosen is None:
            return _send_category_prompt(
                phone=sender_phone,
                venue=venue,
                categories=categories,
                note="Sorry, I did not understand that choice.",
            )
        facilities = active_facilities_for_category(db=db, venue=venue, category=chosen)
        if not facilities:
            return _send_category_prompt(
                phone=sender_phone,
                venue=venue,
                categories=categories,
                note=f"No active units are available in {chosen}.",
            )
        _forget_selection(sender_phone)
        return _send_booking_link(
            db=db, phone=sender_phone, venue=venue, category=chosen
        )

    category = session.category or ""
    facilities = active_facilities_for_category(db=db, venue=venue, category=category)
    chosen = _choose_reply(message_text, [facility.name for facility in facilities])
    if chosen is None:
        return _send_facility_prompt(
            phone=sender_phone,
            venue=venue,
            category=category,
            facilities=facilities,
            note="Sorry, I did not understand that choice.",
        )
    selected = next(facility for facility in facilities if facility.name == chosen)
    _forget_selection(sender_phone)
    return _send_booking_link(db=db, phone=sender_phone, venue=venue, facility=selected)
