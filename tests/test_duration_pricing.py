from datetime import date, time
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.slot import Slot
from app.models.venue import Facility
from app.services import booking_pricing_service

WEEKDAY = date(2026, 12, 16)  # Wednesday
SATURDAY = date(2026, 12, 19)  # Weekend, to exercise weekend pricing.


def _facility(**overrides: Any) -> Facility:
    values: dict[str, Any] = {
        "venue_id": 1,
        "name": "Court 1",
        "sport_or_category": "Badminton",
        "category": "Badminton",
        "is_paid_booking": True,
        "price_per_slot_paise": 20000,
        "slot_duration_minutes": 60,
    }
    values.update(overrides)
    return Facility(**values)


def _slot(start: str, end: str, **overrides: Any) -> Slot:
    values: dict[str, Any] = {
        "facility_id": 1,
        "slot_date": WEEKDAY,
        "start_time": time.fromisoformat(start),
        "end_time": time.fromisoformat(end),
        "status": "available",
    }
    values.update(overrides)
    return Slot(**values)


def _slot_session(*slots: Slot) -> Session:
    """Isolated SQLite session holding only slot rows for interval queries."""
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Slot.__table__.create(bind=engine)
    session = sessionmaker(bind=engine)()
    session.add_all(slots)
    session.commit()
    return session


def test_durations_scale_from_the_slot_price_instead_of_charging_the_full_slot() -> None:
    """30m inside one ₹200 60m slot must cost ₹100, not the full ₹200."""
    facility = _facility()
    slot = _slot("15:30", "16:30")

    half_hour = booking_pricing_service.resolve_interval_price(
        facility, WEEKDAY, time(15, 30), 30, (slot,)
    )
    one_hour = booking_pricing_service.resolve_interval_price(
        facility, WEEKDAY, time(15, 30), 60, (slot,)
    )

    assert half_hour.amount_paise == 10000
    assert one_hour.amount_paise == 20000


def test_contiguous_durations_sum_each_covered_slot() -> None:
    facility = _facility()
    first = _slot("15:30", "16:30")
    second = _slot("16:30", "17:30")

    ninety = booking_pricing_service.resolve_interval_price(
        facility, WEEKDAY, time(15, 30), 90, (first, second)
    )
    two_hours = booking_pricing_service.resolve_interval_price(
        facility, WEEKDAY, time(15, 30), 120, (first, second)
    )

    assert ninety.amount_paise == 30000
    assert two_hours.amount_paise == 40000


def test_explicit_duration_tier_wins_over_proration() -> None:
    facility = _facility(duration_prices_json='{"90": 45000}')
    first = _slot("15:30", "16:30")
    second = _slot("16:30", "17:30")

    tiered = booking_pricing_service.resolve_interval_price(
        facility, WEEKDAY, time(15, 30), 90, (first, second)
    )
    untiered = booking_pricing_service.resolve_interval_price(
        facility, WEEKDAY, time(15, 30), 30, (first,)
    )

    assert tiered.amount_paise == 45000
    assert tiered.tier_applied is True
    # A 90-minute tier must not leak into a 30-minute request.
    assert untiered.amount_paise == 10000
    assert untiered.tier_applied is False


def test_weekend_and_custom_prices_are_prorated_consistently() -> None:
    weekend_facility = _facility(weekend_price=30000)
    weekend_slot = _slot("09:00", "10:00", slot_date=SATURDAY)

    weekend_half = booking_pricing_service.resolve_interval_price(
        weekend_facility, SATURDAY, time(9, 0), 30, (weekend_slot,)
    )
    assert weekend_half.amount_paise == 15000

    custom_facility = _facility()
    custom_slot = _slot("09:00", "10:00", custom_price_paise=25000)
    custom_half = booking_pricing_service.resolve_interval_price(
        custom_facility, WEEKDAY, time(9, 0), 30, (custom_slot,)
    )
    assert custom_half.amount_paise == 12500


def test_select_covered_slots_uses_overlap_in_deterministic_order() -> None:
    """A half-hour start must select the hour row it falls inside, ordered by time/id."""
    db = _slot_session(
        _slot("18:00", "19:00"),
        _slot("16:00", "17:00"),
        _slot("17:00", "18:00"),
    )

    half_hour = booking_pricing_service.select_covered_slots(
        db, 1, WEEKDAY, time(17, 30), 30
    )
    one_hour = booking_pricing_service.select_covered_slots(
        db, 1, WEEKDAY, time(17, 30), 60
    )

    assert [row.start_time for row in half_hour] == [time(17, 0)]
    assert [row.start_time for row in one_hour] == [time(17, 0), time(18, 0)]


def test_half_hour_start_can_be_covered_by_the_first_slot() -> None:
    first = _slot("17:00", "18:00")
    second = _slot("18:00", "19:00")

    assert booking_pricing_service.has_contiguous_coverage(time(17, 30), 30, (first,))
    assert booking_pricing_service.has_contiguous_coverage(
        time(17, 30), 60, (first, second)
    )
    assert not booking_pricing_service.has_contiguous_coverage(
        time(17, 30), 120, (first, second)
    )


def test_gap_inside_interval_is_not_contiguous() -> None:
    first = _slot("17:00", "18:00")
    later = _slot("18:15", "19:15")

    assert not booking_pricing_service.has_contiguous_coverage(
        time(17, 30), 60, (first, later)
    )


def test_half_hour_start_prices_only_the_overlapping_share() -> None:
    facility = _facility()
    slot = _slot("17:00", "18:00")

    resolved = booking_pricing_service.resolve_interval_price(
        facility, WEEKDAY, time(17, 30), 30, (slot,)
    )

    assert resolved.amount_paise == 10000
    assert resolved.end_time == time(18, 0)
    assert resolved.slot_amounts == (10000,)


def test_half_hour_start_uses_tier_price_when_configured() -> None:
    facility = _facility(duration_prices_json='{"30": 7500}')
    slot = _slot("17:00", "18:00")

    resolved = booking_pricing_service.resolve_interval_price(
        facility, WEEKDAY, time(17, 30), 30, (slot,)
    )

    assert resolved.amount_paise == 7500
    assert resolved.tier_applied is True


def test_booked_or_held_overlapping_slot_blocks_the_interval() -> None:
    for blocked_status in ("booked", "hold"):
        db = _slot_session(_slot("17:00", "18:00", status=blocked_status))
        rows = booking_pricing_service.select_covered_slots(
            db, 1, WEEKDAY, time(17, 30), 30
        )

        assert booking_pricing_service.has_contiguous_coverage(time(17, 30), 30, rows)
        assert not all(booking_pricing_service.slot_is_open(row) for row in rows)
