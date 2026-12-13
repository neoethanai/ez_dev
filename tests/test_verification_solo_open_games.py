from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import settings
from app.models.booking import BookingParticipant
from app.models.user import User
from app.services import booking_service, whatsapp_service
from app.services.venue_service import (
    _maps_distance_km,
    extract_maps_coordinates,
    is_valid_gstin,
)
from tests.conftest import TestingSessionLocal
from tests.test_passed_slots import _register

IST = ZoneInfo("Asia/Kolkata")
SOLO_SWITCH_BLOCKED_DETAIL = (
    "Cannot switch to Solo Plan while more than 1 active venue or facility exists. "
    "Disable extra facilities first."
)


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_active_venue(
    client: TestClient, token: str, name: str, **extra: Any
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": name,
        "address": "1 Main Road",
        "city": "Pune",
    }
    payload.update(extra)
    created = client.post("/venues", json=payload, headers=_headers(token))
    assert created.status_code == 201
    venue = dict(created.json())
    order = client.post(
        f"/venues/{venue['id']}/pay-registration", headers=_headers(token)
    )
    assert order.status_code == 201
    confirmed = client.post(
        f"/payments/mock-confirm/{order.json()['gateway_order_id']}"
    )
    assert confirmed.status_code == 200
    return venue


def _create_facility(client: TestClient, token: str, venue_id: int, name: str) -> int:
    created = client.post(
        f"/venues/{venue_id}/facilities",
        json={
            "name": name,
            "sport_or_category": "Badminton",
            "is_paid_booking": False,
            "price_per_slot_paise": 0,
            "slot_duration_minutes": 60,
        },
        headers=_headers(token),
    )
    assert created.status_code == 201
    return int(created.json()["id"])


def _create_slot(client: TestClient, token: str, facility_id: int) -> int:
    return _create_slot_at(client, token, facility_id, "09:00", "10:00")


def _create_slot_at(
    client: TestClient, token: str, facility_id: int, start: str, end: str
) -> int:
    slot_date = (datetime.now(IST).date() + timedelta(days=3)).isoformat()
    created = client.post(
        f"/facilities/{facility_id}/slots",
        json={
            "slot_date": slot_date,
            "start_time": start,
            "end_time": end,
        },
        headers=_headers(token),
    )
    assert created.status_code == 201
    return int(created.json()["id"])


def test_gstin_checksum_validator_and_maps_proximity() -> None:
    assert is_valid_gstin("27AAPFU0939F1ZV") is True
    assert is_valid_gstin("27AAACT2727Q1ZW") is True
    assert is_valid_gstin("27AAPFU0939F1ZW") is False
    assert is_valid_gstin("27AAPFU0939F1Z") is False

    coordinates = extract_maps_coordinates(
        "https://www.google.com/maps?q=18.5204,73.8567"
    )
    assert coordinates == (18.5204, 73.8567)
    assert _maps_distance_km((18.5204, 73.8567), (18.5220, 73.8580)) < 3.0
    assert _maps_distance_km((18.5204, 73.8567), (19.0760, 72.8777)) > 3.0


def test_invalid_registration_does_not_self_verify(client: TestClient) -> None:
    token = _register(client, "+917100000601", "owner")
    venue = _create_active_venue(
        client,
        token,
        "Unverified Studio",
        latitude=18.5204,
        longitude=73.8567,
        google_maps_url="https://www.google.com/maps/@18.5204,73.8567,17z",
        registration_number="27AAPFU0939F1ZW",
    )
    assert venue["is_verified"] is False

    corrected = client.patch(
        f"/venues/{venue['id']}",
        json={"registration_number": "27AAPFU0939F1ZV"},
        headers=_headers(token),
    )
    assert corrected.status_code == 200
    assert corrected.json()["is_verified"] is True


def test_solo_plan_limits_and_trial_grant(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin_phone = "+917100000602"
    monkeypatch.setattr(settings, "ADMIN_PHONE", admin_phone)
    admin_token = _register(client, admin_phone, "owner")
    owner_token = _register(client, "+917100000603", "owner")
    owner_id = int(client.get("/auth/me", headers=_headers(owner_token)).json()["id"])

    first_venue = _create_active_venue(client, owner_token, "Solo Venue One")
    first_facility = _create_facility(client, owner_token, first_venue["id"], "Solo Court")

    granted = client.post(
        f"/api/v1/admin/owners/{owner_id}/grant-trial",
        json={"days": 7},
        headers=_headers(admin_token),
    )
    assert granted.status_code == 200
    assert granted.json()["plan_code"] == "SOLO"
    assert granted.json()["message"] == "7-day Solo Plan trial granted"

    second_venue = client.post(
        "/venues",
        json={"name": "Solo Venue Two", "address": "2 Main Road", "city": "Pune"},
        headers=_headers(owner_token),
    )
    assert second_venue.status_code == 402

    second_facility = client.post(
        f"/venues/{first_venue['id']}/facilities",
        json={
            "name": "Second Solo Court",
            "sport_or_category": "Badminton",
            "is_paid_booking": False,
            "price_per_slot_paise": 0,
        },
        headers=_headers(owner_token),
    )
    assert second_facility.status_code == 402
    assert first_facility > 0

    default_trial = client.post(
        f"/api/v1/admin/owners/{owner_id}/grant-trial",
        json={},
        headers=_headers(admin_token),
    )
    assert default_trial.status_code == 200
    assert default_trial.json()["trial_days"] == 30

    switched = client.post(
        f"/api/v1/admin/owners/{owner_id}/plan",
        json={"plan_code": "STANDARD"},
        headers=_headers(admin_token),
    )
    assert switched.status_code == 200
    assert switched.json()["plan_code"] == "STANDARD"
    allowed_venue = client.post(
        "/venues",
        json={"name": "Standard Venue Two", "address": "2 Main Road", "city": "Pune"},
        headers=_headers(owner_token),
    )
    assert allowed_venue.status_code == 201


def test_open_game_capacity_join_leave_and_ticket(client: TestClient) -> None:
    owner_token = _register(client, "+917100000604", "owner")
    booker_token = _register(client, "+917100000605", "user")
    joiner_one_token = _register(client, "+917100000606", "user")
    joiner_two_token = _register(client, "+917100000607", "user")
    joiner_three_token = _register(client, "+917100000608", "user")

    venue = _create_active_venue(client, owner_token, "Open Game Arena")
    facility_id = _create_facility(client, owner_token, venue["id"], "Open Court")
    slot_id = _create_slot(client, owner_token, facility_id)

    created = client.post(
        "/bookings",
        json={"slot_id": slot_id},
        headers=_headers(booker_token),
    )
    assert created.status_code == 201
    booking = created.json()
    booking_id = int(booking["id"])

    opened = client.post(
        f"/bookings/{booking_id}/open-game",
        json={
            "is_open_game": True,
            "players_needed": 2,
            "skill_level": "Intermediate",
        },
        headers=_headers(booker_token),
    )
    assert opened.status_code == 200
    assert opened.json()["booking_id"] == booking_id
    assert opened.json()["spots_remaining"] == 2

    listed = client.get("/bookings/open-games", params={"city": "Pune"})
    assert listed.status_code == 200
    assert booking_id in {item["booking_id"] for item in listed.json()}

    first_join = client.post(
        f"/bookings/{booking_id}/join", headers=_headers(joiner_one_token)
    )
    assert first_join.status_code == 200
    assert first_join.json()["spots_remaining"] == 1

    second_join = client.post(
        f"/bookings/{booking_id}/join", headers=_headers(joiner_two_token)
    )
    assert second_join.status_code == 200
    assert second_join.json()["players_joined"] == 2
    assert second_join.json()["spots_remaining"] == 0

    full_game = client.post(
        f"/bookings/{booking_id}/join", headers=_headers(joiner_three_token)
    )
    assert full_game.status_code == 409
    assert "spots" in full_game.json()["detail"]

    left = client.post(
        f"/bookings/{booking_id}/leave", headers=_headers(joiner_one_token)
    )
    assert left.status_code == 200
    assert left.json()["players_joined"] == 1
    assert left.json()["spots_remaining"] == 1

    ticket = client.get(f"/bookings/{booking['booking_code']}/ticket")
    assert ticket.status_code == 200
    assert ticket.json()["booking_id"] == booking_id
    assert ticket.json()["is_open_game"] is True
    assert ticket.json()["players_needed"] == 2
    assert ticket.json()["players_joined"] == 1
    assert date.fromisoformat(ticket.json()["slot_date"]) == datetime.now(
        IST
    ).date() + timedelta(days=3)


def test_solo_downgrade_blocked_until_extra_facilities_disabled(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin_phone = "+917100000700"
    monkeypatch.setattr(settings, "ADMIN_PHONE", admin_phone)
    admin_token = _register(client, admin_phone, "owner")
    owner_token = _register(client, "+917100000701", "owner")
    owner_id = int(client.get("/auth/me", headers=_headers(owner_token)).json()["id"])

    venue = _create_active_venue(client, owner_token, "Downgrade Venue")
    first_facility = _create_facility(client, owner_token, venue["id"], "Court A")
    second_facility = _create_facility(client, owner_token, venue["id"], "Court B")

    blocked = client.post(
        f"/api/v1/admin/owners/{owner_id}/plan",
        json={"plan_code": "SOLO"},
        headers=_headers(admin_token),
    )
    assert blocked.status_code == 400
    assert blocked.json()["detail"] == SOLO_SWITCH_BLOCKED_DETAIL

    eligibility = client.get(
        f"/api/v1/admin/owners/{owner_id}/solo-eligibility",
        headers=_headers(admin_token),
    )
    assert eligibility.status_code == 200
    assert eligibility.json()["can_switch"] is False
    assert eligibility.json()["active_facilities"] == 2
    assert eligibility.json()["message"] == SOLO_SWITCH_BLOCKED_DETAIL

    disabled = client.patch(
        f"/admin/facilities/{second_facility}/status",
        json={"is_active": False, "reason": "Extra court taken offline"},
        headers=_headers(admin_token),
    )
    assert disabled.status_code == 200

    allowed = client.post(
        f"/api/v1/admin/owners/{owner_id}/plan",
        json={"plan_code": "SOLO"},
        headers=_headers(admin_token),
    )
    assert allowed.status_code == 200
    assert allowed.json()["plan_code"] == "SOLO"
    assert first_facility != second_facility


def test_open_game_blocks_host_user_and_host_phone(client: TestClient) -> None:
    owner_token = _register(client, "+917100000710", "owner")
    booker_token = _register(client, "+917100000711", "user")

    venue = _create_active_venue(client, owner_token, "Self Join Arena")
    facility_id = _create_facility(client, owner_token, venue["id"], "Court")
    slot_id = _create_slot(client, owner_token, facility_id)
    booking = client.post("/bookings", json={"slot_id": slot_id}, headers=_headers(booker_token))
    assert booking.status_code == 201
    booking_id = int(booking.json()["id"])
    opened = client.post(
        f"/bookings/{booking_id}/open-game",
        json={"is_open_game": True, "players_needed": 2, "skill_level": "Intermediate"},
        headers=_headers(booker_token),
    )
    assert opened.status_code == 200

    host_join = client.post(
        f"/bookings/{booking_id}/join", headers=_headers(booker_token)
    )
    assert host_join.status_code == 400
    assert host_join.json()["detail"] == "You cannot join your own Open Game"

    me = client.get("/auth/me", headers=_headers(booker_token)).json()
    host_phone = str(me["phone"])
    same_phone_user = User(
        id=int(me["id"]) + 100_000,
        phone=host_phone,
        role="user",
        full_name="Host Twin",
        is_active=True,
    )
    with TestingSessionLocal() as db:
        with pytest.raises(HTTPException) as raised:
            booking_service.join_open_game(
                db=db, user=same_phone_user, booking_id=booking_id
            )
    assert raised.value.status_code == 400
    assert raised.value.detail == "You cannot join your own Open Game"


def test_open_game_cancel_and_reschedule_sync_participants(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner_token = _register(client, "+917100000720", "owner")
    booker_token = _register(client, "+917100000721", "user")
    joiner_token = _register(client, "+917100000722", "user")
    joiner_phone = str(
        client.get("/auth/me", headers=_headers(joiner_token)).json()["phone"]
    )
    messages: list[tuple[str, str]] = []

    def capture_message(phone: str, text: str) -> dict[str, str]:
        messages.append((phone, text))
        return {"status": "offline"}

    monkeypatch.setattr(whatsapp_service, "send_whatsapp_text", capture_message)

    venue = _create_active_venue(client, owner_token, "Sync Arena")
    facility_id = _create_facility(client, owner_token, venue["id"], "Court")
    cancel_slot = _create_slot_at(client, owner_token, facility_id, "09:00", "10:00")
    source_slot = _create_slot_at(client, owner_token, facility_id, "11:00", "12:00")
    target_slot = _create_slot_at(client, owner_token, facility_id, "12:00", "13:00")

    def new_open_game(slot: int) -> tuple[int, str]:
        booking = client.post(
            "/bookings", json={"slot_id": slot}, headers=_headers(booker_token)
        )
        assert booking.status_code == 201
        booking_id = int(booking.json()["id"])
        opened = client.post(
            f"/bookings/{booking_id}/open-game",
            json={"is_open_game": True, "players_needed": 2, "skill_level": "Intermediate"},
            headers=_headers(booker_token),
        )
        assert opened.status_code == 200
        joined = client.post(
            f"/bookings/{booking_id}/join", headers=_headers(joiner_token)
        )
        assert joined.status_code == 200
        return booking_id, str(booking.json()["booking_code"])

    cancel_id, cancel_code = new_open_game(cancel_slot)
    cancelled = client.post(
        f"/bookings/{cancel_code}/cancel",
        json={"reason": "Host cancelled the game"},
        headers=_headers(booker_token),
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["is_open_game"] is False
    with TestingSessionLocal() as db:
        rows = db.execute(
            select(BookingParticipant).where(
                BookingParticipant.booking_id == cancel_id
            )
        ).scalars().all()
    assert len(rows) == 1
    assert rows[0].status == "CANCELLED_BY_HOST"
    assert any(
        phone == joiner_phone and "cancel" in text.lower() for phone, text in messages
    )

    messages.clear()
    reschedule_id, reschedule_code = new_open_game(source_slot)
    rescheduled = client.post(
        f"/bookings/{reschedule_code}/reschedule",
        json={"slot_id": target_slot},
        headers=_headers(booker_token),
    )
    assert rescheduled.status_code == 200
    assert rescheduled.json()["is_open_game"] is True
    assert any(
        phone == joiner_phone
        and "/ticket/" in text
        and reschedule_code in text
        and "12:00" in text
        for phone, text in messages
    )
    with TestingSessionLocal() as db:
        remaining = db.execute(
            select(BookingParticipant).where(
                BookingParticipant.booking_id == reschedule_id
            )
        ).scalars().all()
    assert len(remaining) == 1
    assert remaining[0].status == "JOINED"
