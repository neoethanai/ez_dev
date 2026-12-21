from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app.services.venue_service import default_allow_duration_extend


def _ist_today() -> date:
    return datetime.now(ZoneInfo("Asia/Kolkata")).date()


def _register(client: TestClient, phone: str, role: str) -> str:
    request = client.post("/auth/otp/request", json={"phone": phone, "role": role})
    assert request.status_code == 200, request.text
    verify = client.post(
        "/auth/otp/verify", json={"phone": phone, "code": request.json()["otp"]}
    )
    assert verify.status_code == 200, verify.text
    return str(verify.json()["access_token"])


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _active_venue(client: TestClient, token: str) -> dict[str, Any]:
    response = client.post(
        "/venues",
        json={"name": "Duration Venue", "address": "1 Court Road", "city": "Pune"},
        headers=_headers(token),
    )
    assert response.status_code == 201, response.text
    venue = response.json()
    payment = client.post(
        f"/venues/{venue['id']}/pay-registration", headers=_headers(token)
    )
    assert payment.status_code == 201, payment.text
    confirm = client.post(f"/payments/mock-confirm/{payment.json()['gateway_order_id']}")
    assert confirm.status_code == 200, confirm.text
    return venue


def _add_facility(
    client: TestClient, token: str, venue_id: int, name: str, category: str, **extra: Any
) -> dict[str, Any]:
    response = client.post(
        f"/venues/{venue_id}/facilities",
        json={
            "name": name,
            "sport_or_category": category,
            "category": category,
            "is_paid_booking": False,
            "slot_duration_minutes": 60,
            **extra,
        },
        headers=_headers(token),
    )
    assert response.status_code == 201, response.text
    return response.json()


def _grid_facility(client: TestClient, code: str, category: str, slot_date: date) -> dict[str, Any]:
    response = client.get(
        f"/api/v1/public/venues/{code}/availability-grid",
        params={"date": slot_date.isoformat(), "category": category},
    )
    assert response.status_code == 200, response.text
    facilities = [
        facility
        for group in response.json()["categories"]
        for facility in group["facilities"]
    ]
    assert facilities, response.text
    return facilities[0]


def test_defaults_and_public_duration_extension_fields(client: TestClient) -> None:
    assert default_allow_duration_extend("Dental Care Studio") is False
    assert default_allow_duration_extend("Turf") is True

    owner = _register(client, "+919700000101", "owner")
    venue = _active_venue(client, owner)
    venue_id = int(venue["id"])
    code = str(venue["venue_code"])

    clinic = _add_facility(
        client, owner, venue_id, "Dr. Rao", "Dental Care", payment_mode="ONLINE_ONLY"
    )
    assert clinic["booking_mode"] == "ONLINE"
    assert clinic["allow_duration_extend"] is False
    assert clinic["extension_step_minutes"] is None

    court = _add_facility(
        client,
        owner,
        venue_id,
        "Court 1",
        "Badminton",
        payment_mode="PAY_AT_VENUE",
        extension_step_minutes=30,
    )
    assert court["booking_mode"] == "WALK_IN"
    assert court["allow_duration_extend"] is True
    assert court["extension_step_minutes"] == 30

    patched = client.patch(
        f"/venues/{venue_id}/facilities/{clinic['id']}",
        json={"allow_duration_extend": True, "extension_step_minutes": 45},
        headers=_headers(owner),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["allow_duration_extend"] is True
    assert patched.json()["extension_step_minutes"] == 45

    slot_date = _ist_today() + timedelta(days=2)
    for facility_id in (clinic["id"], court["id"]):
        slot = client.post(
            f"/facilities/{facility_id}/slots",
            json={
                "slot_date": slot_date.isoformat(),
                "start_time": "09:00",
                "end_time": "10:00",
            },
            headers=_headers(owner),
        )
        assert slot.status_code == 201, slot.text

    public = client.get(f"/venues/code/{code}")
    assert public.status_code == 200, public.text
    public_facilities = {item["id"]: item for item in public.json()["facilities"]}
    assert public_facilities[clinic["id"]]["booking_mode"] == "ONLINE"
    assert public_facilities[clinic["id"]]["extension_step_minutes"] == 45
    assert public_facilities[court["id"]]["booking_mode"] == "WALK_IN"
    assert public_facilities[court["id"]]["allow_duration_extend"] is True

    grid_facility = _grid_facility(client, code, "Badminton", slot_date)
    assert grid_facility["booking_mode"] == "WALK_IN"
    assert grid_facility["allow_duration_extend"] is True
    assert grid_facility["extension_step_minutes"] == 30
    assert grid_facility["slot_duration_minutes"] == 60

    bulk = client.patch(
        f"/api/v1/venues/{venue_id}/categories/bulk-update",
        json={
            "category": "Badminton",
            "booking_mode": "BOTH",
            "allow_duration_extend": False,
            "extension_step_minutes": None,
        },
        headers=_headers(owner),
    )
    assert bulk.status_code == 200, bulk.text

    updated = _grid_facility(client, code, "Badminton", slot_date)
    assert updated["booking_mode"] == "BOTH"
    assert updated["allow_duration_extend"] is False
    assert updated["extension_step_minutes"] is None


def _bulk_units(
    client: TestClient,
    token: str,
    venue_id: int,
    prefix: str,
    **extra: Any,
) -> list[dict[str, Any]]:
    response = client.post(
        f"/api/v1/venues/{venue_id}/facilities/bulk",
        json={
            "category": "Badminton",
            "unit_prefix": prefix,
            "start_number": 1,
            "count": 2,
            "price_per_slot": 50000,
            "slot_duration_minutes": 60,
            **extra,
        },
        headers=_headers(token),
    )
    assert response.status_code == 201, response.text
    return list(response.json())


def test_bulk_add_units_slot_extension_fields(client: TestClient) -> None:
    owner = _register(client, "+919700000202", "owner")
    venue = _active_venue(client, owner)
    venue_id = int(venue["id"])

    extended = _bulk_units(
        client,
        owner,
        venue_id,
        "Ext Court",
        allow_extension=True,
        extension_increment_mins=30,
    )
    assert len(extended) == 2
    for unit in extended:
        assert unit["allow_duration_extend"] is True
        assert unit["extension_step_minutes"] == 30

    default_increment = _bulk_units(
        client, owner, venue_id, "Default Court", allow_extension=True
    )
    assert len(default_increment) == 2
    for unit in default_increment:
        assert unit["allow_duration_extend"] is True
        assert unit["extension_step_minutes"] is None

    omitted = _bulk_units(client, owner, venue_id, "Plain Court")
    assert len(omitted) == 2
    for unit in omitted:
        assert unit["allow_duration_extend"] is False
        assert unit["extension_step_minutes"] is None

    invalid = client.post(
        f"/api/v1/venues/{venue_id}/facilities/bulk",
        json={
            "category": "Badminton",
            "unit_prefix": "Invalid Court",
            "count": 1,
            "price_per_slot": 50000,
            "allow_extension": True,
            "extension_increment_mins": 4,
        },
        headers=_headers(owner),
    )
    assert invalid.status_code == 422, invalid.text
