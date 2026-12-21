from datetime import date, datetime, time, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from tests.conftest import TestingSessionLocal
from app.models.booking import Booking
from app.models.slot import Slot
from app.models.venue import Venue

START_DATE = date(2026, 12, 14)  # Monday
END_DATE = date(2026, 12, 14)


def _register(client: TestClient, phone: str, role: str) -> str:
    request = client.post("/auth/otp/request", json={"phone": phone, "role": role})
    assert request.status_code == 200, request.text
    verify = client.post(
        "/auth/otp/verify",
        json={"phone": phone, "code": request.json()["otp"]},
    )
    assert verify.status_code == 200, verify.text
    return str(verify.json()["access_token"])


def _paid_venue(client: TestClient, token: str) -> int:
    headers = {"Authorization": f"Bearer {token}"}
    venue = client.post(
        "/venues",
        json={
            "name": "Dental Care Studio",
            "address": "1 Clinic Road",
            "city": "Pune",
            "contact_phone": "+919999990001",
        },
        headers=headers,
    )
    assert venue.status_code == 201, venue.text
    venue_id = int(venue.json()["id"])
    payment = client.post(f"/venues/{venue_id}/pay-registration", headers=headers)
    assert payment.status_code == 201, payment.text
    confirm = client.post(f"/payments/mock-confirm/{payment.json()['gateway_order_id']}")
    assert confirm.status_code == 200, confirm.text
    return venue_id


def _facility(
    client: TestClient,
    token: str,
    venue_id: int,
    name: str,
    duration_minutes: int,
) -> int:
    response = client.post(
        f"/venues/{venue_id}/facilities",
        json={
            "name": name,
            "sport_or_category": "Dental Care",
            "category": "Dental Care",
            "is_paid_booking": True,
            "price_per_slot_paise": 30000,
            "slot_duration_minutes": duration_minutes,
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 201, response.text
    return int(response.json()["id"])


def test_generate_slots_for_all_category_units_is_idempotent(client: TestClient) -> None:
    """All <Category> generation must succeed across units with different durations."""
    owner_token = _register(client, "+919999990001", "owner")
    headers = {"Authorization": f"Bearer {owner_token}"}
    venue_id = _paid_venue(client, owner_token)
    short_unit = _facility(client, owner_token, venue_id, "Dental Chair 1", 15)
    long_unit = _facility(client, owner_token, venue_id, "Dental Chair 2", 60)

    payload = {
        "start_date": START_DATE.isoformat(),
        "end_date": END_DATE.isoformat(),
        "open_time": "09:00",
        "close_time": "19:00",
        "break_start": "14:00",
        "break_end": "18:00",
        "apply_to_category": True,
    }
    response = client.post(
        f"/facilities/{short_unit}/slots/generate",
        json=payload,
        headers=headers,
    )
    assert response.status_code in (200, 201), response.text
    body = response.json()
    # 15m unit: 20 slots before break + 4 after; 60m unit: 5 + 1.
    assert body["created_count"] == 30, body
    assert body["created"] == 30, body
    assert body["skipped"] >= 0, body
    assert len(body["slots"]) == 30, body

    # Repeat generation is a no-op: booked/existing slots are skipped, never a 500.
    with TestingSessionLocal() as db:
        slot = db.query(Slot).filter(Slot.facility_id == long_unit).first()
        assert slot is not None
        slot_id = int(slot.id)
    repeat = client.post(
        f"/facilities/{short_unit}/slots/generate",
        json=payload,
        headers=headers,
    )
    assert repeat.status_code in (200, 201), repeat.text
    repeat_body = repeat.json()
    assert repeat_body["created_count"] == 0, repeat_body
    assert repeat_body["created"] == 0, repeat_body
    assert repeat_body["skipped"] == 30, repeat_body
    assert repeat_body["slots"] == [], repeat_body

    # Generating from the other unit in the same category produces the same summary.
    other = client.post(
        f"/facilities/{long_unit}/slots/generate",
        json=payload,
        headers=headers,
    )
    assert other.status_code in (200, 201), other.text
    assert other.json()["created_count"] == 0, other.text

    # A booked slot is preserved and counted as skipped rather than duplicated.
    with TestingSessionLocal() as db:
        booked = db.get(Slot, slot_id)
        assert booked is not None
        booked.status = "booked"
        db.commit()
    after_booking = client.post(
        f"/facilities/{short_unit}/slots/generate",
        json=payload,
        headers=headers,
    )
    assert after_booking.status_code in (200, 201), after_booking.text
    assert after_booking.json()["created_count"] == 0, after_booking.text
    with TestingSessionLocal() as db:
        still_booked = db.get(Slot, slot_id)
        assert still_booked is not None
        assert still_booked.status == "booked"


def test_regenerate_after_duration_change_skips_overlaps_with_booked_slot(client: TestClient) -> None:
    owner_token = _register(client, "+919999990011", "owner")
    headers = {"Authorization": f"Bearer {owner_token}"}
    venue_id = _paid_venue(client, owner_token)
    facility_id = _facility(client, owner_token, venue_id, "Dental Chair 1", 60)

    gen_60 = client.post(
        f"/facilities/{facility_id}/slots/generate",
        json={
            "start_date": START_DATE.isoformat(),
            "end_date": END_DATE.isoformat(),
            "open_time": "06:00",
            "close_time": "07:00",
        },
        headers=headers,
    )
    assert gen_60.status_code in (200, 201), gen_60.text
    slots_60 = gen_60.json()["slots"]
    assert [(s["start_time"][:5], s["end_time"][:5]) for s in slots_60] == [("06:00", "07:00")]

    # Simulate an existing booking on 06:00-07:00 (booked slots must be preserved).
    with TestingSessionLocal() as db:
        booked = db.query(Slot).filter(Slot.facility_id == facility_id, Slot.start_time == __import__("datetime").time(6, 0)).one()
        booked_id = int(booked.id)
        booked.status = "booked"
        db.add(booked)
        db.commit()

    # Owner changes duration to 30m and regenerates over a wider window.
    upd = client.patch(
        f"/venues/{venue_id}/facilities/{facility_id}",
        json={"slot_duration_minutes": 30},
        headers=headers,
    )
    assert upd.status_code == 200, upd.text
    assert upd.json()["slot_duration_minutes"] == 30

    gen_30 = client.post(
        f"/facilities/{facility_id}/slots/generate",
        json={
            "start_date": START_DATE.isoformat(),
            "end_date": END_DATE.isoformat(),
            "open_time": "06:00",
            "close_time": "08:00",
        },
        headers=headers,
    )
    assert gen_30.status_code in (200, 201), gen_30.text
    body = gen_30.json()
    # 06:00-06:30 and 06:30-07:00 overlap the booked 06:00-07:00 and must NOT be created.
    assert body["created_count"] == 2, body
    created = [(s["start_time"][:5], s["end_time"][:5]) for s in body["slots"]]
    assert created == [("07:00", "07:30"), ("07:30", "08:00")], body

    with TestingSessionLocal() as db:
        rows = (
            db.query(Slot)
            .filter(Slot.facility_id == facility_id, Slot.slot_date == START_DATE)
            .order_by(Slot.start_time, Slot.end_time)
            .all()
        )
        got = [(r.start_time.strftime("%H:%M"), r.end_time.strftime("%H:%M"), r.status) for r in rows]
    assert got == [
        ("06:00", "07:00", "booked"),
        ("07:00", "07:30", "available"),
        ("07:30", "08:00", "available"),
    ], got
    with TestingSessionLocal() as db:
        booked_after = db.get(Slot, booked_id)
        assert booked_after is not None
        assert booked_after.status == "booked"
        assert booked_after.start_time.strftime("%H:%M") == "06:00"
        assert booked_after.end_time.strftime("%H:%M") == "07:00"


FUTURE_DATE = date(2027, 1, 6)  # Wednesday, safely after IST "today" in tests.


def _slot_rows(client: TestClient, facility_id: int, day: date) -> dict[str, dict]:
    response = client.get(
        f"/facilities/{facility_id}/slots",
        params={"slot_date": day.isoformat()},
    )
    assert response.status_code == 200, response.text
    return {slot["start_time"][:5]: slot for slot in response.json()}


def _venue_code(venue_id: int) -> str:
    with TestingSessionLocal() as db:
        venue = db.query(Venue).filter(Venue.id == venue_id).one()
        return str(venue.venue_code)


def _booking_rows(group_code: str) -> list[dict]:
    with TestingSessionLocal() as db:
        rows = (
            db.query(Booking)
            .filter(Booking.cart_group_code == group_code)
            .order_by(Booking.start_time)
            .all()
        )
        return [
            {
                "code": str(row.booking_code),
                "slot_id": int(row.slot_id),
                "duration": int(row.duration_minutes or 0),
                "status": row.status,
            }
            for row in rows
        ]


def test_interleaved_slot_and_booking_lifecycle(client: TestClient) -> None:
    """Generate -> 90m multi-court booking -> walk-in/block -> duration switches -> regen."""
    owner_token = _register(client, "+919999990021", "owner")
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    venue_id = _paid_venue(client, owner_token)
    court_one = _facility(client, owner_token, venue_id, "Interleave Court 1", 60)
    court_two = _facility(client, owner_token, venue_id, "Interleave Court 2", 60)
    customer_token = _register(client, "+919999990022", "user")
    customer_headers = {"Authorization": f"Bearer {customer_token}"}

    generation = {
        "start_date": FUTURE_DATE.isoformat(),
        "end_date": FUTURE_DATE.isoformat(),
        "open_time": "06:00",
        "close_time": "12:00",
    }
    for facility_id in (court_one, court_two):
        response = client.post(
            f"/facilities/{facility_id}/slots/generate",
            json=generation,
            headers=owner_headers,
        )
        assert response.status_code in (200, 201), response.text
        assert response.json()["created_count"] == 6, response.text

    first_court = _slot_rows(client, court_one, FUTURE_DATE)
    second_court = _slot_rows(client, court_two, FUTURE_DATE)
    assert set(first_court) == {"06:00", "07:00", "08:00", "09:00", "10:00", "11:00"}

    booked = client.post(
        "/bookings",
        json={
            "slot_id": first_court["06:00"]["id"],
            "duration_minutes": 90,
            "payment_method": "PAY_AT_VENUE",
        },
        headers=customer_headers,
    )
    assert booked.status_code == 201, booked.text
    group_code = booked.json()["cart_group_code"]
    assert group_code
    interval_rows = _booking_rows(group_code)
    assert len(interval_rows) == 2, interval_rows
    assert all(
        row["duration"] == 90 and row["status"] == "confirmed"
        for row in interval_rows
    ), interval_rows
    booked_court = _slot_rows(client, court_one, FUTURE_DATE)
    assert [booked_court[slot]["status"] for slot in ("06:00", "07:00")] == [
        "booked",
        "booked",
    ]

    overlap = client.post(
        "/bookings",
        json={
            "slot_id": first_court["07:00"]["id"],
            "duration_minutes": 90,
            "payment_method": "PAY_AT_VENUE",
        },
        headers=customer_headers,
    )
    assert overlap.status_code == 409, overlap.text

    other_court = client.post(
        "/bookings",
        json={
            "slot_id": second_court["06:00"]["id"],
            "duration_minutes": 90,
            "payment_method": "PAY_AT_VENUE",
        },
        headers=customer_headers,
    )
    assert other_court.status_code == 201, other_court.text
    assert len(_booking_rows(other_court.json()["cart_group_code"])) == 2

    walk_in = client.post(
        f"/api/v1/owner/facilities/{court_one}/slots/{first_court['08:00']['id']}/walk-in",
        json={"customer_name": "Walk In Guest", "paid_at_venue": True},
        headers=owner_headers,
    )
    assert walk_in.status_code == 201, walk_in.text
    manual_block = client.patch(
        f"/slots/{first_court['11:00']['id']}/status",
        json={"status": "blocked", "block_reason": "Maintenance"},
        headers=owner_headers,
    )
    assert manual_block.status_code == 200, manual_block.text

    switched = client.patch(
        f"/venues/{venue_id}/facilities/{court_one}",
        json={"slot_duration_minutes": 30},
        headers=owner_headers,
    )
    assert switched.status_code == 200, switched.text
    regen_30 = client.post(
        f"/facilities/{court_one}/slots/generate",
        json={**generation, "close_time": "13:00"},
        headers=owner_headers,
    )
    assert regen_30.status_code in (200, 201), regen_30.text
    after_30 = _slot_rows(client, court_one, FUTURE_DATE)
    assert after_30["06:00"]["status"] == "booked"
    assert after_30["08:00"]["status"] == "booked"
    assert after_30["11:00"]["status"] == "blocked"
    assert after_30["12:00"]["end_time"][:5] == "12:30"
    assert after_30["12:30"]["end_time"][:5] == "13:00"

    hold = client.post(
        "/api/v1/public/bookings/hold",
        json={
            "venue_slug": _venue_code(venue_id),
            "customer_phone": "+919999990022",
            "items": [
                {
                    "facility_id": court_one,
                    "booking_date": FUTURE_DATE.isoformat(),
                    "start_time": "12:00",
                    "duration_minutes": 30,
                }
            ],
        },
        headers=customer_headers,
    )
    assert hold.status_code in (200, 201), hold.text
    holds = hold.json()["holds"]
    assert holds and holds[0]["slot_ids"], hold.text
    held_slot_ids = set(holds[0]["slot_ids"])
    assert _slot_rows(client, court_one, FUTURE_DATE)["12:00"]["status"] == "hold"

    switched_back = client.patch(
        f"/venues/{venue_id}/facilities/{court_one}",
        json={"slot_duration_minutes": 60},
        headers=owner_headers,
    )
    assert switched_back.status_code == 200, switched_back.text
    regen_60 = client.post(
        f"/facilities/{court_one}/slots/generate",
        json={**generation, "close_time": "13:00"},
        headers=owner_headers,
    )
    assert regen_60.status_code in (200, 201), regen_60.text
    after_60 = _slot_rows(client, court_one, FUTURE_DATE)
    assert after_60["06:00"]["status"] == "booked"
    assert after_60["11:00"]["status"] == "blocked"
    assert after_60["12:00"]["status"] == "hold"
    assert after_60["12:00"]["id"] in held_slot_ids

    other_customer_token = _register(client, "+919999990023", "user")
    other_headers = {"Authorization": f"Bearer {other_customer_token}"}
    stale_overlap = client.post(
        "/bookings",
        json={
            "slot_id": after_60["12:00"]["id"],
            "duration_minutes": 60,
            "payment_method": "PAY_AT_VENUE",
        },
        headers=other_headers,
    )
    assert stale_overlap.status_code == 409, stale_overlap.text

    with TestingSessionLocal() as db:
        past = datetime.now(timezone.utc) - timedelta(minutes=1)
        expired_bookings = (
            db.query(Booking)
            .filter(Booking.status == "HOLD", Booking.slot_id.in_(held_slot_ids))
            .all()
        )
        assert expired_bookings
        for row in expired_bookings:
            row.reserved_until = past
            db.add(row)
        for slot in db.query(Slot).filter(Slot.id.in_(held_slot_ids)).all():
            slot.reserved_until = past
            db.add(slot)
        db.commit()
    active = client.get(
        "/api/v1/public/bookings/active-holds",
        params={"venue_slug": _venue_code(venue_id)},
        headers=customer_headers,
    )
    assert active.status_code == 200, active.text
    assert active.json()["holds"] == [], active.text
    assert _slot_rows(client, court_one, FUTURE_DATE)["12:00"]["status"] == "available"

    for row in interval_rows:
        cancelled = client.post(
            f"/bookings/{row['code']}/cancel",
            json={"reason": "Interleave test cancel"},
            headers=customer_headers,
        )
        assert cancelled.status_code == 200, cancelled.text
    released = _slot_rows(client, court_one, FUTURE_DATE)
    assert released["06:00"]["status"] == "available"
    assert released["07:00"]["status"] == "available"
    assert released["08:00"]["status"] == "booked"


def test_availability_grid_agrees_with_interval_booking_and_conflicts(
    client: TestClient,
) -> None:
    owner_token = _register(client, "+919999990031", "owner")
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    venue_id = _paid_venue(client, owner_token)
    facility_id = _facility(client, owner_token, venue_id, "Grid Court", 60)
    customer_token = _register(client, "+919999990032", "user")
    customer_headers = {"Authorization": f"Bearer {customer_token}"}
    venue_code = _venue_code(venue_id)

    generated = client.post(
        f"/facilities/{facility_id}/slots/generate",
        json={
            "start_date": FUTURE_DATE.isoformat(),
            "end_date": FUTURE_DATE.isoformat(),
            "open_time": "06:00",
            "close_time": "12:00",
        },
        headers=owner_headers,
    )
    assert generated.status_code in (200, 201), generated.text

    grid = client.get(
        f"/api/v1/public/venues/{venue_code}/availability-grid",
        params={"date": FUTURE_DATE.isoformat()},
    )
    assert grid.status_code == 200, grid.text
    facility = next(
        unit
        for category in grid.json()["categories"]
        for unit in category["facilities"]
        if unit["id"] == facility_id
    )
    grid_six = next(
        slot for slot in facility["slots"] if slot["start_time"].startswith("06:00")
    )
    assert grid_six["price_paise"] == 30000

    booked = client.post(
        "/bookings",
        json={
            "slot_id": grid_six["slot_id"],
            "duration_minutes": 90,
            "payment_method": "PAY_AT_VENUE",
        },
        headers=customer_headers,
    )
    assert booked.status_code == 201, booked.text
    assert booked.json()["amount_paise"] == grid_six["price_paise"]

    back_to_back = client.post(
        "/bookings",
        json={
            "slot_id": _slot_rows(client, facility_id, FUTURE_DATE)["07:00"]["id"],
            "duration_minutes": 90,
            "payment_method": "PAY_AT_VENUE",
        },
        headers=customer_headers,
    )
    assert back_to_back.status_code == 409, back_to_back.text

    independent = client.post(
        "/bookings",
        json={
            "slot_id": _slot_rows(client, facility_id, FUTURE_DATE)["09:00"]["id"],
            "duration_minutes": 90,
            "payment_method": "PAY_AT_VENUE",
        },
        headers=customer_headers,
    )
    assert independent.status_code == 201, independent.text

    refreshed = client.get(
        f"/api/v1/public/venues/{venue_code}/availability-grid",
        params={"date": FUTURE_DATE.isoformat()},
    )
    assert refreshed.status_code == 200, refreshed.text
    unit = next(
        row
        for category in refreshed.json()["categories"]
        for row in category["facilities"]
        if row["id"] == facility_id
    )
    states = {slot["start_time"][:5]: slot["available"] for slot in unit["slots"]}
    assert states["06:00"] is False
    assert states["07:00"] is False
    assert states["09:00"] is False
    assert states["10:00"] is False
    assert states["08:00"] is True
    assert states["11:00"] is True


DURATION_TRANSITIONS = [(60, 30), (30, 60), (30, 15), (15, 30), (60, 45), (45, 90), (90, 60)]


def _minutes(value: time) -> int:
    return int(value.hour) * 60 + int(value.minute)


def _facility_slot_rows(facility_id: int, day: date) -> list[Slot]:
    with TestingSessionLocal() as db:
        return (
            db.query(Slot)
            .filter(Slot.facility_id == facility_id, Slot.slot_date == day)
            .order_by(Slot.start_time, Slot.id)
            .all()
        )


def _overlaps(start_a: time, end_a: time, start_b: time, end_b: time) -> bool:
    return start_a < end_b and start_b < end_a


def _assert_duration_grid(
    facility_id: int,
    day: date,
    *,
    duration: int,
    grid_origin: time,
    preserved: dict[int, tuple[str, str, str]],
) -> None:
    rows = _facility_slot_rows(facility_id, day)
    starts = [row.start_time for row in rows]
    assert len(starts) == len(set(starts))
    preserved_intervals = [
        (time.fromisoformat(expected[0]), time.fromisoformat(expected[1]))
        for expected in preserved.values()
    ]
    for row in rows:
        if row.id in preserved:
            assert (
                row.start_time.strftime("%H:%M"),
                row.end_time.strftime("%H:%M"),
                row.status,
            ) == preserved[row.id]
            continue
        assert row.status == "available", row
        assert _minutes(row.end_time) - _minutes(row.start_time) == duration, row
        assert (_minutes(row.start_time) - _minutes(grid_origin)) % duration == 0, row
        for booked_start, booked_end in preserved_intervals:
            assert not _overlaps(row.start_time, row.end_time, booked_start, booked_end), row


@pytest.mark.parametrize(("old_duration", "new_duration"), DURATION_TRANSITIONS)
def test_duration_switch_preserves_active_intervals(
    client: TestClient, old_duration: int, new_duration: int
) -> None:
    """Any old->new duration switch keeps booked/held/blocked rows and regrids the rest."""
    owner_phone = f"+9199{old_duration:04d}{new_duration:04d}"
    customer_phone = f"+9188{old_duration:04d}{new_duration:04d}"
    owner_token = _register(client, owner_phone, "owner")
    headers = {"Authorization": f"Bearer {owner_token}"}
    venue_id = _paid_venue(client, owner_token)
    facility_id = _facility(
        client, owner_token, venue_id, f"Switch Court {old_duration}-{new_duration}", old_duration
    )
    customer_token = _register(client, customer_phone, "user")
    customer_headers = {"Authorization": f"Bearer {customer_token}"}
    generation = {
        "start_date": FUTURE_DATE.isoformat(),
        "end_date": FUTURE_DATE.isoformat(),
        "open_time": "06:00",
        "close_time": "12:00",
    }

    generated = client.post(
        f"/facilities/{facility_id}/slots/generate", json=generation, headers=headers
    )
    assert generated.status_code in (200, 201), generated.text
    rows = _slot_rows(client, facility_id, FUTURE_DATE)
    assert len(rows) == 360 // old_duration, rows

    booked = client.post(
        "/bookings",
        json={
            "slot_id": rows["06:00"]["id"],
            "duration_minutes": old_duration * 2,
            "payment_method": "PAY_AT_VENUE",
        },
        headers=customer_headers,
    )
    assert booked.status_code == 201, booked.text
    booked_ids = {row["slot_id"] for row in _booking_rows(booked.json()["cart_group_code"])}
    assert len(booked_ids) == 2

    hold = client.post(
        "/api/v1/public/bookings/hold",
        json={
            "venue_slug": _venue_code(venue_id),
            "customer_phone": customer_phone,
            "items": [
                {
                    "facility_id": facility_id,
                    "booking_date": FUTURE_DATE.isoformat(),
                    "start_time": "09:00",
                    "duration_minutes": old_duration,
                }
            ],
        },
        headers=customer_headers,
    )
    assert hold.status_code in (200, 201), hold.text
    held_ids = set(hold.json()["holds"][0]["slot_ids"])
    assert held_ids

    last_key = max(_slot_rows(client, facility_id, FUTURE_DATE))
    blocked_id = _slot_rows(client, facility_id, FUTURE_DATE)[last_key]["id"]
    blocked = client.patch(
        f"/slots/{blocked_id}/status",
        json={"status": "blocked", "block_reason": "Maintenance"},
        headers=headers,
    )
    assert blocked.status_code == 200, blocked.text

    preserved_ids = booked_ids | held_ids | {blocked_id}
    with TestingSessionLocal() as db:
        preserved = {
            int(row.id): (
                row.start_time.strftime("%H:%M"),
                row.end_time.strftime("%H:%M"),
                row.status,
            )
            for row in db.query(Slot).filter(Slot.id.in_(preserved_ids)).all()
        }
    assert len(preserved) == len(preserved_ids)

    # Repeated switches: new -> old -> new must stay stable every time.
    for duration in (new_duration, old_duration, new_duration):
        switched = client.patch(
            f"/venues/{venue_id}/facilities/{facility_id}",
            json={"slot_duration_minutes": duration},
            headers=headers,
        )
        assert switched.status_code == 200, switched.text
        regenerated = client.post(
            f"/facilities/{facility_id}/slots/generate", json=generation, headers=headers
        )
        assert regenerated.status_code in (200, 201), regenerated.text
        _assert_duration_grid(
            facility_id,
            FUTURE_DATE,
            duration=duration,
            grid_origin=time(6, 0),
            preserved=preserved,
        )


def test_regenerate_narrow_window_keeps_active_rows_and_prunes_available_outside(
    client: TestClient,
) -> None:
    """Booked/held/blocked rows survive a narrower window; only free rows are pruned."""
    owner_token = _register(client, "+919999990041", "owner")
    headers = {"Authorization": f"Bearer {owner_token}"}
    venue_id = _paid_venue(client, owner_token)
    facility_id = _facility(client, owner_token, venue_id, "Window Court", 60)
    customer_token = _register(client, "+919999990042", "user")
    customer_headers = {"Authorization": f"Bearer {customer_token}"}
    generation = {
        "start_date": FUTURE_DATE.isoformat(),
        "end_date": FUTURE_DATE.isoformat(),
        "open_time": "06:00",
        "close_time": "12:00",
    }
    generated = client.post(
        f"/facilities/{facility_id}/slots/generate", json=generation, headers=headers
    )
    assert generated.status_code in (200, 201), generated.text
    rows = _slot_rows(client, facility_id, FUTURE_DATE)

    booked = client.post(
        "/bookings",
        json={
            "slot_id": rows["06:00"]["id"],
            "duration_minutes": 60,
            "payment_method": "PAY_AT_VENUE",
        },
        headers=customer_headers,
    )
    assert booked.status_code == 201, booked.text
    hold = client.post(
        "/api/v1/public/bookings/hold",
        json={
            "venue_slug": _venue_code(venue_id),
            "customer_phone": "+919999990042",
            "items": [
                {
                    "facility_id": facility_id,
                    "booking_date": FUTURE_DATE.isoformat(),
                    "start_time": "09:00",
                    "duration_minutes": 60,
                }
            ],
        },
        headers=customer_headers,
    )
    assert hold.status_code in (200, 201), hold.text
    held_ids = set(hold.json()["holds"][0]["slot_ids"])
    blocked_id = rows["10:00"]["id"]
    blocked = client.patch(
        f"/slots/{blocked_id}/status",
        json={"status": "blocked", "block_reason": "Maintenance"},
        headers=headers,
    )
    assert blocked.status_code == 200, blocked.text

    with TestingSessionLocal() as db:
        preserved = {
            int(row.id): (
                row.start_time.strftime("%H:%M"),
                row.end_time.strftime("%H:%M"),
                row.status,
            )
            for row in db.query(Slot)
            .filter(Slot.id.in_({rows["06:00"]["id"], *held_ids, blocked_id}))
            .all()
        }

    narrowed = client.post(
        f"/facilities/{facility_id}/slots/generate",
        json={**generation, "open_time": "07:00", "close_time": "11:00"},
        headers=headers,
    )
    assert narrowed.status_code in (200, 201), narrowed.text
    after = _slot_rows(client, facility_id, FUTURE_DATE)
    for slot_id, expected in preserved.items():
        with TestingSessionLocal() as db:
            row = db.get(Slot, slot_id)
        assert row is not None
        assert (
            row.start_time.strftime("%H:%M"),
            row.end_time.strftime("%H:%M"),
            row.status,
        ) == expected
    assert set(preserved) <= {row["id"] for row in after.values()}
    for key, row in after.items():
        if row["id"] in preserved:
            continue
        assert "07:00" <= key < "11:00", (key, row)


def test_unit_duration_change_regrids_existing_schedule(client: TestClient) -> None:
    """Saving a unit duration rebuilds its future grid without a manual Generate."""
    owner_token = _register(client, "+919999990051", "owner")
    headers = {"Authorization": f"Bearer {owner_token}"}
    venue_id = _paid_venue(client, owner_token)
    facility_id = _facility(client, owner_token, venue_id, "Regrid Court", 30)

    generated = client.post(
        f"/facilities/{facility_id}/slots/generate",
        json={
            "start_date": FUTURE_DATE.isoformat(),
            "end_date": FUTURE_DATE.isoformat(),
            "open_time": "06:00",
            "close_time": "12:00",
        },
        headers=headers,
    )
    assert generated.status_code in (200, 201), generated.text
    before = _slot_rows(client, facility_id, FUTURE_DATE)
    assert len(before) == 12, before
    blocked_id = before["10:00"]["id"]
    blocked = client.patch(
        f"/slots/{blocked_id}/status",
        json={"status": "blocked", "block_reason": "Maintenance"},
        headers=headers,
    )
    assert blocked.status_code == 200, blocked.text

    switched = client.patch(
        f"/venues/{venue_id}/facilities/{facility_id}",
        json={"slot_duration_minutes": 60},
        headers=headers,
    )
    assert switched.status_code == 200, switched.text
    assert switched.json()["slot_duration_minutes"] == 60

    after = _slot_rows(client, facility_id, FUTURE_DATE)
    assert after["10:00"]["id"] == blocked_id, after
    assert after["10:00"]["status"] == "blocked", after
    for key, row in after.items():
        if row["id"] == blocked_id:
            continue
        start = time.fromisoformat(row["start_time"])
        end = time.fromisoformat(row["end_time"])
        assert row["status"] == "available", row
        assert _minutes(end) - _minutes(start) == 60, row
        assert (_minutes(start) - _minutes(time(6, 0))) % 60 == 0, row
    assert set(after) == {"06:00", "07:00", "08:00", "09:00", "10:00", "11:00"}, after

    # Re-saving the same duration repairs a stale row without churning the grid.
    with TestingSessionLocal() as db:
        db.add(
            Slot(
                facility_id=facility_id,
                slot_date=FUTURE_DATE,
                start_time=time(5, 30),
                end_time=time(6, 0),
                status="available",
            )
        )
        db.commit()
    resaved = client.patch(
        f"/venues/{venue_id}/facilities/{facility_id}",
        json={"slot_duration_minutes": 60},
        headers=headers,
    )
    assert resaved.status_code == 200, resaved.text
    repaired = _slot_rows(client, facility_id, FUTURE_DATE)
    assert "05:30" not in repaired, repaired
    assert {key: row["id"] for key, row in repaired.items()} == {
        key: row["id"] for key, row in after.items()
    }, repaired


def test_unit_duration_change_invalid_value_does_not_corrupt_or_500(client: TestClient) -> None:
    """Invalid/degenerate duration updates must 4xx (not 500) and keep metadata/slots intact."""
    owner_token = _register(client, "+919999990052", "owner")
    headers = {"Authorization": f"Bearer {owner_token}"}
    venue_id = _paid_venue(client, owner_token)
    facility_id = _facility(client, owner_token, venue_id, "Guard Court", 60)

    generated = client.post(
        f"/facilities/{facility_id}/slots/generate",
        json={
            "start_date": FUTURE_DATE.isoformat(),
            "end_date": FUTURE_DATE.isoformat(),
            "open_time": "06:00",
            "close_time": "08:00",
        },
        headers=headers,
    )
    assert generated.status_code in (200, 201), generated.text
    before = _slot_rows(client, facility_id, FUTURE_DATE)
    assert set(before) == {"06:00", "07:00"}, before

    # Invalid duration (0) used to 500 due to status-name shadowing in regrid; must be a 4xx.
    bad = client.patch(
        f"/venues/{venue_id}/facilities/{facility_id}",
        json={"slot_duration_minutes": 0},
        headers=headers,
    )
    assert bad.status_code == 400, bad.text

    # Metadata and existing slots must remain intact.
    facility = client.get(f"/venues/{venue_id}/facilities", headers=headers)
    assert facility.status_code == 200, facility.text
    row = next(item for item in facility.json() if item["id"] == facility_id)
    assert row["slot_duration_minutes"] == 60, row
    after = _slot_rows(client, facility_id, FUTURE_DATE)
    assert {k: v["id"] for k, v in after.items()} == {k: v["id"] for k, v in before.items()}, after

    # A degenerate/corrupt existing row must not break a valid duration change.
    with TestingSessionLocal() as db:
        db.add(
            Slot(
                facility_id=facility_id,
                slot_date=FUTURE_DATE + __import__("datetime").timedelta(days=1),
                start_time=time(9, 0),
                end_time=time(9, 0),  # degenerate zero-length row
                status="available",
            )
        )
        db.commit()
    switched = client.patch(
        f"/venues/{venue_id}/facilities/{facility_id}",
        json={"slot_duration_minutes": 30},
        headers=headers,
    )
    assert switched.status_code == 200, switched.text
    assert switched.json()["slot_duration_minutes"] == 30
