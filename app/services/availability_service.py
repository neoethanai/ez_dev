"""Public availability helpers shared by web and WhatsApp booking flows.

A unit or category is only exposed to customers while it still has at least one
future, unbooked, non-blocked slot. This module keeps that rule in one place so
the storefront, booking page and WhatsApp menus never disagree.
"""

from datetime import date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from app.models.slot import Slot
from app.models.user import utc_now
from app.models.venue import Facility

IST_TIMEZONE = ZoneInfo("Asia/Kolkata")
AVAILABLE_STATUS = "available"
BOOKED_STATUS = "booked"


def _upcoming_slot_clause(now: datetime) -> ColumnElement[bool]:
    """Slots that start after the current IST instant (today's passed slots excluded)."""
    current_date = now.date()
    current_time = now.time().replace(tzinfo=None)
    return or_(
        Slot.slot_date > current_date,
        and_(Slot.slot_date == current_date, Slot.start_time > current_time),
    )


def _open_slot_clause() -> ColumnElement[bool]:
    """Unbooked, non-blocked slots; an expired payment hold counts as open."""
    now_utc = utc_now()
    return or_(
        Slot.status == AVAILABLE_STATUS,
        and_(
            Slot.status == BOOKED_STATUS,
            Slot.reserved_until.is_not(None),
            Slot.reserved_until < now_utc,
        ),
    )


def facility_ids_with_upcoming_slots(
    db: Session,
    venue_ids: list[int],
    now: datetime | None = None,
) -> set[int]:
    """Return active facility ids holding at least one upcoming open slot."""
    if not venue_ids:
        return set()
    current = now or datetime.now(IST_TIMEZONE)
    rows = db.execute(
        select(Slot.facility_id)
        .join(Facility, Slot.facility_id == Facility.id)
        .where(
            Facility.venue_id.in_(venue_ids),
            Facility.is_active.is_(True),
            _upcoming_slot_clause(current),
            _open_slot_clause(),
        )
        .distinct()
    ).scalars().all()
    return {int(facility_id) for facility_id in rows}


def venue_has_upcoming_slots(
    db: Session, venue_id: int, now: datetime | None = None
) -> bool:
    """True when any active unit of the venue still has an open upcoming slot."""
    return bool(facility_ids_with_upcoming_slots(db=db, venue_ids=[venue_id], now=now))


def earliest_available_date(
    db: Session,
    venue_id: int,
    category: str | None = None,
    facility_id: int | None = None,
    now: datetime | None = None,
) -> date | None:
    """Earliest IST date with an upcoming open slot, optionally scoped."""
    current = now or datetime.now(IST_TIMEZONE)
    query = (
        select(func.min(Slot.slot_date))
        .join(Facility, Slot.facility_id == Facility.id)
        .where(
            Facility.venue_id == venue_id,
            Facility.is_active.is_(True),
            _upcoming_slot_clause(current),
            _open_slot_clause(),
        )
    )
    if category and category.strip():
        query = query.where(
            func.lower(func.trim(Facility.category)) == category.strip().lower()
        )
    if facility_id is not None:
        query = query.where(Facility.id == facility_id)
    return db.scalar(query)
