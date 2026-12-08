"""Background worker that sends one WhatsApp reminder per upcoming booking."""

import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.booking import Booking
from app.models.platform_setting import PlatformSetting
from app.models.slot import Slot
from app.models.user import utc_now
from app.models.venue import Facility, Venue
from app.services import whatsapp_service

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
DEFAULT_LEAD_MINUTES = 180
DEFAULT_TEMPLATE_NAME = "booking_reminder_3h"


def _setting(db: Session, key: str, default: str) -> str:
    row = db.execute(
        select(PlatformSetting).where(PlatformSetting.key == key)
    ).scalars().first()
    return row.value if row is not None else default


def _format_time(value) -> str:
    return value.strftime("%H:%M") if value is not None else ""


def process_upcoming_reminders(db: Session) -> int:
    """Send one automated reminder to every confirmed booking about to start.

    Reads ``reminder_lead_minutes`` (default 180) and ``reminder_template_name``
    (default ``booking_reminder_3h``) from ``platform_settings``. Returns the
    number of reminders marked as sent. ``reminder_sent_at`` guarantees each
    booking is reminded at most once.
    """
    lead_raw = _setting(db, "reminder_lead_minutes", str(DEFAULT_LEAD_MINUTES))
    try:
        lead_minutes = int(lead_raw or DEFAULT_LEAD_MINUTES)
    except (TypeError, ValueError):
        lead_minutes = DEFAULT_LEAD_MINUTES
    if lead_minutes <= 0:
        return 0

    template_name = (
        _setting(db, "reminder_template_name", DEFAULT_TEMPLATE_NAME)
        or DEFAULT_TEMPLATE_NAME
    )

    now_ist = datetime.now(IST)
    window_end = now_ist + timedelta(minutes=lead_minutes)

    rows = db.execute(
        select(Booking)
        .where(
            Booking.status == "confirmed",
            Booking.reminder_sent_at.is_(None),
            Booking.customer_phone.is_not(None),
            func.trim(Booking.customer_phone) != "",
            Booking.slot_date.is_not(None),
            Booking.start_time.is_not(None),
            Booking.slot_date >= now_ist.date(),
            Booking.slot_date <= window_end.date(),
        )
    ).scalars().all()

    sent = 0
    for booking in rows:
        slot_at = datetime.combine(booking.slot_date, booking.start_time, tzinfo=IST)
        if slot_at < now_ist or slot_at > window_end:
            continue

        venue = db.get(Venue, booking.venue_id)
        facility = db.get(Facility, booking.facility_id)
        slot = db.get(Slot, booking.slot_id)

        parameters = [
            (booking.customer_name or "").strip() or "Guest",
            venue.name if venue is not None else "your venue",
            facility.name if facility is not None else "your unit",
            _format_time(booking.start_time),
            _format_time(slot.end_time) if slot is not None else _format_time(booking.start_time),
            booking.booking_code,
        ]

        try:
            result = whatsapp_service.send_whatsapp_utility_template(
                phone=booking.customer_phone,
                template_name=template_name,
                parameters=parameters,
            )
        except Exception:
            logger.exception("Reminder send failed for booking %s", booking.booking_code)
            continue

        status = str(result.get("status", "")).lower() if isinstance(result, dict) else ""
        if status == "error":
            logger.warning(
                "Reminder for booking %s rejected (%s)",
                booking.booking_code,
                result.get("error"),
            )
            continue
        # "offline" (dev/test dry-run) and successful live sends both count.
        booking.reminder_sent_at = utc_now()
        db.add(booking)
        sent += 1

    db.commit()
    return sent
