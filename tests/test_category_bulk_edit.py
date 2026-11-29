from collections.abc import Generator
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.orm import Session
from fastapi.testclient import TestClient

from app.core.security import create_access_token
from app.models.booking import Booking
from app.models.slot import Slot
from app.models.user import User
from app.models.venue import Facility, Venue
from tests.conftest import TestingSessionLocal


@pytest.fixture()
def db() -> Generator[Session, None, None]:
    with TestingSessionLocal() as session:
        yield session


def _ist_today() -> date:
    return datetime.now(ZoneInfo("Asia/Kolkata")).date()


def _auth(client: TestClient, user: User) -> dict[str, str]:
    token = create_access_token({"sub": str(user.id)})
    return {"Authorization": f"Bearer {token}"}


def _create_user(db: Session, phone: str, role: str, name: str) -> User:
    user = User(
        phone=phone,
        full_name=name,
        hashed_password="x",
        role=role,
        is_verified=True,
    )
    db.add(user)
    db.flush()
    return user


def _create_venue(db: Session, owner: User, name: str, code: str) -> Venue:
    venue = Venue(
        owner_id=owner.id,
        name=name,
        venue_code=code,
        address="1 Main Road",
        city="Pune",
        is_paid_active=True,
    )
    db.add(venue)
    db.flush()
    return venue


def _create_facility(
    db: Session,
    venue: Venue,
    name: str,
    category: str,
    price_paise: int = 0,
    paid: bool = False,
) -> Facility:
    facility = Facility(
        venue_id=venue.id,
        name=name,
        sport_or_category=category,
        category=category,
        is_paid_booking=paid,
        price_per_slot_paise=price_paise,
        slot_duration_minutes=60,
        payment_mode="ONLINE_ONLY",
        is_active=True,
    )
    db.add(facility)
    db.flush()
    return facility


def _create_slot(
    db: Session,
    facility: Facility,
    slot_date: date,
    hour: int,
    status: str = "available",
) -> Slot:
    slot = Slot(
        facility_id=facility.id,
        slot_date=slot_date,
        start_time=time(hour, 0),
        end_time=time(hour + 1, 0),
        status=status,
    )
    db.add(slot)
    db.flush()
    return slot


def test_bulk_update_category_updates_units_and_future_available_slots(client: TestClient, db: Session) -> None:
    owner = _create_user(db, "9999900001", "owner", "Bulk Owner")
    venue = _create_venue(db, owner, "Bulk Venue", "BULK01")
    badminton_1 = _create_facility(db, venue, "Court 1", "Badminton")
    badminton_2 = _create_facility(db, venue, "Court 2", "badminton ")
    table_tennis = _create_facility(db, venue, "Table", "Table Tennis")
    today = _ist_today()
    slot_1 = _create_slot(db, badminton_1, today, 9)
    slot_2 = _create_slot(db, badminton_2, today, 10)
    slot_3 = _create_slot(db, table_tennis, today, 11)
    db.commit()

    response = client.patch(
        f"/api/v1/venues/{venue.id}/categories/bulk-update",
        headers=_auth(client, owner),
        json={
            "category": "BADMINTON",
            "price_per_slot": 30000,
            "weekend_price_per_slot": None,
            "slot_duration_minutes": 90,
            "booking_mode": "BOTH",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["updated_unit_count"] == 2
    assert body["updated_available_slot_count"] == 2

    db.refresh(badminton_1)
    db.refresh(badminton_2)
    db.refresh(table_tennis)
    db.refresh(slot_1)
    db.refresh(slot_2)
    db.refresh(slot_3)
    assert badminton_1.price_per_slot_paise == 30000
    assert badminton_2.price_per_slot_paise == 30000
    assert badminton_1.slot_duration_minutes == 90
    assert badminton_1.payment_mode == "BOTH"
    assert badminton_1.is_paid_booking is True
    assert badminton_1.weekend_price is None
    assert table_tennis.price_per_slot_paise == 0
    assert slot_1.custom_price_paise == 30000
    assert slot_2.custom_price_paise == 30000
    assert slot_3.custom_price_paise is None


def test_bulk_update_requires_owner_and_valid_payload(client: TestClient, db: Session) -> None:
    owner = _create_user(db, "9999900002", "owner", "Bulk Owner 2")
    other = _create_user(db, "9999900003", "owner", "Other Owner")
    venue = _create_venue(db, owner, "Another Venue", "BULK02")
    _create_facility(db, venue, "Court", "Badminton")
    db.commit()

    payload = {
        "category": "Badminton",
        "price_per_slot": 10000,
        "weekend_price_per_slot": None,
        "slot_duration_minutes": 60,
        "booking_mode": "ONLINE",
    }
    # Ownership is checked before the bulk edit runs; a foreign venue is hidden.
    assert (
        client.patch(
            f"/api/v1/venues/{venue.id}/categories/bulk-update",
            headers=_auth(client, other),
            json=payload,
        ).status_code
        == 404
    )
    assert (
        client.patch(
            f"/api/v1/venues/{venue.id}/categories/bulk-update",
            headers=_auth(client, owner),
            json={**payload, "booking_mode": "INVALID"},
        ).status_code
        == 422
    )


def test_bulk_update_reprices_only_future_available_slots(client: TestClient, db: Session) -> None:
    owner = _create_user(db, "9999900004", "owner", "Bulk Owner 3")
    venue = _create_venue(db, owner, "Reprice Venue", "BULK03")
    facility = _create_facility(db, venue, "Court", "Tennis", price_paise=10000, paid=True)
    today = _ist_today()
    past_slot = _create_slot(db, facility, today - timedelta(days=1), 9)
    blocked_slot = _create_slot(db, facility, today, 10, status="blocked")
    future_slot = _create_slot(db, facility, today + timedelta(days=1), 11)
    db.commit()

    response = client.patch(
        f"/api/v1/venues/{venue.id}/categories/bulk-update",
        headers=_auth(client, owner),
        json={
            "category": "tennis",
            "price_per_slot": 25000,
            "weekend_price_per_slot": None,
            "slot_duration_minutes": 60,
            "booking_mode": "BOTH",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["updated_available_slot_count"] == 1
    db.refresh(past_slot)
    db.refresh(blocked_slot)
    db.refresh(future_slot)
    assert past_slot.custom_price_paise is None
    assert blocked_slot.custom_price_paise is None
    assert future_slot.custom_price_paise == 25000


def test_delete_facility_hard_deletes_without_real_bookings(client: TestClient, db: Session) -> None:
    owner = _create_user(db, "9999900005", "owner", "Delete Owner")
    venue = _create_venue(db, owner, "Delete Venue", "BULK04")
    facility = _create_facility(db, venue, "Unused Court", "Badminton", price_paise=10000, paid=True)
    _create_slot(db, facility, _ist_today(), 9)
    db.commit()
    facility_id = facility.id

    response = client.delete(
        f"/api/v1/venues/{venue.id}/facilities/{facility_id}",
        headers=_auth(client, owner),
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "deleted"}
    assert db.query(Facility).filter(Facility.id == facility_id).first() is None
    assert db.query(Slot).filter(Slot.facility_id == facility_id).count() == 0


def test_delete_facility_archives_when_booking_history_exists(client: TestClient, db: Session) -> None:
    owner = _create_user(db, "9999900006", "owner", "Archive Owner")
    customer = _create_user(db, "9999900007", "customer", "Archive Customer")
    venue = _create_venue(db, owner, "Archive Venue", "BULK05")
    facility = _create_facility(db, venue, "Used Court", "Badminton", price_paise=10000, paid=True)
    slot = _create_slot(db, facility, _ist_today() - timedelta(days=1), 9)
    booking = Booking(
        booking_code="BKARCHIVE",
        user_id=customer.id,
        slot_id=slot.id,
        facility_id=facility.id,
        venue_id=venue.id,
        slot_date=slot.slot_date,
        start_time=slot.start_time,
        amount_paise=10000,
        status="confirmed",
    )
    db.add(booking)
    db.commit()

    response = client.delete(
        f"/api/v1/venues/{venue.id}/facilities/{facility.id}",
        headers=_auth(client, owner),
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "archived"}
    db.refresh(facility)
    assert facility.is_active is False
