import concurrent.futures.thread as _futures_thread
import hashlib
import logging
import os
import re
import secrets
import sys
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from time import monotonic
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import create_access_token, decode_access_token, normalize_phone
from app.models.booking import Booking
from app.models.user import User
from app.models.venue import Facility, Venue
from app.models.whatsapp_link import WhatsAppLinkUse
from app.services import availability_service

logger = logging.getLogger(__name__)


class _DaemonThreadPoolExecutor(ThreadPoolExecutor):
    """ThreadPoolExecutor whose worker threads never delay interpreter exit."""

    def _adjust_thread_count(self) -> None:
        if self._idle_semaphore.acquire(timeout=0):
            return
        num_threads = len(self._threads)
        if num_threads >= self._max_workers:
            return
        worker = _futures_thread.threading.Thread(
            name=f"{self._thread_name_prefix or self}_{num_threads}",
            target=_futures_thread._worker,
            args=(
                _futures_thread.weakref.ref(
                    self, lambda _, q=self._work_queue: q.put(None)
                ),
                self._work_queue,
                self._initializer,
                self._initargs,
            ),
            daemon=True,
        )
        worker.start()
        self._threads.add(worker)
        _futures_thread._threads_queues[worker] = self._work_queue


# Meta HTTP calls run off the request thread so a slow Graph API never blocks a
# booking request. Four daemon workers absorb bursts; callers wait at most 5s.
_CLOUD_API_EXECUTOR = _DaemonThreadPoolExecutor(max_workers=4, thread_name_prefix="wa-cloud")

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
# Read-only pass tokens stay reusable until they expire so a customer can open
# their ENTRY PASS at the venue gate without another OTP round-trip.
WHATSAPP_PASS_PURPOSE = "wa_pass_view"
WHATSAPP_PASS_TTL_DAYS = 30
WHATSAPP_SELECTION_TTL_SECONDS = 30 * 60
WHATSAPP_LINK_USED_DETAIL = (
    "This WhatsApp booking link has already been used. "
    "Please ask for a fresh link on WhatsApp or sign in with OTP."
)
WHATSAPP_LINK_EXPIRED_DETAIL = "Link expired"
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
    """Dispatch a Meta Cloud API payload on the daemon worker pool.

    Booking and OTP flows only wait up to 5 seconds; a stalled Graph API call
    returns a timeout marker instead of extending the customer's request.
    """
    future = _CLOUD_API_EXECUTOR.submit(_post_cloud_api_payload, payload)
    try:
        return future.result(timeout=5.0)
    except FuturesTimeoutError:
        logger.warning("WhatsApp Cloud API timed out after 5s; payload discarded")
        return {"status": "timeout"}
    except Exception as exc:  # delivery failures must never break booking/OTP
        logger.warning("WhatsApp Cloud API worker failed: %s", exc)
        return {"status": "error", "error": str(exc)}


def _post_cloud_api_payload(payload: dict[str, Any]) -> dict[str, Any]:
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


def send_whatsapp_utility_template(
    phone: str,
    template_name: str,
    parameters: list[str],
) -> dict[str, Any]:
    """Send a WhatsApp UTILITY template (e.g. an automated booking reminder)."""
    payload: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "to": phone,
        "type": "template",
        "template": {
            "name": template_name,
            "language": {"code": "en"},
            "components": [
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": str(parameter)} for parameter in parameters
                    ],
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
    """Issue a short-lived signed token bound to the WhatsApp sender phone.

    Each token carries a random ``jti`` nonce. Once a booking completes with the
    token, the nonce is recorded as consumed, so the link cannot be replayed.
    """
    return create_access_token(
        {
            "sub": phone,
            "purpose": WHATSAPP_SESSION_PURPOSE,
            "venue_code": venue_code.strip().upper(),
            "jti": secrets.token_urlsafe(18),
        },
        expires_delta=timedelta(minutes=WHATSAPP_SESSION_MINUTES),
    )


def decode_whatsapp_booking_token(wa_token: str, allow_expired: bool = False) -> dict[str, Any]:
    """Validate a WhatsApp booking token and return its claims.

    Expired, tampered and wrong-purpose links all fail closed with a single
    customer-facing message so the UI can hide the booking form. The checkout
    path passes ``allow_expired=True``: a link that was valid at page load still
    finalises because the customer's authenticated session already proved it.
    """
    try:
        payload = decode_access_token(wa_token, verify_exp=not allow_expired)
    except HTTPException as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=WHATSAPP_LINK_EXPIRED_DETAIL,
        ) from exc
    subject = payload.get("sub")
    if payload.get("purpose") != WHATSAPP_SESSION_PURPOSE or not isinstance(subject, str) or not subject:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=WHATSAPP_LINK_EXPIRED_DETAIL,
        )
    return payload


def create_whatsapp_pass_token(phone: str, booking_code: str | None = None) -> str:
    """Issue a reusable, read-only ENTRY PASS token bound to the sender phone.

    Unlike the booking link in :func:`create_whatsapp_booking_token`, this token
    is never burned: the customer can reopen the pass at the gate until expiry.
    An optional ``booking_code`` scopes it to one booking (or cart group).
    """
    claims: dict[str, Any] = {
        "sub": phone,
        "purpose": WHATSAPP_PASS_PURPOSE,
        "scope": "pass_view",
        "jti": secrets.token_urlsafe(18),
    }
    if booking_code and booking_code.strip():
        claims["booking_code"] = booking_code.strip().upper()
    return create_access_token(
        claims, expires_delta=timedelta(days=WHATSAPP_PASS_TTL_DAYS)
    )


def decode_whatsapp_pass_token(wa_token: str) -> dict[str, Any]:
    """Validate a read-only WhatsApp pass token and return its claims."""
    payload = decode_access_token(wa_token)
    subject = payload.get("sub")
    if payload.get("purpose") != WHATSAPP_PASS_PURPOSE or not isinstance(subject, str) or not subject:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid WhatsApp pass token",
        )
    return payload


def whatsapp_pass_viewer(
    db: Session,
    wa_token: str,
    *,
    booking_code: str | None = None,
    cart_group_code: str | None = None,
) -> User | None:
    """Resolve the read-only viewer for a pass token without minting a session.

    A token bound to one booking only opens that booking (or its shared cart
    group); a phone-scoped token opens every pass that phone owns.
    """
    claims = decode_whatsapp_pass_token(wa_token)
    bound = str(claims.get("booking_code") or "").strip().upper()
    if bound:
        allowed = {
            str(code).strip().upper()
            for code in (booking_code, cart_group_code)
            if code
        }
        if bound not in allowed:
            return None
    phone = normalize_phone(str(claims["sub"]))
    return db.execute(select(User).where(User.phone == phone)).scalars().first()


def _token_nonce(claims: dict[str, Any], raw_token: str) -> str:
    """Stable nonce for a token, with a hash fallback for pre-nonce tokens."""
    jti = claims.get("jti")
    if isinstance(jti, str) and jti.strip():
        return jti.strip()
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def is_whatsapp_booking_token_used(
    db: Session, wa_token: str, claims: dict[str, Any] | None = None
) -> bool:
    """True once a booking has been completed with this signed link."""
    resolved = claims or decode_whatsapp_booking_token(wa_token)
    nonce = _token_nonce(resolved, wa_token)
    return (
        db.execute(select(WhatsAppLinkUse.id).where(WhatsAppLinkUse.nonce == nonce)).first()
        is not None
    )


def consume_whatsapp_booking_token(
    db: Session,
    wa_token: str,
    *,
    booking_code: str | None = None,
    expected_phone: str | None = None,
    expected_venue_code: str | None = None,
) -> None:
    """Atomically burn a WhatsApp link so it can never create a second booking.

    Called inside the booking transaction: a slot conflict rolls the consumption
    back with the booking, while a successful commit makes the link single-use.
    """
    claims = decode_whatsapp_booking_token(wa_token, allow_expired=True)
    subject = normalize_phone(str(claims.get("sub") or ""))
    if expected_phone is not None and subject != normalize_phone(expected_phone):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="This WhatsApp link belongs to a different phone number.",
        )
    token_venue = str(claims.get("venue_code") or "").strip().upper()
    if expected_venue_code is not None and token_venue != expected_venue_code.strip().upper():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="This WhatsApp link is for a different venue.",
        )
    nonce = _token_nonce(claims, wa_token)
    if is_whatsapp_booking_token_used(db, wa_token, claims):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=WHATSAPP_LINK_USED_DETAIL
        )
    db.add(
        WhatsAppLinkUse(
            nonce=nonce,
            phone=subject,
            venue_code=token_venue,
            booking_code=booking_code,
        )
    )
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=WHATSAPP_LINK_USED_DETAIL
        ) from exc


def build_whatsapp_booking_url(
    venue_code: str,
    wa_token: str,
    facility_id: int | None = None,
    category: str | None = None,
) -> str:
    """Build the seamless booking URL carrying the signed WhatsApp session token."""
    base_url = public_base_url()
    facility_param = f"&facility_id={facility_id}" if facility_id is not None else ""
    category_param = f"&category={quote(category.strip(), safe='')}" if category and category.strip() else ""
    return (
        f"{base_url}/book/{venue_code.strip().upper()}"
        f"?source=whatsapp&wa_token={quote(wa_token, safe='')}{facility_param}{category_param}"
    )


def build_whatsapp_pass_url(booking_code: str, phone: str) -> str:
    """Build a reusable, zero-login ENTRY PASS URL for one booking or cart group."""
    token = create_whatsapp_pass_token(phone, booking_code)
    return (
        f"{public_base_url()}/ticket/{booking_code.strip().upper()}"
        f"?source=whatsapp&wa_token={quote(token, safe='')}"
    )


def build_whatsapp_bookings_url(phone: str) -> str:
    """Build the reusable My Bookings URL carrying a phone-scoped pass token."""
    token = create_whatsapp_pass_token(phone)
    return (
        f"{public_base_url()}/my-bookings"
        f"?source=whatsapp&wa_token={quote(token, safe='')}"
    )


def public_base_url() -> str:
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
    button_text: str = "Click Here",
    footer_text: str = "",
) -> dict[str, Any]:
    """Build a Meta Cloud API interactive CTA URL button payload.

    Schema per Meta: ``type="interactive"`` -> ``interactive.type="cta_url"`` with
    a required ``body.text`` and ``action.name="cta_url"`` whose ``parameters``
    carry a <=20 character ``display_text`` and an https ``url``. ``header`` and
    ``footer`` are optional, so the bubble stays one short line plus one footer.
    """
    interactive: dict[str, Any] = {
        "type": "cta_url",
        "header": {"type": "text", "text": "EzziBook"},
        "body": {"text": body_text},
        "action": {
            "name": "cta_url",
            "parameters": {
                "display_text": _clip(button_text, _BUTTON_TITLE_LIMIT),
                "url": url,
            },
        },
    }
    if footer_text.strip():
        interactive["footer"] = {"text": _clip(footer_text, _FOOTER_LIMIT)}
    return {
        "messaging_product": "whatsapp",
        "to": phone,
        "type": "interactive",
        "interactive": interactive,
    }


def build_ticket_cta_payload(
    phone: str,
    body_text: str,
    url: str,
    button_text: str = "View Entry Pass",
    footer_text: str = "Show your ENTRY PASS at the counter",
) -> dict[str, Any]:
    """Build the direct ENTRY PASS CTA URL button for one booking."""
    return {
        "messaging_product": "whatsapp",
        "to": phone,
        "type": "interactive",
        "interactive": {
            "type": "cta_url",
            "header": {"type": "text", "text": "EzziBook"},
            "body": {"text": body_text},
            "footer": {"text": _clip(footer_text, _FOOTER_LIMIT)},
            "action": {
                "name": "cta_url",
                "parameters": {
                    "display_text": _clip(button_text, _BUTTON_TITLE_LIMIT),
                    "url": url,
                },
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
    """Build a single-section interactive list (at most five rows)."""
    return build_multi_list_payload(
        phone=phone,
        body_text=body_text,
        sections=[(section_title, rows)],
        button_title=button_title,
        footer=footer,
    )


def build_multi_list_payload(
    phone: str,
    body_text: str,
    sections: list[tuple[str, list[tuple[str, str, str]]]],
    button_title: str = "View Options",
    footer: str = "Tap a row to continue",
) -> dict[str, Any]:
    """Build up to ten list rows across sections, honouring Meta's caps.

    Each section holds at most five rows and each title is clipped to 24
    characters; the whole list never exceeds Meta's ten-row limit.
    """
    safe_sections: list[dict[str, Any]] = []
    remaining = _MAX_LIST_ROWS * 2
    for section_title, rows in sections:
        if remaining <= 0:
            break
        safe_rows = [
            {
                "id": str(row_id),
                "title": _clip(title, _ROW_TITLE_LIMIT),
                "description": _clip(description, _ROW_DESCRIPTION_LIMIT),
            }
            for row_id, title, description in rows[: min(_MAX_LIST_ROWS, remaining)]
        ]
        if not safe_rows:
            continue
        remaining -= len(safe_rows)
        safe_sections.append(
            {
                "title": _clip(section_title, _ROW_TITLE_LIMIT),
                "rows": safe_rows,
            }
        )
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
                "sections": safe_sections,
            },
        },
    }


def _offline_interactive() -> bool:
    """Only mirror interactives as text when there is no live sender at all.

    A dev box wired to real WhatsApp credentials (ngrok + live token) must still
    get the native button; ``APP_ENV=dev`` alone is not "offline".
    """
    return (
        settings.APP_ENV.strip().lower() == "test"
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
    button_text: str = "Click Here",
    footer_text: str = "",
) -> dict[str, Any]:
    """Send the interactive booking button, with a clean text fallback.

    Offline/test mode and any Cloud API rejection fall back to one short body
    plus the booking URL so the customer can still tap through.
    """
    if _offline_interactive():
        return send_whatsapp_text(phone=phone, text=f"{body_text}\n\nBook here: {url}")
    result = _send_cloud_api_payload(
        build_booking_cta_payload(
            phone=phone,
            body_text=body_text,
            url=url,
            button_text=button_text,
            footer_text=footer_text,
        )
    )
    if str(result.get("status", "")).lower() == "error":
        return send_whatsapp_text(phone=phone, text=f"{body_text}\n\nBook here: {url}")
    return result


def send_whatsapp_ticket_cta(
    phone: str,
    body_text: str,
    url: str,
    button_text: str = "View Entry Pass",
    footer_text: str = "Show your ENTRY PASS at the counter",
) -> dict[str, Any]:
    """Send the reusable ENTRY PASS button, with a text fallback on failure."""
    if _offline_interactive():
        return send_whatsapp_text(phone=phone, text=f"{body_text}\n\nView pass: {url}")
    result = _send_cloud_api_payload(
        build_ticket_cta_payload(
            phone=phone,
            body_text=body_text,
            url=url,
            button_text=button_text,
            footer_text=footer_text,
        )
    )
    if str(result.get("status", "")).lower() == "error":
        return send_whatsapp_text(phone=phone, text=f"{body_text}\n\nView pass: {url}")
    return result


def _interactive_failed(result: dict[str, Any]) -> bool:
    """True only when Meta actually rejected an interactive send."""
    return str(result.get("status", "")).lower() == "error"


def active_categories(db: Session, venue: Venue) -> list[str]:
    """Categories that still have at least one upcoming open slot."""
    live_facility_ids = availability_service.facility_ids_with_upcoming_slots(
        db=db, venue_ids=[venue.id]
    )
    if not live_facility_ids:
        return []
    rows = db.execute(
        select(Facility.category)
        .where(
            Facility.venue_id == venue.id,
            Facility.is_active.is_(True),
            Facility.id.in_(live_facility_ids),
            Facility.category.is_not(None),
            func.trim(Facility.category) != "",
        )
        .distinct()
    ).scalars().all()
    return sorted({str(value).strip() for value in rows if str(value).strip()}, key=str.casefold)


def active_facilities_for_category(db: Session, venue: Venue, category: str) -> list[Facility]:
    """Bookable units in one category, ordered for numbered replies."""
    live_facility_ids = availability_service.facility_ids_with_upcoming_slots(
        db=db, venue_ids=[venue.id]
    )
    if not live_facility_ids:
        return []
    rows = db.execute(
        select(Facility)
        .where(
            Facility.venue_id == venue.id,
            Facility.is_active.is_(True),
            Facility.id.in_(live_facility_ids),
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


def _first_line(text: str) -> str:
    """Meta list replies can carry a two-line title: label then venue name."""
    return next((line.strip() for line in str(text or "").splitlines() if line.strip()), "")


def _clean_category_label(text: str) -> str:
    """Normalise a category reply from buttons, lists or free text.

    Examples handled: ``Book Table Tennis\\nHealth & Sports Arena``,
    ``1. Table Tennis`` and plain ``Table Tennis``.
    """
    cleaned = _first_line(text)
    cleaned = re.sub(r"^\d+\s*[.)-]\s*", "", cleaned)
    cleaned = re.sub(r"^book\s+", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.split(r"\s*[•|—-]\s*", cleaned, maxsplit=1)[0]
    # Strip truncation markers from Meta-clipped titles (e.g. "Wooden Court B..." / "B…").
    cleaned = re.sub(r"(?:\.{3}|…)\s*$", "", cleaned).strip()
    return cleaned.strip()


def _match_category(reply: str, categories: list[str]) -> str | None:
    """Resolve one active category without treating the venue line as a choice."""
    cleaned = _clean_category_label(reply)
    if not cleaned:
        return None
    direct = _choose_reply(cleaned, categories)
    if direct is not None:
        return direct
    # A title such as "Book 1. Table Tennis" needs the numbering stripped too.
    unnumbered = re.sub(r"^\d+\s*[.)-]\s*", "", cleaned)
    chosen = _choose_reply(unnumbered, categories)
    if chosen is not None:
        return chosen
    # Truncated button/list titles (e.g. "Book Wooden Court B...") keep a prefix of the
    # real category name; match case-insensitively to the unique category.
    lowered = unnumbered.casefold()
    prefix_matches = [label for label in categories if label.casefold().startswith(lowered)]
    if len(prefix_matches) == 1:
        return prefix_matches[0]
    # Also tolerate a category label that was itself truncated before "Book " prefixing.
    contains_matches = [label for label in categories if lowered and lowered in label.casefold()]
    if len(contains_matches) == 1:
        return contains_matches[0]
    return None


def _send_category_prompt_fallback(
    phone: str, venue: Venue, categories: list[str], note: str = ""
) -> str:
    """Raw SELECT_CATEGORY text fallback, only when interactive send fails."""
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


def _format_rupees(paise: int) -> str:
    """Render integer paise as a crisp rupee label for WhatsApp body text."""
    amount = max(0, int(paise))
    if amount % 100 == 0:
        return f"₹{amount // 100}"
    return f"₹{amount / 100:.2f}"


def _starting_price_label(
    db: Session, venue: Venue, category: str | None = None
) -> str:
    """Lowest paid price (or a free note) among the bookable units in scope."""
    live_facility_ids = availability_service.facility_ids_with_upcoming_slots(
        db=db, venue_ids=[venue.id]
    )
    if not live_facility_ids:
        return ""
    query = select(Facility).where(
        Facility.venue_id == venue.id,
        Facility.is_active.is_(True),
        Facility.id.in_(live_facility_ids),
    )
    if category and category.strip():
        query = query.where(
            func.lower(func.trim(Facility.category)) == category.strip().lower()
        )
    facilities = list(db.execute(query).scalars().all())
    if not facilities:
        return ""
    paid_prices = [
        max(0, int(facility.price_per_slot_paise or 0))
        for facility in facilities
        if facility.is_paid_booking
    ]
    paid_prices = [price for price in paid_prices if price > 0]
    if not paid_prices:
        return "Free slots available"
    return f"From {_format_rupees(min(paid_prices))}"


def _booking_body_text(venue: Venue) -> str:
    """Two crisp lines, Namma-style: no raw URL and no category or price clutter."""
    return (
        f"Please click the link below to book your slot at {venue.name} 👇\n"
        "Pick a date → time → units, pay once for your cart."
    )


def _booking_footer_text(db: Session, venue: Venue, category: str | None = None) -> str:
    """Keep the Venue Code (plus the starting price) in Meta's small grey footer."""
    code = venue.venue_code.strip().upper()
    price_label = _starting_price_label(db=db, venue=venue, category=category)
    return f"{code} · {price_label}" if price_label else code


def _send_booking_link(
    db: Session,
    phone: str,
    venue: Venue,
    facility: Facility | None = None,
    category: str | None = None,
) -> str:
    body_text = _booking_body_text(venue)
    footer_text = _booking_footer_text(db=db, venue=venue, category=category)
    wa_token = create_whatsapp_booking_token(phone, venue.venue_code)
    booking_url = build_whatsapp_booking_url(
        venue.venue_code,
        wa_token,
        facility.id if facility is not None else None,
        category=category,
    )
    send_whatsapp_booking_cta(
        phone=phone,
        body_text=body_text,
        url=booking_url,
        button_text="Click Here",
        footer_text=footer_text,
    )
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
                ),
                # 5-minute cart holds are not real bookings yet.
                func.upper(Booking.status) != "HOLD",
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


def recent_bookings(db: Session, phone: str, limit: int = _MAX_LIST_ROWS * 2) -> list[Booking]:
    """Up to ten passes, with refund issues and upcoming confirmed passes first."""
    rows = _dedupe_pass_bookings(customer_bookings(db, phone))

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
    """One bubble: the venue-code prompt, optionally with a single Need Help button."""
    if with_help:
        buttons: list[tuple[str, str]] = [("NEED_HELP", "Need Help")]
        _send_interactive_payload(
            build_reply_buttons_payload(phone, NEW_VENUE_PROMPT, buttons)
        )
    else:
        send_whatsapp_text(phone=phone, text=NEW_VENUE_PROMPT)
    return NEW_VENUE_PROMPT


def _send_ticket_cta(db: Session, phone: str, booking: Booking) -> str:
    """Send one reusable, zero-login ENTRY PASS link for a booking or cart group."""
    venue = db.get(Venue, booking.venue_id)
    venue_name = venue.name if venue is not None else "your venue"
    code = (booking.cart_group_code or booking.booking_code).strip().upper()
    body_text = (
        f"Your ENTRY PASS for {venue_name} is ready 🎟️\n"
        "Show it at the gate — no login needed."
    )
    send_whatsapp_ticket_cta(
        phone=phone,
        body_text=body_text,
        url=build_whatsapp_pass_url(code, phone),
        footer_text="Reopen anytime from My Passes & Refunds",
    )
    return body_text


def _dedupe_pass_bookings(bookings: list[Booking]) -> list[Booking]:
    """Group cart bookings so one cart produces one WhatsApp pass row/send."""
    seen: set[str] = set()
    out: list[Booking] = []
    for booking in bookings:
        group_code = (getattr(booking, "cart_group_code", None) or "").strip().upper()
        key = f"GROUP:{group_code}" if group_code else f"BOOKING:{(booking.booking_code or '').strip().upper()}"
        if key in seen:
            continue
        seen.add(key)
        out.append(booking)
    return out


def _pass_row_description(booking: Booking) -> str:
    """One crisp line: status, date and start time for a pass list row."""
    status = "Needs attention" if _booking_needs_attention(booking) else "Entry pass"
    parts = [status]
    if booking.slot_date is not None:
        parts.append(booking.slot_date.strftime("%d %b %Y"))
    if booking.start_time is not None:
        parts.append(booking.start_time.strftime("%H:%M"))
    return " · ".join(parts)

def _send_passes_menu(db: Session, phone: str, page: int = 0) -> str:
    bookings = _dedupe_pass_bookings(recent_bookings(db, phone, limit=100))
    if not bookings:
        text = (
            "You don't have any passes yet. Scan a venue's QR standee or reply with its "
            "Venue Code to book your first slot."
        )
        send_whatsapp_text(phone=phone, text=text)
        return text
    if len(bookings) == 1:
        return _send_ticket_cta(db, phone, bookings[0])
    # One bubble only: up to eight passes plus My Bookings, paginated so Meta's
    # five-per-section / ten-total list caps never drop rows.
    page_bookings = bookings[page * 8 : (page + 1) * 8]
    upcoming_rows: list[tuple[str, str, str]] = []
    earlier_rows: list[tuple[str, str, str]] = []
    for index, booking in enumerate(page_bookings):
        venue = db.get(Venue, booking.venue_id)
        venue_name = venue.name if venue is not None else "Venue"
        pass_code = (getattr(booking, "cart_group_code", None) or booking.booking_code or "").strip().upper()
        row = (
            f"PASS:{pass_code}",
            f"{pass_code} - {venue_name}",
            _pass_row_description(booking),
        )
        if index < 4:
            upcoming_rows.append(row)
        else:
            earlier_rows.append(row)
    more_rows: list[tuple[str, str, str]] = []
    if (page + 1) * 8 < len(bookings):
        more_rows.append(
            (
                f"PASSES_PAGE:{page + 1}",
                f"Older Passes ({len(bookings) - (page + 1) * 8}) →",
                "View earlier bookings & refunds",
            )
        )
    elif page > 0:
        more_rows.append(
            ("PASSES_PAGE:0", "← Latest Passes", "Back to most recent")
        )
    more_rows.append(("MY_BOOKINGS", "My Bookings", "All upcoming & past passes"))
    sections = [
        ("Upcoming & Recent", upcoming_rows),
        ("Earlier Passes", earlier_rows),
        ("More", more_rows),
    ]
    body_text = (
        f"You have {len(bookings)} recent passes. Tap a pass or My Bookings for the full history."
    )
    _send_interactive_payload(
        build_multi_list_payload(
            phone,
            body_text,
            sections,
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


def _send_venue_menu(
    phone: str, venue: Venue, categories: list[str], page: int = 0
) -> str:
    """Send exactly ONE venue menu bubble, never a stacked burst.

    Two categories fit as reply buttons; three or more become one native list.
    More than eight categories paginate into two four-row sections so Meta's
    five-per-section / ten-total list caps never drop rows.
    The raw numbered ``SELECT_CATEGORY`` text is only a fallback for an offline
    dev box or a rejected Cloud API interactive send.
    """
    greeting = f"Welcome to {venue.name}!"
    if not categories:
        return ""
    if _offline_interactive():
        return _send_category_prompt_fallback(
            phone=phone, venue=venue, categories=categories, note=greeting
        )
    if len(categories) <= 2:
        body_text = f"{greeting} Tap a category to book 👇"
        buttons: list[tuple[str, str]] = []
        for category in categories:
            # Prefer plain category name when "Book " prefix would overflow 20 chars.
            full = f"Book {category}"
            title = full if len(full) <= _BUTTON_TITLE_LIMIT else (category if len(category) <= _BUTTON_TITLE_LIMIT else full)
            buttons.append((f"CAT:{venue.id}:{category}", _clip(title, _BUTTON_TITLE_LIMIT)))
        buttons.append(("MENU_PASSES", "My Passes & Refunds"))
        result = _send_interactive_payload(
            build_reply_buttons_payload(
                phone,
                body_text,
                buttons,
                footer=f"Booking at {venue.name}",
            )
        )
    else:
        body_text = f"{greeting} Tap below to choose a category 👇"
        page_items = categories[page * 8 : (page + 1) * 8]

        def _category_row_title(cat: str) -> str:
            full = f"Book {cat}"
            return _clip(
                full if len(full) <= _ROW_TITLE_LIMIT else (cat if len(cat) <= _ROW_TITLE_LIMIT else full),
                _ROW_TITLE_LIMIT,
            )

        category_rows: list[tuple[str, str, str]] = [
            (f"CAT:{venue.id}:{category}", _category_row_title(category), venue.name)
            for category in page_items[:4]
        ]
        more_rows: list[tuple[str, str, str]] = [
            (f"CAT:{venue.id}:{category}", _category_row_title(category), venue.name)
            for category in page_items[4:8]
        ]
        manage_rows: list[tuple[str, str, str]] = []
        if len(categories) > 8:
            if (page + 1) * 8 < len(categories):
                manage_rows.append(
                    (
                        f"CAT_PAGE:{venue.id}:{page + 1}",
                        f"Next Categories ({len(categories) - (page + 1) * 8}) →",
                        "See more categories",
                    )
                )
            elif page > 0:
                manage_rows.append(
                    (
                        f"CAT_PAGE:{venue.id}:0",
                        "← First Categories",
                        "Back to start of list",
                    )
                )
        manage_rows.append(
            ("MENU_PASSES", "My Passes & Refunds", "Your passes & refunds")
        )
        footer = (
            f"Page {page + 1}/{(len(categories) + 7) // 8} · Or type category name"
            if len(categories) > 8
            else f"Only {venue.name} categories are shown"
        )
        result = _send_interactive_payload(
            build_multi_list_payload(
                phone,
                body_text,
                [
                    ("Choose Category", category_rows),
                    ("More Categories", more_rows),
                    ("Manage Bookings", manage_rows),
                ],
                button_title="Choose Category",
                footer=footer,
            )
        )
    if _interactive_failed(result):
        return _send_category_prompt_fallback(phone=phone, venue=venue, categories=categories)
    return body_text


def _send_no_open_slots(phone: str, venue: Venue) -> str:
    """Crisp dead-end reply instead of a booking CTA when nothing is bookable."""
    text = (
        f"No slots are currently open at {venue.name}. "
        "Reply Hi to check other venues."
    )
    send_whatsapp_text(phone=phone, text=text)
    return text


def _handle_venue_scope(
    db: Session, phone: str, venue: Venue, category: str | None = None
) -> str:
    """Scope all follow-up state to one venue and show only that venue's menu."""
    _forget_selection(phone)
    _scope_venue(phone, venue)
    if not availability_service.venue_has_upcoming_slots(db=db, venue_id=venue.id):
        return _send_no_open_slots(phone=phone, venue=venue)
    categories = active_categories(db=db, venue=venue)
    if category and category in categories:
        return _send_booking_link(db=db, phone=phone, venue=venue, category=category)
    if len(categories) >= 2:
        # Keep numbered replies working, but never send a second bubble after the menu.
        _SELECTION_SESSIONS[_selection_key(phone, venue.venue_code)] = _SelectionSession(
            venue_code=venue.venue_code, last_venue_id=venue.id
        )
        return _send_venue_menu(phone, venue, categories)
    # Zero or one category keeps the legacy one-step booking link flow intact.
    return _send_booking_link(db=db, phone=phone, venue=venue)


def _handle_category_selection(
    db: Session, phone: str, venue: Venue, raw_category: str
) -> str:
    """Send exactly one fresh booking CTA for a chosen category.

    This path never re-emits the venue greeting buttons, the View Categories
    list or the numbered SELECT_CATEGORY fallback.
    """
    if not availability_service.venue_has_upcoming_slots(db=db, venue_id=venue.id):
        return _send_no_open_slots(phone=phone, venue=venue)
    categories = active_categories(db=db, venue=venue)
    chosen = _match_category(raw_category, categories)
    if chosen is None:
        text = "Please tap one of the categories shown for this venue."
        send_whatsapp_text(phone=phone, text=text)
        return text
    if not active_facilities_for_category(db=db, venue=venue, category=chosen):
        text = f"No active units are available in {chosen}."
        send_whatsapp_text(phone=phone, text=text)
        return text
    _forget_selection(phone)
    _scope_venue(phone, venue)
    return _send_booking_link(db=db, phone=phone, venue=venue, category=chosen)


def _scoped_category_link(db: Session, phone: str, raw_reply: str) -> str | None:
    """Resolve a category reply against the venue this sender last opened."""
    venue_id = current_venue_id(phone)
    if venue_id is None:
        return None
    venue = _active_venue_by_id(db, venue_id)
    if venue is None:
        return None
    if _match_category(raw_reply, active_categories(db=db, venue=venue)) is None:
        return None
    return _handle_category_selection(db=db, phone=phone, venue=venue, raw_category=raw_reply)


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


def _handle_callback(
    db: Session, phone: str, callback_id: str, interactive_title: str | None = None
) -> str:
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
        code = callback_id.split(":", 1)[1].strip().upper()
        booking = db.execute(
            select(Booking).where(
                or_(
                    func.upper(Booking.booking_code) == code,
                    func.upper(Booking.cart_group_code) == code,
                )
            ).order_by(Booking.created_at.desc())
        ).scalars().first()
        if booking is None or not _owns_booking(db, phone, booking):
            return _send_passes_menu(db, phone)
        return _send_ticket_cta(db, phone, booking)
    if callback_id.startswith("PASSES_PAGE:"):
        try:
            page = int(callback_id.split(":", 1)[1])
        except ValueError:
            page = 0
        return _send_passes_menu(db, phone, page=page)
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
                # Prefer the deterministic category encoded in the button/list id; the
                # visible title may be Meta-truncated (e.g. "Book Wooden Court B...").
                raw_category = parts[2] or interactive_title or ""
                return _handle_category_selection(
                    db=db, phone=phone, venue=venue, raw_category=raw_category
                )
    if callback_id.startswith("CAT_PAGE:"):
        parts = callback_id.split(":", 2)
        if len(parts) == 3:
            try:
                venue_id = int(parts[1])
                page = int(parts[2])
            except ValueError:
                return _send_returning_menu(phone)
            venue = _active_venue_by_id(db, venue_id)
            if venue is not None:
                categories = active_categories(db=db, venue=venue)
                return _send_venue_menu(phone, venue, categories, page=page)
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
        chosen = _match_category(message_text, categories)
        if chosen is None:
            return None
        facilities = active_facilities_for_category(db=db, venue=venue, category=chosen)
        if not facilities:
            text = f"No active units are available in {chosen}."
            send_whatsapp_text(phone=phone, text=text)
            return text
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
    interactive_title: str | None = None,
) -> str:
    """Route one inbound WhatsApp message with strict venue-code isolation."""
    sender_phone = normalize_phone(sender_phone)
    text = (message_text or "").strip()
    category_reply = interactive_title or text

    if button_id and button_id.startswith("CAT:"):
        return _handle_callback(db, sender_phone, button_id, interactive_title)

    # A button/list reply may arrive with a readable title but no CAT id. Resolve
    # it against the active venue menu and send a single CTA, never three bubbles.
    selection_reply = _handle_selection_reply(db, sender_phone, category_reply)
    if selection_reply is not None:
        return selection_reply
    scoped_link = _scoped_category_link(db, sender_phone, category_reply)
    if scoped_link is not None:
        return scoped_link

    if button_id:
        return _handle_callback(db, sender_phone, button_id, interactive_title)

    for token in _candidate_venue_codes(_first_line(text) or text):
        venue = _active_venue_by_code(db, token)
        if venue is not None:
            return _handle_venue_scope(db, sender_phone, venue)

    if _candidate_venue_codes(_first_line(text) or text):
        # Invalid code: one bubble carrying the exact error plus history shortcuts.
        if _has_history(db, sender_phone):
            _send_interactive_payload(
                build_reply_buttons_payload(
                    sender_phone,
                    INVALID_VENUE_REPLY,
                    [
                        ("MENU_PASSES", "My Passes & Refunds"),
                        ("BOOK_PAST_VENUES", "Book Past Venue"),
                    ],
                )
            )
            return INVALID_VENUE_REPLY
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
