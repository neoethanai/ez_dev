from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

import app.core.database as database
from app.core.config import settings
from app.models.venue import PaymentTransaction
from app.services import whatsapp_service


def _register(client: TestClient, phone: str, role: str = "owner") -> str:
    request = client.post("/auth/otp/request", json={"phone": phone, "role": role})
    assert request.status_code == 200, request.text
    verify = client.post(
        "/auth/otp/verify", json={"phone": phone, "code": request.json()["otp"]}
    )
    assert verify.status_code == 200, verify.text
    return str(verify.json()["access_token"])


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_active_venue(client: TestClient, token: str) -> dict[str, Any]:
    created = client.post(
        "/venues",
        json={"name": "Dynamic Price Venue", "address": "1 Rate Road", "city": "Pune"},
        headers=_headers(token),
    )
    assert created.status_code == 201, created.text
    venue = dict(created.json())
    payment = client.post(
        f"/venues/{venue['id']}/pay-registration", headers=_headers(token)
    )
    assert payment.status_code == 201, payment.text
    confirm = client.post(f"/payments/mock-confirm/{payment.json()['gateway_order_id']}")
    assert confirm.status_code == 200, confirm.text
    return venue


def _add_facility(
    client: TestClient, token: str, venue_id: int, category: str
) -> Any:
    return client.post(
        f"/venues/{venue_id}/facilities",
        json={
            "name": f"{category} Unit",
            "sport_or_category": category,
            "category": category,
            "is_paid_booking": False,
            "price_per_slot_paise": 0,
            "slot_duration_minutes": 60,
        },
        headers=_headers(token),
    )


def test_admin_price_update_drives_quota_error_unlock_order_and_notice(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin_phone = "+916666666670"
    owner_phone = "+919999999930"
    monkeypatch.setattr(settings, "ADMIN_PHONE", admin_phone)
    monkeypatch.setattr(whatsapp_service, "send_whatsapp_text", lambda phone, text: {"status": "stub"})

    admin_headers = _headers(_register(client, admin_phone))
    owner_token = _register(client, owner_phone)
    owner_headers = _headers(owner_token)

    assert client.get("/api/v1/public/pricing").json()["extra_facility_paise"] == 50000

    update = client.post(
        "/api/v1/admin/pricing",
        json={
            "effective_mode": "immediate",
            "notice_message": "Rates refreshed for owners",
            "first_venue_paise": 150000,
            "first_venue_included_facilities": 3,
            "additional_venue_paise": 100000,
            "additional_venue_included_facilities": 2,
            "extra_facility_paise": 49900,
        },
        headers=admin_headers,
    )
    assert update.status_code == 200, update.text

    public_pricing = client.get("/api/v1/public/pricing").json()
    assert public_pricing["extra_facility_paise"] == 49900
    assert public_pricing["extra_facility_fee_paise"] == 49900
    assert public_pricing["notice_message"] == "Rates refreshed for owners"

    venue = _create_active_venue(client, owner_token)
    venue_id = int(venue["id"])
    for index in range(3):
        category = f"Category {index + 1}"
        assert _add_facility(client, owner_token, venue_id, category).status_code == 201

    over_quota = _add_facility(client, owner_token, venue_id, "Fourth Category")
    assert over_quota.status_code == 402, over_quota.text
    detail = over_quota.json()["detail"]
    assert detail["code"] == "FACILITY_QUOTA_EXCEEDED"
    assert detail["unlock_price_paise"] == 49900
    assert detail["message"] == (
        "Category quota reached (3/3). Pay ₹499 to unlock 1 additional facility category."
    )

    order = client.post(
        f"/api/v1/venues/{venue_id}/quota-unlock/order", headers=owner_headers
    )
    assert order.status_code == 200, order.text
    assert order.json()["amount_paise"] == 49900

    owner_page = (
        Path(__file__).resolve().parents[1] / "app" / "static" / "owner.html"
    ).read_text(encoding="utf-8")
    assert "₹500" not in owner_page
    assert "unlockPriceLabel()" in owner_page


def test_manual_quota_unlock_requires_valid_utr_and_increments_quota(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Manual fallback cannot be confirmed without a persisted 12-char UTR."""
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "")
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "")
    monkeypatch.setattr(settings, "PLATFORM_UPI_ID", "pay@ezzibook")
    monkeypatch.setattr(settings, "WHATSAPP_SUPPORT_NUMBER", "919999999999")

    owner_token = _register(client, "+919999999931")
    headers = _headers(owner_token)

    pricing = client.get("/api/v1/public/pricing").json()
    assert pricing["platform_upi_id"] == "pay@ezzibook"
    assert pricing["support_whatsapp"] == "https://wa.me/919999999999"

    venue = _create_active_venue(client, owner_token)
    venue_id = int(venue["id"])
    for index in range(3):
        assert _add_facility(client, owner_token, venue_id, f"Category {index + 1}").status_code == 201

    order_response = client.post(
        f"/api/v1/venues/{venue_id}/quota-unlock/order", headers=headers
    )
    assert order_response.status_code == 200, order_response.text
    order = order_response.json()
    assert order["mode"] == "manual_upi"
    assert order["platform_upi_id"] == "pay@ezzibook"
    assert order["support_whatsapp"] == "https://wa.me/919999999999"
    assert order["upi_id"] == "pay@ezzibook"

    verify_url = f"/api/v1/venues/{venue_id}/quota-unlock/verify"
    order_id = order["gateway_order_id"]
    for body in (
        {"order_id": order_id},
        {"order_id": order_id, "utr": ""},
        {"order_id": order_id, "utr": "12345678901"},
        {"order_id": order_id, "utr": "1234-5678-9012"},
        {"order_id": order_id, "confirm_manual": True},
    ):
        rejected = client.post(verify_url, json=body, headers=headers)
        assert rejected.status_code in (400, 422), (body, rejected.text)

    utr = "EZB123456789"
    unlocked = client.post(
        verify_url, json={"order_id": order_id, "utr": utr}, headers=headers
    )
    assert unlocked.status_code == 200, unlocked.text
    assert unlocked.json()["status"] == "unlocked"
    assert unlocked.json()["max_facilities"] == 4

    with database.SessionLocal() as db:
        payment = db.execute(
            select(PaymentTransaction).where(
                PaymentTransaction.gateway_order_id == order_id
            )
        ).scalar_one()
        assert payment.status == "paid"
        assert payment.manual_utr == utr

    repeat = client.post(
        verify_url, json={"order_id": order_id, "utr": utr}, headers=headers
    )
    assert repeat.json()["status"] == "already_unlocked"
    assert repeat.json()["max_facilities"] == 4
    assert _add_facility(client, owner_token, venue_id, "Fourth Category").status_code == 201
