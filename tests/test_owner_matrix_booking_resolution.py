from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models.booking import Booking
from app.models.slot import Slot
from app.models.user import User
from app.models.venue import Facility
from tests.conftest import TestingSessionLocal
from tests.test_passed_slots import _register

SLOT_DATE: date = (datetime.now(ZoneInfo("Asia/Kolkata")) + timedelta(days=2)).date()
GROUP_CODE = "CART-MATRIX-EXTENDED"
PRIMARY_CODE = "BK45684"
SECONDARY_CODE = "BK45685"
GROUP_TOTAL_PAISE = 60000
CUSTOMER_PHONE = "+919999999999"
UNIT_NAME = "Wooden Court 2"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _setup_matrix_facility(client: TestClient, token: str) -> int:
    headers = _auth(token)
    venue = client.post(
        "/venues",
        json={"name": "Matrix Arena", "address": "Main Road", "city": "Pune"},
        headers=headers,
    ).json()
    order = client.post(
        f"/venues/{venue['id']}/pay-registration", headers=headers
    ).json()
    client.post(f"/payments/mock-confirm/{order['gateway_order_id']}")
    facility = client.post(
        f"/venues/{venue['id']}/facilities",
        json={
            "name": UNIT_NAME,
            "sport_or_category": "Badminton",
            "is_paid_booking": True,
            "price_per_slot_paise": 40000,
            "slot_duration_minutes": 60,
        },
        headers=headers,
    )
    assert facility.status_code == 201, facility.text
    return int(facility.json()["id"])


def _add_slot(
    client: TestClient, token: str, facility_id: int, start: str, end: str
) -> dict[str, Any]:
    response = client.post(
        f"/facilities/{facility_id}/slots",
        json={
            "slot_date": SLOT_DATE.isoformat(),
            "start_time": start,
            "end_time": end,
        },
        headers=_auth(token),
    )
    assert response.status_code == 201, response.text
    return response.json()


def _seed_extended_booking(
    client: TestClient, token: str, facility_id: int, owner_phone: str
) -> dict[str, int]:
    """90-minute booking across 06:00-07:00 and 07:00-08:00 (₹600 total)."""
    with TestingSessionLocal() as db:
        facility = db.get(Facility, facility_id)
        assert facility is not None
        owner_id = db.execute(
            select(User.id).where(User.phone == owner_phone)
        ).scalar_one()
        slots = list(
            db.execute(
                select(Slot)
                .where(
                    Slot.facility_id == facility_id,
                    Slot.slot_date == SLOT_DATE,
                )
                .order_by(Slot.start_time, Slot.id)
            ).scalars().all()
        )
        booked_slots = [slot for slot in slots if slot.start_time < time(8, 0)]
        assert len(booked_slots) == 2
        booking_ids: dict[str, int] = {}
        for slot, code, amount in zip(
            booked_slots, (PRIMARY_CODE, SECONDARY_CODE), (40000, 20000)
        ):
            slot.status = "booked"
            db.add(slot)
            booking = Booking(
                booking_code=code,
                cart_group_code=GROUP_CODE,
                user_id=int(owner_id),
                slot_id=int(slot.id),
                duration_minutes=90,
                facility_id=facility_id,
                venue_id=int(facility.venue_id),
                slot_date=SLOT_DATE,
                start_time=slot.start_time,
                customer_name="Matrix Guest",
                customer_phone=CUSTOMER_PHONE,
                booking_source="web",
                amount_paise=amount,
                status="confirmed",
                payment_method="PAY_AT_VENUE",
                payment_status="PENDING",
            )
            db.add(booking)
            db.flush()
            booking_ids[slot.start_time.strftime("%H:%M")] = int(booking.id)
        db.commit()
        return booking_ids


def _matrix_cells(client: TestClient, facility_id: int) -> dict[str, dict[str, Any]]:
    response = client.get(
        f"/facilities/{facility_id}/slots",
        params={"slot_date": SLOT_DATE.isoformat()},
    )
    assert response.status_code == 200, response.text
    return {str(slot["start_time"])[:5]: slot for slot in response.json()}


def _prepare(
    client: TestClient, owner_phone: str
) -> tuple[str, int, dict[str, int]]:
    token = _register(client, owner_phone, "owner")
    facility_id = _setup_matrix_facility(client, token)
    for start, end in (
        ("06:00", "07:00"),
        ("07:00", "08:00"),
        ("08:00", "09:00"),
    ):
        _add_slot(client, token, facility_id, start, end)
    booking_ids = _seed_extended_booking(client, token, facility_id, owner_phone)
    return token, facility_id, booking_ids


def test_secondary_cell_carries_canonical_group_details(client: TestClient) -> None:
    owner_phone = "+919700456840"
    _token, facility_id, booking_ids = _prepare(client, owner_phone)
    cells = _matrix_cells(client, facility_id)
    primary = cells["06:00"]
    secondary = cells["07:00"]

    expected_ids = sorted(booking_ids.values())
    for cell in (primary, secondary):
        assert cell["status"] == "booked"
        assert cell["booking_code"] == PRIMARY_CODE
        assert cell["unit_name"] == UNIT_NAME
        assert cell["booking_phone"] == CUSTOMER_PHONE
        assert cell["group_total_paise"] == GROUP_TOTAL_PAISE
        assert cell["booking_amount_paise"] == GROUP_TOTAL_PAISE
        assert sorted(cell["group_booking_ids"]) == expected_ids
        assert cell["payment_status"] == "PENDING"
        assert str(cell["booking_start_time"]).startswith("06:00")
        assert str(cell["booking_end_time"]).startswith("07:30")

    # The secondary cell keeps its own actionable row id and raw slot price,
    # but the modal facts above come from the group, not this base price.
    assert primary["booking_id"] != secondary["booking_id"]
    assert secondary["effective_price_paise"] == 40000


def test_mark_paid_settles_whole_group_once(client: TestClient) -> None:
    owner_phone = "+919700456841"
    token, facility_id, booking_ids = _prepare(client, owner_phone)
    secondary_id = booking_ids["07:00"]

    first = client.post(
        f"/api/v1/owner/bookings/{secondary_id}/mark-paid", headers=_auth(token)
    )
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["booking_code"] == PRIMARY_CODE
    assert body["payment_status"] == "PAID"
    assert body["group_total_paise"] == GROUP_TOTAL_PAISE
    assert str(body["start_time"]).startswith("06:00")
    assert str(body["end_time"]).startswith("07:30")

    cells = _matrix_cells(client, facility_id)
    for start in ("06:00", "07:00"):
        assert cells[start]["payment_status"] == "PAID"

    # A second tap (or a tap from the other covered cell) is idempotent.
    again = client.post(
        f"/api/v1/owner/bookings/{secondary_id}/mark-paid", headers=_auth(token)
    )
    assert again.status_code == 200, again.text
    assert again.json()["payment_status"] == "PAID"

    with TestingSessionLocal() as db:
        rows = list(
            db.execute(
                select(Booking)
                .where(Booking.cart_group_code == GROUP_CODE)
                .order_by(Booking.id)
            ).scalars().all()
        )
        assert len(rows) == 2
        assert all(row.payment_status == "PAID" for row in rows)


def test_adjust_time_preserves_full_90_minute_duration(client: TestClient) -> None:
    owner_phone = "+919700456842"
    token, facility_id, booking_ids = _prepare(client, owner_phone)
    cells = _matrix_cells(client, facility_id)
    target_slot_id = int(cells["07:00"]["id"])

    response = client.post(
        f"/api/v1/owner/bookings/{booking_ids['06:00']}/adjust-time",
        json={"slot_id": target_slot_id},
        headers=_auth(token),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["booking_code"] == PRIMARY_CODE
    assert str(body["start_time"]).startswith("07:00")
    assert str(body["end_time"]).startswith("08:30")
    assert body["group_total_paise"] == GROUP_TOTAL_PAISE

    with TestingSessionLocal() as db:
        rows = list(
            db.execute(
                select(Booking)
                .where(Booking.cart_group_code == GROUP_CODE)
                .order_by(Booking.id)
            ).scalars().all()
        )
        assert len(rows) == 2
        assert all(int(row.duration_minutes or 0) == 90 for row in rows)
        new_slot_ids = {int(row.slot_id) for row in rows}
        new_slots = list(
            db.execute(select(Slot).where(Slot.id.in_(new_slot_ids))).scalars().all()
        )
        assert {slot.start_time.strftime("%H:%M") for slot in new_slots} == {"07:00", "08:00"}
        assert all(slot.status == "booked" for slot in new_slots)
        old_slots = list(
            db.execute(
                select(Slot).where(
                    Slot.facility_id == facility_id,
                    Slot.slot_date == SLOT_DATE,
                    Slot.start_time.in_((time(6, 0), time(7, 0), time(8, 0))),
                )
            ).scalars().all()
        )
        by_start = {slot.start_time.strftime("%H:%M"): slot for slot in old_slots}
        assert by_start["06:00"].status == "available"

    cells = _matrix_cells(client, facility_id)
    for start in ("07:00", "08:00"):
        assert cells[start]["booking_code"] == PRIMARY_CODE
        assert cells[start]["group_total_paise"] == GROUP_TOTAL_PAISE
        assert str(cells[start]["booking_start_time"]).startswith("07:00")
        assert str(cells[start]["booking_end_time"]).startswith("08:30")
