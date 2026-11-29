from datetime import date

from fastapi.testclient import TestClient

from app.models.slot import Slot
from tests.conftest import TestingSessionLocal

START_DATE = date(2026, 12, 1)
END_DATE = date(2026, 12, 2)
VENUE_LAT = 18.5476
VENUE_LNG = 73.9135


def _register(client: TestClient, phone: str, role: str) -> str:
    otp_response = client.post("/auth/otp/request", json={"phone": phone, "role": role})
    assert otp_response.status_code == 200
    code = otp_response.json()["otp"]
    verify_response = client.post("/auth/otp/verify", json={"phone": phone, "code": code})
    assert verify_response.status_code == 200
    return str(verify_response.json()["access_token"])


def _create_paid_facility(client: TestClient, token: str) -> tuple[int, int]:
    headers = {"Authorization": f"Bearer {token}"}
    venue_response = client.post(
        "/venues",
        json={
            "name": "Viman Nagar Sports Hub",
            "address": "8 Airport Road, Viman Nagar",
            "city": "Pune",
            "latitude": VENUE_LAT,
            "longitude": VENUE_LNG,
        },
        headers=headers,
    )
    assert venue_response.status_code == 201
    venue_id = int(venue_response.json()["id"])

    payment_response = client.post(f"/venues/{venue_id}/pay-registration", headers=headers)
    assert payment_response.status_code == 201
    confirm_response = client.post(
        f"/payments/mock-confirm/{payment_response.json()['gateway_order_id']}"
    )
    assert confirm_response.status_code == 200

    facility_response = client.post(
        f"/venues/{venue_id}/facilities",
        json={
            "name": "Turf A",
            "sport_or_category": "Football",
            "is_paid_booking": True,
            "price_per_slot_paise": 50000,
            "slot_duration_minutes": 60,
        },
        headers=headers,
    )
    assert facility_response.status_code == 201
    return venue_id, int(facility_response.json()["id"])


def test_generate_block_manual_search_and_list_slots(client: TestClient) -> None:
    owner_token = _register(client, "+918888880001", "owner")
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    _, facility_id = _create_paid_facility(client, owner_token)

    generate_response = client.post(
        f"/facilities/{facility_id}/slots/generate",
        json={
            "start_date": START_DATE.isoformat(),
            "end_date": END_DATE.isoformat(),
            "open_time": "06:00",
            "close_time": "22:00",
        },
        headers=owner_headers,
    )
    assert generate_response.status_code == 201
    generated = generate_response.json()['slots']
    assert len(generated) == 32
    assert generated[0]["start_time"] == "06:00:00"
    assert generated[0]["end_time"] == "07:00:00"
    assert generated[0]["effective_price_paise"] == 50000

    # Regeneration is idempotent: no duplicate (facility, date, start_time) rows.
    repeat_response = client.post(
        f"/facilities/{facility_id}/slots/generate",
        json={
            "start_date": START_DATE.isoformat(),
            "end_date": END_DATE.isoformat(),
            "open_time": "06:00",
            "close_time": "22:00",
        },
        headers=owner_headers,
    )
    assert repeat_response.status_code == 201
    assert repeat_response.json()['created_count'] == 0
    assert repeat_response.json()['slots'] == []

    blocked_id = int(generated[0]["id"])
    block_response = client.patch(
        f"/slots/{blocked_id}/status",
        json={"status": "blocked", "block_reason": "Maintenance"},
        headers=owner_headers,
    )
    assert block_response.status_code == 200
    assert block_response.json()["status"] == "blocked"
    assert block_response.json()["block_reason"] == "Maintenance"

    # Toggling back to available clears the reason.
    unblock_response = client.patch(
        f"/slots/{generated[1]['id']}/status",
        json={"status": "blocked", "block_reason": "Offline walk-in"},
        headers=owner_headers,
    )
    assert unblock_response.status_code == 200
    unblock_response = client.patch(
        f"/slots/{generated[1]['id']}/status",
        json={"status": "available"},
        headers=owner_headers,
    )
    assert unblock_response.status_code == 200
    assert unblock_response.json()["block_reason"] is None

    custom_response = client.post(
        f"/facilities/{facility_id}/slots",
        json={
            "slot_date": START_DATE.isoformat(),
            "start_time": "22:00",
            "end_time": "23:00",
            "status": "available",
            "custom_price_paise": 75000,
        },
        headers=owner_headers,
    )
    assert custom_response.status_code == 201
    custom_slot = custom_response.json()
    assert custom_slot["effective_price_paise"] == 75000
    custom_id = int(custom_slot["id"])

    duplicate_response = client.post(
        f"/facilities/{facility_id}/slots",
        json={
            "slot_date": START_DATE.isoformat(),
            "start_time": "22:00",
            "end_time": "23:00",
        },
        headers=owner_headers,
    )
    assert duplicate_response.status_code == 409

    # A booked slot cannot be toggled by the owner.
    with TestingSessionLocal() as db:
        booked_slot = Slot(
            facility_id=facility_id,
            slot_date=START_DATE,
            start_time="23:00",
            end_time="23:30",
            status="booked",
        )
        db.add(booked_slot)
        db.commit()
        booked_slot_id = booked_slot.id
    booked_response = client.patch(
        f"/slots/{booked_slot_id}/status",
        json={"status": "blocked"},
        headers=owner_headers,
    )
    assert booked_response.status_code == 400

    user_token = _register(client, "+918888880002", "user")
    user_headers = {"Authorization": f"Bearer {user_token}"}

    nearby_response = client.get(
        "/venues/search",
        params={"lat": VENUE_LAT + 0.0001, "lng": VENUE_LNG + 0.0001, "radius_km": 2},
        headers=user_headers,
    )
    assert nearby_response.status_code == 200
    nearby = nearby_response.json()
    assert len(nearby) == 1
    assert nearby[0]["name"] == "Viman Nagar Sports Hub"
    assert nearby[0]["distance_km"] is not None
    assert nearby[0]["distance_km"] < 0.05

    city_response = client.get("/venues/search", params={"city": "pune"}, headers=user_headers)
    assert city_response.status_code == 200
    assert [venue["id"] for venue in city_response.json()] == [nearby[0]["id"]]

    available_response = client.get(
        f"/facilities/{facility_id}/slots",
        params={"slot_date": START_DATE.isoformat(), "only_available": True},
        headers=user_headers,
    )
    assert available_response.status_code == 200
    available = available_response.json()
    available_ids = {slot["id"] for slot in available}
    assert blocked_id not in available_ids
    assert custom_id in available_ids
    assert all(slot["status"] == "available" for slot in available)
    assert next(slot for slot in available if slot["id"] == custom_id)["effective_price_paise"] == 75000

    all_response = client.get(
        f"/facilities/{facility_id}/slots",
        params={"slot_date": START_DATE.isoformat()},
        headers=user_headers,
    )
    assert all_response.status_code == 200
    assert blocked_id in {slot["id"] for slot in all_response.json()}


def test_generate_rejects_invalid_batch(client: TestClient) -> None:
    owner_token = _register(client, "+918888880003", "owner")
    _, facility_id = _create_paid_facility(client, owner_token)

    response = client.post(
        f"/facilities/{facility_id}/slots/generate",
        json={
            "start_date": START_DATE.isoformat(),
            "end_date": date(2027, 3, 2).isoformat(),  # 91 days after START_DATE
            "open_time": "06:00",
            "close_time": "22:00",
        },
        headers={"Authorization": f"Bearer {owner_token}"},
    )
    assert response.status_code == 422
    assert "90 days" in response.text


def test_generate_accepts_full_90_day_batch(client: TestClient) -> None:
    owner_token = _register(client, "+918888880004", "owner")
    _, facility_id = _create_paid_facility(client, owner_token)

    response = client.post(
        f"/facilities/{facility_id}/slots/generate",
        json={
            "start_date": START_DATE.isoformat(),
            "end_date": date(2027, 3, 1).isoformat(),  # 90-day span
            "open_time": "09:00",
            "close_time": "10:00",
        },
        headers={"Authorization": f"Bearer {owner_token}"},
    )
    assert response.status_code == 201
    assert len(response.json()['slots']) == 91
