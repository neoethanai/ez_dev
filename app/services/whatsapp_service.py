import logging
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from time import monotonic
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import create_access_token, decode_access_token, normalize_phone
from app.models.booking import Booking
from app.models.user import User
from app.models.venue import Facility, Venue

logger = logging.getLogger(__name__)

INVALID_VENUE_REPLY = (
    "We couldn't find that Venue Code—please check the code on the venue's QR "
    "standee and try again"
)
NEW_VENUE_PROMPT = (
    "Hi! Please scan the venue's QR standee or reply with its Venue Code to book there."
)
UNSUPPORTED_MESSAGE_REPLY = (
    "I can only read text messages. Please reply with the venue's Venue Code "
    "(for example SHAKTI01) or tap one of the options above."
)
SELECT_CATEGORY_MARKER = "SELECT_CATEGORY"
SELECT_FACILITY_MARKER = "SELECT_FACILITY"
WHATSAPP_SESSION_MINUTES = 30
WHATSAPP_SESSION_PURPOSE = "wa_booking_session"
WHATSAPP_SELECTION_TTL_SECONDS = 30 * 60
_VENUE_CODE_PATTERN = re.compile(r"\b[A-Za-z][A-Za-z0-9]{2,19}\b")
_MENU_STOPWORDS = {
    "HI", "HIGH", "HELLO", "HEY", "HELP", "NEED", "MENU", "BOOK", "BOOKING",
    "BOOKINGS", "MY", "PASS", "PASSES", "REFUND", "REFUNDS", "DISPUTE",
    "CANCEL", "CANCELLED", "RESCHEDULE", "TICKET", "TICKETS", "NEW", "VENUE",
    "CODE", "CODES", "SCAN", "QR", "STANDEE", "YES", "NO", "THANK", "THANKS",
    "PLEASE", "SELECT", "CATEGORY", "CATEGORIES", "PAST", "VIEW", "SHOW",
    "HISTORY", "BACK", "START", "REPLY", "ENTER", "WANT", "WOULD", "LIKE",
    "WHERE", "IS", "WHAT", "WHEN", "WHY", "HOW", "STATUS", "DO", "DOES", "I",
    "WE", "OUR", "THE", "A", "AN", "ANY", "ALL", "HAVE", "HAS", "AM", "ARE",
    "BEEN", "FOR", "TO", "ON", "IN", "AT", "OF", "IT", "THIS", "THAT", "THERE",
    "HERE", "FROM", "ABOUT", "WITH",
}
_PASS_KEYWORDS = ("refund", "dispute", "cancel", "reschedule", "pass", "ticket")
_MAX_REPLY_BUTTONS = 3
_MAX_LIST_ROWS = 5
_BUTTON_TITLE_LIMIT = 20
_ROW_TITLE_LIMIT = 24
_ROW_DESCRIPTION_LIMIT = 72
_FOOTER_LIMIT = 62


@dataclass
class _SelectionSession:
    """Short-lived two-step menu state for one WhatsApp sender."""

    venue_code: str
    last_venue_id: int | None = None
    step: str = SELECT_CATEGORY_MARKER
    category: str | None = None
    created_at: float = field(default_factory=monotonic)


_SELECTION_SESSIONS: dict[str, _SelectionSession] = {}
# phone -> (last scoped venue id, venue code, last seen monotonic time)
_VENUE_SESSIONS: dict[str, tuple[int, str, float]] = {}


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
    for key, session in matches:
        if (key, session) not in current:
            _SELECTION_SESSIONS.pop(key, None)
    if not current:
        return None
    return max(current, key=lambda pair: pair[1].created_at)[1]


def _scope_venue(phone: str, venue: Venue) -> None:
    """Pin one phone to a single venue; never infer venues from a global list."""
    _VENUE_SESSIONS[phone] = (venue.id, venue.venue_code, monotonic())


def current_venue_id(phone: str) -> int | None:
    """Return the venue this sender last interacted with, within the session TTL."""
    record = _VENUE_SESSIONS.get(phone)
    if record is None:
        return None
    if monotonic() - record[2] > WHATSAPP_SELECTION_TTL_SECONDS:
        _VENUE_SESSIONS.pop(phone, None)
        return None
    return record[0]


def clear_whatsapp_selections() -> None:
    """Test helper: drop all in-flight menus and venue scopes."""
    _SELECTION_SESSIONS.clear()
    _VENUE_SESSIONS.clear()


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
    except httpx.HTTPStatusError as exc:
        # A wrong WHATSAPP_PHONE_NUMBER_ID shows up here as a 400/404 and used to be invisible.
        logger.error(
            "WhatsApp Cloud API rejected WHATSAPP_PHONE_NUMBER_ID=%s (HTTP %s): %s",
            settings.WHATSAPP_PHONE_NUMBER_ID,
            exc.response.status_code,
            exc.response.text[:300],
        )
        return {"status": "error", "error": str(exc)}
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
    base_url = _public_base_url()
    facility_param = f"&facility_id={facility_id}" if facility_id is not None else ""
    category_param = f"&category={quote(category.strip(), safe='')}" if category and category.strip() else ""
    return (
        f"{base_url}/book/{venue_code.strip().upper()}"
        f"?source=whatsapp&wa_token={quote(wa_token, safe='')}{facility_param}{category_param}"
    )


def _public_base_url() -> str:
    """Resolve the public origin used in all customer-facing WhatsApp links."""
    configured = str(getattr(settings, "PUBLIC_BASE_URL", "") or "").strip()
    return (configured or settings.FRONTEND_BASE_URL).rstrip("/")


def _clip(text: str, limit: int) -> str:
    """Fit Meta's per-field character limits without losing a readable label."""
    cleaned = " ".join(str(text).split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(limit - 1, 0)].rstrip() + "…"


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
                "parameters": {"display_text": _clip(button_text, _BUTTON_TITLE_LIMIT), "url": url},
            },
        },
    }


def build_ticket_cta_payload(phone: str, body_text: str, url: str) -> dict[str, Any]:
    """Build the direct ENTRY PASS CTA URL button for one booking."""
    return {
        "messaging_product": "whatsapp",
        "to": phone,
        "type": "interactive",
        "interactive": {
            "type": "cta_url",
            "header": {"type": "text", "text": "EzziBook"},
            "body": {"text": body_text},
            "footer": {"text": "Show your ENTRY PASS at the counter"},
            "action": {
                "name": "cta_url",
                "parameters": {"display_text": "View Pass", "url": url},
            },
        },
    }


def build_reply_buttons_payload(
    phone: str,
    body_text: str,
    buttons: list[tuple[str, str]],
    footer: str = "Tap a button to continue",
) -> dict[str, Any]:
    """Build at most three reply buttons, each within Meta's 20-character cap."""
    safe_buttons = [
        {"type": "reply", "reply": {"id": str(button_id), "title": _clip(title, _BUTTON_TITLE_LIMIT)}}
        for button_id, title in buttons[:_MAX_REPLY_BUTTONS]
    ]
    return {
        "messaging_product": "whatsapp",
        "to": phone,
        "type": "interactive",
        "interactive": {
            "type": "button",
            "header": {"type": "text", "text": "EzziBook"},
            "body": {"text": body_text},
            "footer": {"text": _clip(footer, _FOOTER_LIMIT)},
            "action": {"buttons": safe_buttons},
        },
    }


def build_list_payload(
    phone: str,
    body_text: str,
    rows: list[tuple[str, str, str]],
    section_title: str = "Recent Options",
    button_title: str = "View Options",
    footer: str = "Tap a row to continue",
) -> dict[str, Any]:
    """Build at most five list rows, each within Meta's 24-character title cap."""
    safe_rows = [
        {
            "id": str(row_id),
            "title": _clip(title, _ROW_TITLE_LIMIT),
            "description": _clip(description, _ROW_DESCRIPTION_LIMIT),
        }
        for row_id, title, description in rows[:_MAX_LIST_ROWS]
    ]
    return {
        "messaging_product": "whatsapp",
        "to": phone,
        "type": "interactive",
        "interactive": {
            "type": "list",
            "header": {"type": "text", "text": "EzziBook"},
            "body": {"text": body_text},
            "footer": {"text": _clip(footer, _FOOTER_LIMIT)},
            "action": {
                "button": _clip(button_title, _BUTTON_TITLE_LIMIT),
                "sections": [
                    {
                        "title": _clip(section_title, _ROW_TITLE_LIMIT),
                        "rows": safe_rows,
                    }
                ],
            },
        },
    }


def _offline_interactive() -> bool:
    """Dev/test/offline senders need a text mirror of every interactive message."""
    return (
        settings.APP_ENV.strip().lower() in {"dev", "test"}
        or not settings.WHATSAPP_ACCESS_TOKEN
        or not settings.WHATSAPP_PHONE_NUMBER_ID
    )


def _send_interactive_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Send an interactive message through the Cloud API (offline-safe in tests)."""
    return _send_cloud_api_payload(payload)


def send_whatsapp_booking_cta(
    phone: str,
    body_text: str,
    url: str,
    button_text: str = "Book Slot Now",
) -> dict[str, Any]:
    """Send the interactive booking button, falling back to plain text in dev/offline mode."""
    if _offline_interactive():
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


def _active_venue_by_id(db: Session, venue_id: int) -> Venue | None:
    return db.execute(
        select(Venue).where(Venue.id == venue_id, Venue.is_paid_active.is_(True))
    ).scalars().first()


def _phone_variants(phone: str) -> list[str]:
    """Match bookings stored with or without the E.164 plus sign."""
    normalized = normalize_phone(phone)
    digits = re.sub(r"\D", "", normalized)
    return list(dict.fromkeys([normalized, digits, f"+{digits}", f"0{digits[-10:]}"]))


def _customer_user_ids(db: Session, phone: str) -> list[int]:
    variants = _phone_variants(phone)
    return list(db.execute(select(User.id).where(User.phone.in_(variants))).scalars().all())


def customer_bookings(db: Session, phone: str) -> list[Booking]:
    """All bookings belonging to this WhatsApp sender, newest first."""
    variants = _phone_variants(phone)
    user_ids = _customer_user_ids(db, phone)
    return list(
        db.execute(
            select(Booking)
            .where(
                or_(
                    Booking.customer_phone.in_(variants),
                    Booking.user_id.in_(user_ids),
                )
            )
            .order_by(Booking.created_at.desc())
            .limit(100)
        ).scalars().all()
    )


def _booking_needs_attention(booking: Booking) -> bool:
    statuses = {
        str(booking.payment_status or "").upper(),
        str(booking.status or "").upper(),
    }
    return bool(statuses & {"REFUND_DUE", "PARTIAL_REFUND_DUE", "REFUND_DISPUTED"})


def _booking_is_upcoming(booking: Booking) -> bool:
    if booking.slot_date is None or booking.start_time is None:
        return False
    ist = ZoneInfo("Asia/Kolkata")
    slot_at = datetime.combine(booking.slot_date, booking.start_time, tzinfo=ist)
    return slot_at >= datetime.now(ist)


def _created_sort_key(booking: Booking) -> float:
    return booking.created_at.timestamp() if booking.created_at is not None else 0.0


def recent_bookings(db: Session, phone: str, limit: int = _MAX_LIST_ROWS) -> list[Booking]:
    """Five passes, with refund issues and upcoming confirmed passes first."""
    rows = customer_bookings(db, phone)

    def priority(booking: Booking) -> tuple[int, float]:
        if _booking_needs_attention(booking):
            rank = 0
        elif str(booking.status or "").upper() == "CONFIRMED" and _booking_is_upcoming(booking):
            rank = 1
        else:
            rank = 2
        return rank, -_created_sort_key(booking)

    rows.sort(key=priority)
    return rows[:limit]


def recent_venues(db: Session, phone: str, limit: int = _MAX_LIST_ROWS) -> list[Venue]:
    """Only venues this sender has actually booked, most recently visited first."""
    variants = _phone_variants(phone)
    user_ids = _customer_user_ids(db, phone)
    venue_ids = [
        int(row[0])
        for row in db.execute(
            select(Booking.venue_id, func.max(Booking.created_at).label("last_seen"))
            .where(
                or_(
                    Booking.customer_phone.in_(variants),
                    Booking.user_id.in_(user_ids),
                )
            )
            .group_by(Booking.venue_id)
            .order_by(func.max(Booking.created_at).desc())
            .limit(limit)
        ).all()
    ]
    if not venue_ids:
        return []
    venues = {
        venue.id: venue
        for venue in db.execute(select(Venue).where(Venue.id.in_(venue_ids))).scalars().all()
    }
    return [venues[venue_id] for venue_id in venue_ids if venue_id in venues]


def _has_history(db: Session, phone: str) -> bool:
    return bool(customer_bookings(db, phone)) or current_venue_id(phone) is not None


def _send_returning_menu(phone: str) -> str:
    _send_interactive_payload(
        build_reply_buttons_payload(
            phone,
            "Welcome back! What would you like to do?",
            [
                ("MENU_PASSES", "My Passes & Refunds"),
                ("BOOK_PAST_VENUES", "Book Past Venue"),
                ("NEW_VENUE_CODE", "New Venue Code"),
            ],
        )
    )
    return "Welcome back! Choose My Passes & Refunds, Book Past Venue, or New Venue Code."


def _send_new_venue_prompt(phone: str, with_help: bool = False) -> str:
    text = NEW_VENUE_PROMPT
    if with_help:
        text += " Need Help is below if you are stuck."
    send_whatsapp_text(phone=phone, text=text)
    if with_help:
        _send_interactive_payload(
            build_reply_buttons_payload(phone, "Need assistance?", [("NEED_HELP", "Need Help")])
        )
    return text


def _send_ticket_cta(phone: str, booking: Booking) -> str:
    url = f"{_public_base_url()}/ticket/{booking.booking_code}"
    body_text = f"Your ENTRY PASS {booking.booking_code} is ready."
    _send_interactive_payload(build_ticket_cta_payload(phone, body_text, url))
    return body_text


def _send_passes_menu(db: Session, phone: str) -> str:
    bookings = recent_bookings(db, phone)
    if not bookings:
        text = (
            "You don't have any passes yet. Scan a venue's QR standee or reply with its "
            "Venue Code to book your first slot."
        )
        send_whatsapp_text(phone=phone, text=text)
        return text
    if len(bookings) == 1:
        return _send_ticket_cta(phone, bookings[0])
    rows: list[tuple[str, str, str]] = []
    for booking in bookings:
        venue = db.get(Venue, booking.venue_id)
        venue_name = venue.name if venue is not None else "Venue"
        status = _booking_needs_attention(booking) and "Needs attention" or "Entry pass"
        rows.append(
            (
                f"PASS:{booking.booking_code}",
                f"{booking.booking_code} • {venue_name}",
                f"{status} · {booking.slot_date or 'Date on pass'}",
            )
        )
    history_url = f"{_public_base_url()}/my-bookings"
    body_text = (
        f"You have {len(bookings)} recent passes. Tap a row to open its ENTRY PASS. "
        f"Full history: {history_url}"
    )
    _send_interactive_payload(
        build_list_payload(
            phone,
            body_text,
            rows,
            section_title="Recent Passes",
            button_title="View Passes",
            footer="Tap a pass for its ENTRY PASS",
        )
    )
    return body_text


def _send_past_venues_menu(db: Session, phone: str) -> str:
    venues = recent_venues(db, phone)
    if not venues:
        return _send_new_venue_prompt(phone)
    if len(venues) == 1:
        return _handle_venue_scope(db, phone, venues[0])
    rows = [
        (f"VENUE:{venue.id}", venue.name, venue.city or "Visited venue")
        for venue in venues
    ]
    body_text = "Choose a venue you've booked before. New venue? Scan its QR standee."
    _send_interactive_payload(
        build_list_payload(
            phone,
            body_text,
            rows,
            section_title="Recent Venues",
            button_title="View Venues",
            footer="Only venues you have visited are listed",
        )
    )
    return body_text


def _send_venue_menu(phone: str, venue: Venue, categories: list[str]) -> None:
    """Category buttons/list for one venue only, always with a passes escape hatch."""
    greeting = f"Welcome to {venue.name}!"
    buttons: list[tuple[str, str]] = [
        (f"CAT:{venue.id}:{category}", f"Book {category}")
        for category in categories[:2]
    ]
    buttons.append(("MENU_PASSES", "My Passes & Refunds"))
    _send_interactive_payload(
        build_reply_buttons_payload(
            phone,
            f"{greeting} What would you like to do?",
            buttons,
            footer=f"Booking at {venue.name}",
        )
    )
    if len(categories) > 2:
        rows = [
            (f"CAT:{venue.id}:{category}", f"Book {category}", venue.name)
            for category in categories[:_MAX_LIST_ROWS]
        ]
        _send_interactive_payload(
            build_list_payload(
                phone,
                f"{greeting} Choose a category:",
                rows,
                section_title="Categories",
                button_title="View Categories",
                footer=f"Only {venue.name} categories are shown",
            )
        )


def _handle_venue_scope(
    db: Session, phone: str, venue: Venue, category: str | None = None
) -> str:
    """Scope all follow-up state to one venue and show only that venue's menu."""
    _forget_selection(phone)
    _scope_venue(phone, venue)
    categories = active_categories(db=db, venue=venue)
    _send_venue_menu(phone, venue, categories)
    if category and category in categories:
        return _send_booking_link(db=db, phone=phone, venue=venue, category=category)
    if len(categories) >= 2:
        _SELECTION_SESSIONS[_selection_key(phone, venue.venue_code)] = _SelectionSession(
            venue_code=venue.venue_code, last_venue_id=venue.id
        )
        return _send_category_prompt(phone=phone, venue=venue, categories=categories)
    # Zero or one category keeps the legacy one-step booking link flow intact.
    return _send_booking_link(db=db, phone=phone, venue=venue)


def _candidate_venue_codes(message_text: str) -> list[str]:
    """Words that could be a Venue Code, excluding normal menu phrasing."""
    return [
        token
        for token in _VENUE_CODE_PATTERN.findall(message_text.upper())
        if token not in _MENU_STOPWORDS and not token.isdigit()
    ]


def _owns_booking(db: Session, phone: str, booking: Booking) -> bool:
    variants = _phone_variants(phone)
    if booking.customer_phone in variants:
        return True
    user = db.get(User, booking.user_id)
    return user is not None and user.phone in variants


def _handle_callback(db: Session, phone: str, callback_id: str) -> str:
    if callback_id == "MENU_PASSES":
        return _send_passes_menu(db, phone)
    if callback_id == "BOOK_PAST_VENUES":
        return _send_past_venues_menu(db, phone)
    if callback_id == "NEW_VENUE_CODE":
        return _send_new_venue_prompt(phone, with_help=True)
    if callback_id == "NEED_HELP":
        text = (
            "Scan a venue's QR standee to get its Venue Code, then reply with that "
            "code to book. For an existing pass, choose My Passes & Refunds."
        )
        send_whatsapp_text(phone=phone, text=text)
        return text
    if callback_id.startswith("PASS:"):
        code = callback_id.split(":", 1)[1]
        booking = db.execute(
            select(Booking).where(Booking.booking_code == code)
        ).scalars().first()
        if booking is None or not _owns_booking(db, phone, booking):
            return _send_passes_menu(db, phone)
        return _send_ticket_cta(phone, booking)
    if callback_id.startswith("VENUE:"):
        try:
            venue_id = int(callback_id.split(":", 1)[1])
        except ValueError:
            return _send_past_venues_menu(db, phone)
        venue = _active_venue_by_id(db, venue_id)
        if venue is None:
            send_whatsapp_text(phone=phone, text=INVALID_VENUE_REPLY)
            return INVALID_VENUE_REPLY
        return _handle_venue_scope(db, phone, venue)
    if callback_id.startswith("CAT:"):
        parts = callback_id.split(":", 2)
        if len(parts) == 3:
            try:
                venue_id = int(parts[1])
            except ValueError:
                venue_id = -1
            venue = _active_venue_by_id(db, venue_id)
            if venue is not None:
                return _handle_venue_scope(db, phone, venue, category=parts[2])
    return _send_returning_menu(phone)


def _handle_selection_reply(db: Session, phone: str, message_text: str) -> str | None:
    """Keep the numbered category/unit menus working inside an active venue scope."""
    session = _active_selection(phone)
    if session is None:
        return None
    venue = _active_venue_by_code(db, session.venue_code)
    if venue is None:
        _forget_selection(phone)
        return None
    if session.step == SELECT_CATEGORY_MARKER:
        categories = active_categories(db=db, venue=venue)
        chosen = _choose_reply(message_text, categories)
        if chosen is None:
            return None
        facilities = active_facilities_for_category(db=db, venue=venue, category=chosen)
        if not facilities:
            return _send_category_prompt(
                phone=phone,
                venue=venue,
                categories=categories,
                note=f"No active units are available in {chosen}.",
            )
        _forget_selection(phone)
        return _send_booking_link(db=db, phone=phone, venue=venue, category=chosen)
    category = session.category or ""
    facilities = active_facilities_for_category(db=db, venue=venue, category=category)
    chosen = _choose_reply(message_text, [facility.name for facility in facilities])
    if chosen is None:
        return None
    selected = next(facility for facility in facilities if facility.name == chosen)
    _forget_selection(phone)
    return _send_booking_link(db=db, phone=phone, venue=venue, facility=selected)


def handle_unsupported_whatsapp_message(db: Session, sender_phone: str) -> str:
    """Reply to media/sticker/location messages instead of dropping them silently."""
    phone = normalize_phone(sender_phone)
    send_whatsapp_text(phone=phone, text=UNSUPPORTED_MESSAGE_REPLY)
    return UNSUPPORTED_MESSAGE_REPLY


def handle_incoming_whatsapp_message(
    db: Session,
    sender_phone: str,
    message_text: str,
    button_id: str | None = None,
) -> str:
    """Route one inbound WhatsApp message with strict venue-code isolation."""
    sender_phone = normalize_phone(sender_phone)
    if button_id:
        return _handle_callback(db, sender_phone, button_id)

    text = (message_text or "").strip()
    selection_reply = _handle_selection_reply(db, sender_phone, text)
    if selection_reply is not None:
        return selection_reply

    for token in _candidate_venue_codes(text):
        venue = _active_venue_by_code(db, token)
        if venue is not None:
            return _handle_venue_scope(db, sender_phone, venue)

    if _candidate_venue_codes(text):
        # Invalid code: offer history shortcuts first, keep the error text last.
        if _has_history(db, sender_phone):
            _send_interactive_payload(
                build_reply_buttons_payload(
                    sender_phone,
                    "Let's get you back on track.",
                    [
                        ("MENU_PASSES", "My Passes & Refunds"),
                        ("BOOK_PAST_VENUES", "Book Past Venue"),
                    ],
                )
            )
        send_whatsapp_text(phone=sender_phone, text=INVALID_VENUE_REPLY)
        return INVALID_VENUE_REPLY

    lowered = text.casefold()
    if any(keyword in lowered for keyword in _PASS_KEYWORDS):
        return _send_passes_menu(db, sender_phone)
    if "past" in lowered and "venue" in lowered:
        return _send_past_venues_menu(db, sender_phone)
    if "new venue" in lowered or "venue code" in lowered:
        return _send_new_venue_prompt(sender_phone, with_help=True)
    if _has_history(db, sender_phone):
        return _send_returning_menu(sender_phone)
    return _send_new_venue_prompt(sender_phone, with_help=True)
