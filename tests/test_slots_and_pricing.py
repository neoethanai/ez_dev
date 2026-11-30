from datetime import date

from fastapi.testclient import TestClient

from tests.conftest import TestingSessionLocal
from app.models.slot import Slot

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
