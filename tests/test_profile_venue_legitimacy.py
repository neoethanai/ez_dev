from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from tests.test_passed_slots import _register


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_active_venue(
    client: TestClient,
    token: str,
    name: str,
    city: str = "Pune",
    **extra: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": name,
        "address": "1 Main Road",
        "city": city,
    }
    payload.update(extra)
    response = client.post("/venues", json=payload, headers=_headers(token))
    assert response.status_code == 201
    venue = dict(response.json())
    order = client.post(
        f"/venues/{venue['id']}/pay-registration", headers=_headers(token)
    )
    assert order.status_code == 201
    client.post(f"/payments/mock-confirm/{order.json()['gateway_order_id']}")
    return venue


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("patch", "/auth/me"),
        ("put", "/auth/me"),
        ("patch", "/api/v1/auth/me"),
        ("put", "/api/v1/auth/me"),
    ],
)
def test_profile_name_accepts_patch_and_put(
    client: TestClient, method: str, path: str
) -> None:
    token = _register(client, "+917000000501", "user")
    response = getattr(client, method)(
        path,
        json={"full_name": "  Aarna Mehta  "},
        headers=_headers(token),
    )
    assert response.status_code == 200
    assert response.json()["full_name"] == "Aarna Mehta"

    me = client.get("/auth/me", headers=_headers(token))
    assert me.json()["full_name"] == "Aarna Mehta"


@pytest.mark.parametrize("path", ["/auth/register", "/api/v1/auth/register"])
def test_otp_signup_saves_full_name(client: TestClient, path: str) -> None:
    phone = "+917000000502"
    otp = client.post(
        "/auth/otp/request", json={"phone": phone, "role": "user"}
    )
    assert otp.status_code == 200

    response = client.post(
        path,
        json={
            "phone": phone,
            "code": otp.json()["otp"],
            "password": "strongpass123",
            "full_name": "Kabir Shah",
        },
    )
    assert response.status_code == 200
    me = client.get("/auth/me", headers=_headers(response.json()["access_token"]))
    assert me.json()["full_name"] == "Kabir Shah"


def test_venue_saves_google_maps_and_registration_details(client: TestClient) -> None:
    token = _register(client, "+917000000503", "owner")
    maps_url = "https://www.google.com/maps/@18.5204,73.8567,17z"
    venue = _create_active_venue(
        client,
        token,
        "Legitimate Turf",
        latitude=18.5204,
        longitude=73.8567,
        google_maps_url=maps_url,
        business_category="Sports Turf",
        registration_number="27AAPFU0939F1ZV",
    )
    assert venue["google_maps_url"] == maps_url
    assert venue["business_category"] == "Sports Turf"
    assert venue["registration_number"] == "27AAPFU0939F1ZV"
    assert venue["is_verified"] is True

    updated = client.patch(
        f"/venues/{venue['id']}",
        json={
            "google_maps_url": "https://www.google.com/maps?q=18.5204,73.8567",
            "registration_number": "UDYAM-MH-12-1234567",
        },
        headers=_headers(token),
    )
    assert updated.status_code == 200
    assert updated.json()["google_maps_url"] == "https://www.google.com/maps?q=18.5204,73.8567"
    assert updated.json()["registration_number"] == "UDYAM-MH-12-1234567"

    public = client.get(f"/venues/code/{venue['venue_code']}")
    assert public.status_code == 200
    assert (
        public.json()["google_maps_url"]
        == "https://www.google.com/maps?q=18.5204,73.8567"
    )
    assert public.json()["is_verified"] is True


def test_admin_can_approve_venue_verification(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin_phone = "+917000000504"
    monkeypatch.setattr(settings, "ADMIN_PHONE", admin_phone)
    admin_token = _register(client, admin_phone, "owner")
    owner_token = _register(client, "+917000000505", "owner")
    venue = _create_active_venue(
        client,
        owner_token,
        "Approved Studio",
        business_category="Studio",
        registration_number="UDYAM-MH-12-1234567",
        latitude=18.5204,
        longitude=73.8567,
        google_maps_url="https://www.google.com/maps?q=18.5204,73.8567",
    )
    assert venue["is_verified"] is True

    approval = client.patch(
        f"/admin/venues/{venue['id']}/status",
        json={
            "is_paid_active": True,
            "reason": "Documents checked",
            "is_verified": True,
        },
        headers=_headers(admin_token),
    )
    assert approval.status_code == 200

    mine = client.get("/venues/mine", headers=_headers(owner_token))
    assert mine.status_code == 200
    matching = next(item for item in mine.json() if item["id"] == venue["id"])
    assert matching["is_verified"] is True


def test_city_search_returns_venues_without_gps(client: TestClient) -> None:
    token = _register(client, "+917000000506", "owner")
    venue = _create_active_venue(client, token, "Pune City Hall", "Pune")

    response = client.get("/venues/search", params={"city": "Pune"})
    assert response.status_code == 200
    results = response.json()
    assert venue["id"] in {item["id"] for item in results}
    found = next(item for item in results if item["id"] == venue["id"])
    assert found["latitude"] is None
    assert found["longitude"] is None
