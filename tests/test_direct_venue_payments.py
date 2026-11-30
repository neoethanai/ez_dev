from typing import Any

from fastapi.testclient import TestClient

from app.core.config import settings
from app.models.venue import Venue
from tests.conftest import TestingSessionLocal


def _register(client: TestClient, phone: str) -> dict[str, str]:
    requested = client.post("/auth/otp/request", json={"phone": phone, "role": "owner"})
    assert requested.status_code == 200
    verified = client.post(
        "/auth/otp/verify",
        json={"phone": phone, "code": requested.json()["otp"]},
    )
    assert verified.status_code == 200
    return {"Authorization": f"Bearer {verified.json()['access_token']}"}


def _create_venue(client: TestClient, headers: dict[str, str], name: str) -> dict[str, Any]:
    response = client.post(
        "/venues",
        json={"name": name, "address": "12 Main Road", "city": "Pune"},
        headers=headers,
    )
    assert response.status_code == 201
    return dict(response.json())


def _activate(client: TestClient, headers: dict[str, str], venue_id: int) -> None:
    order = client.post(f"/venues/{venue_id}/pay-registration", headers=headers)
    assert order.status_code == 201
    confirm = client.post(f"/payments/mock-confirm/{order.json()['gateway_order_id']}")
    assert confirm.status_code == 200


def test_payment_settings_save_and_secret_is_never_exposed(client: TestClient) -> None:
    headers = _register(client, "+919911000201")
    venue = _create_venue(client, headers, "Shakti Sports")

    payload: dict[str, Any] = {
        "venue_id": venue["id"],
        "razorpay_key_id": "rzp_test_shakti001",
        "razorpay_key_secret": "top-secret-razorpay-key",
        "upi_id": "shaktisports@okicici",
        "upi_payee_name": "Shakti Sports",
        "payment_mode": "BOTH",
    }
    saved = client.patch("/api/v1/venues/payment-settings", json=payload, headers=headers)
    assert saved.status_code == 200, saved.text
    assert saved.json()["updated_count"] == 1
    assert saved.json()["venues"][0]["has_razorpay_secret"] is True
    assert "razorpay_key_secret" not in saved.json()["venues"][0]

    mine = client.get("/venues/mine", headers=headers)
    assert mine.status_code == 200
    row = mine.json()[0]
    assert row["razorpay_key_id"] == "rzp_test_shakti001"
    assert row["upi_id"] == "shaktisports@okicici"
    assert row["upi_payee_name"] == "Shakti Sports"
    assert row["payment_mode"] == "BOTH"
    assert row["has_razorpay_secret"] is True
    assert "razorpay_key_secret" not in row

    with TestingSessionLocal() as db:
        stored = db.get(Venue, venue["id"])
        assert stored is not None
        assert stored.razorpay_key_secret == "top-secret-razorpay-key"

    # A blank secret keeps the stored value even though the API omits it.
    payload["razorpay_key_secret"] = ""
    again = client.patch("/api/v1/venues/payment-settings", json=payload, headers=headers)
    assert again.status_code == 200
    with TestingSessionLocal() as db:
        stored = db.get(Venue, venue["id"])
        assert stored is not None
        assert stored.razorpay_key_secret == "top-secret-razorpay-key"


def test_payment_settings_can_sync_to_all_owned_venues(client: TestClient) -> None:
    headers = _register(client, "+919911000202")
    first = _create_venue(client, headers, "First Venue")
    _activate(client, headers, first["id"])
    second = _create_venue(client, headers, "Second Venue")

    response = client.patch(
        "/api/v1/venues/payment-settings",
        json={
            "venue_id": first["id"],
            "upi_id": "branch@okicici",
            "upi_payee_name": "Branch Sports",
            "payment_mode": "BOTH",
            "apply_to_all_venues": True,
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["updated_count"] == 2

    mine = client.get("/venues/mine", headers=headers).json()
    assert [row["id"] for row in mine] == [first["id"], second["id"]]
    for row in mine:
        assert row["upi_id"] == "branch@okicici"
        assert row["upi_payee_name"] == "Branch Sports"
        assert row["payment_mode"] == "BOTH"
        assert row["payout_mode"] == "owner_upi_manual"


def test_public_pricing_exposes_support_whatsapp_number(
    client: TestClient, monkeypatch: Any
) -> None:
    monkeypatch.setattr(settings, "WHATSAPP_SUPPORT_NUMBER", "+919800000123")
    response = client.get("/api/v1/public/pricing")
    assert response.status_code == 200
    assert response.json()["whatsapp_support_number"] == "919800000123"
