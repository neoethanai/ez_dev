"""End-to-end backend coverage for Razorpay and direct-UPI customer checkout."""

from __future__ import annotations

import hashlib
import hmac
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import settings
from app.models.booking import Booking
from app.models.slot import Slot
from app.models.venue import Venue
from app.services import booking_service
from tests.conftest import TestingSessionLocal

SLOT_DATE = "2027-01-02"


def _register(client: TestClient, phone: str, role: str) -> str:
    requested = client.post("/auth/otp/request", json={"phone": phone, "role": role})
    assert requested.status_code == 200, requested.text
    verified = client.post(
        "/auth/otp/verify",
        json={"phone": phone, "code": requested.json()["otp"]},
    )
    assert verified.status_code == 200, verified.text
    return str(verified.json()["access_token"])


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_venue(client: TestClient, owner_token: str, name: str) -> dict[str, Any]:
    created = client.post(
        "/venues",
        json={"name": name, "address": "1 Checkout Road", "city": "Pune"},
        headers=_headers(owner_token),
    )
    assert created.status_code == 201, created.text
    venue = created.json()
    payment = client.post(
        f"/venues/{venue['id']}/pay-registration", headers=_headers(owner_token)
    )
    assert payment.status_code == 201, payment.text
    confirmed = client.post(
        f"/payments/mock-confirm/{payment.json()['gateway_order_id']}"
    )
    assert confirmed.status_code == 200, confirmed.text
    return dict(venue)


def _configure_payment(
    client: TestClient,
    owner_token: str,
    venue_id: int,
    *,
    razorpay: bool,
) -> None:
    payload: dict[str, Any] = {
        "venue_id": venue_id,
        "payment_mode": "BOTH",
        "upi_id": "checkout@upi",
        "upi_payee_name": "Checkout Venue",
    }
    if razorpay:
        payload.update(
            razorpay_key_id="rzp_test_checkoutkey",
            razorpay_key_secret="checkout_secret",
        )
    response = client.patch(
        "/api/v1/venues/payment-settings",
        json=payload,
        headers=_headers(owner_token),
    )
    assert response.status_code == 200, response.text


def _add_unit_and_slot(
    client: TestClient, owner_token: str, venue_id: int
) -> tuple[int, int]:
    unit = client.post(
        f"/api/v1/venues/{venue_id}/facilities/bulk",
        json={
            "category": "Badminton",
            "unit_prefix": "Court",
            "start_number": 1,
            "count": 1,
            "price_per_slot": 30_000,
            "slot_duration_minutes": 60,
        },
        headers=_headers(owner_token),
    )
    assert unit.status_code == 201, unit.text
    facility_id = int(unit.json()[0]["id"])
    slot = client.post(
        f"/facilities/{facility_id}/slots",
        json={
            "slot_date": SLOT_DATE,
            "start_time": "09:00",
            "end_time": "10:00",
        },
        headers=_headers(owner_token),
    )
    assert slot.status_code == 201, slot.text
    return facility_id, int(slot.json()["id"])


def _create_online_booking(
    client: TestClient, customer_token: str, slot_id: int
) -> dict[str, Any]:
    response = client.post(
        "/bookings",
        json={"slot_id": slot_id, "payment_method": "ONLINE", "booking_source": "web"},
        headers=_headers(customer_token),
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


class _FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload


def test_public_payment_options_never_expose_secret(client: TestClient) -> None:
    owner = _register(client, "+919810000001", "owner")
    venue = _create_venue(client, owner, "Payment Options Club")
    _configure_payment(client, owner, int(venue["id"]), razorpay=True)

    public = client.get(f"/venues/code/{venue['venue_code']}")
    assert public.status_code == 200, public.text
    data = public.json()
    assert data["has_razorpay"] is True
    assert data["razorpay_key_id"] == "rzp_test_checkoutkey"
    assert data["upi_id"] == "checkout@upi"
    assert data["upi_payee_name"] == "Checkout Venue"
    assert "razorpay_key_secret" not in data
    assert "checkout_secret" not in public.text


def test_razorpay_order_is_idempotent_and_signature_confirms_booking(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = _register(client, "+919810000002", "owner")
    customer = _register(client, "+919810000003", "user")
    venue = _create_venue(client, owner, "Razorpay Checkout Club")
    _configure_payment(client, owner, int(venue["id"]), razorpay=True)
    _, slot_id = _add_unit_and_slot(client, owner, int(venue["id"]))
    booking = _create_online_booking(client, customer, slot_id)
    code = booking["booking_code"]

    assert booking["has_razorpay"] is True
    assert booking["razorpay_key_id"] == "rzp_test_checkoutkey"
    assert "razorpay_key_secret" not in booking
    assert "checkout_secret" not in str(booking)

    calls: list[dict[str, Any]] = []

    def fake_post(url: str, **kwargs: Any) -> _FakeResponse:
        calls.append({"url": url, **kwargs})
        return _FakeResponse({"id": "order_checkout_123"})

    monkeypatch.setattr(booking_service.httpx, "post", fake_post)

    first = client.post(
        f"/api/v1/public/bookings/{code}/razorpay/order", headers=_headers(customer)
    )
    assert first.status_code == 200, first.text
    order = first.json()
    assert order["order_id"] == "order_checkout_123"
    assert order["razorpay_key_id"] == "rzp_test_checkoutkey"
    assert order["amount_paise"] == 30_000
    assert calls[0]["auth"] == ("rzp_test_checkoutkey", "checkout_secret")

    second = client.post(
        f"/api/v1/public/bookings/{code}/razorpay/order", headers=_headers(customer)
    )
    assert second.status_code == 200, second.text
    assert second.json()["order_id"] == "order_checkout_123"
    assert len(calls) == 1

    payment_id = "pay_checkout_456"
    signature = hmac.new(
        b"checkout_secret",
        f"order_checkout_123|{payment_id}".encode(),
        hashlib.sha256,
    ).hexdigest()
    bad_verify = client.post(
        f"/api/v1/public/bookings/{code}/razorpay/verify",
        json={
            "razorpay_order_id": "order_checkout_123",
            "razorpay_payment_id": payment_id,
            "razorpay_signature": "bad-signature",
        },
        headers=_headers(customer),
    )
    assert bad_verify.status_code == 400

    verified = client.post(
        f"/api/v1/public/bookings/{code}/razorpay/verify",
        json={
            "razorpay_order_id": "order_checkout_123",
            "razorpay_payment_id": payment_id,
            "razorpay_signature": signature,
        },
        headers=_headers(customer),
    )
    assert verified.status_code == 200, verified.text
    assert verified.json()["status"] == "CONFIRMED"
    assert verified.json()["approved"] is True

    with TestingSessionLocal() as db:
        stored = db.execute(select(Booking).where(Booking.booking_code == code)).scalar_one()
        assert stored.status == "confirmed"
        assert stored.payment_status == "PAID"
        assert stored.payment_method == "RAZORPAY"

    repeat = client.post(
        f"/api/v1/public/bookings/{code}/razorpay/verify",
        json={
            "razorpay_order_id": "order_checkout_123",
            "razorpay_payment_id": payment_id,
            "razorpay_signature": signature,
        },
        headers=_headers(customer),
    )
    assert repeat.status_code == 200, repeat.text
    assert repeat.json()["message"] == "Payment already verified."


def test_upi_claim_owner_approval_and_rejection_release_slots(client: TestClient) -> None:
    owner = _register(client, "+919810000004", "owner")
    customer = _register(client, "+919810000005", "user")
    other = _register(client, "+919810000006", "user")
    venue = _create_venue(client, owner, "Direct UPI Checkout Club")
    _configure_payment(client, owner, int(venue["id"]), razorpay=False)
    facility_id, slot_id = _add_unit_and_slot(client, owner, int(venue["id"]))
    approve_booking = _create_online_booking(client, customer, slot_id)

    reject_slot = client.post(
        f"/facilities/{facility_id}/slots",
        json={"slot_date": SLOT_DATE, "start_time": "11:00", "end_time": "12:00"},
        headers=_headers(owner),
    )
    assert reject_slot.status_code == 201, reject_slot.text
    reject_booking = _create_online_booking(
        client, customer, int(reject_slot.json()["id"])
    )

    code = approve_booking["booking_code"]
    forbidden = client.post(
        f"/api/v1/public/bookings/{code}/claim-upi",
        json={"utr": "ABCDEFGHIJKL"},
        headers=_headers(other),
    )
    assert forbidden.status_code == 404

    invalid_utr = client.post(
        f"/api/v1/public/bookings/{code}/claim-upi",
        json={"utr": "short"},
        headers=_headers(customer),
    )
    assert invalid_utr.status_code == 422

    claimed = client.post(
        f"/api/v1/public/bookings/{code}/claim-upi",
        json={"utr": "abcdefghijkl"},
        headers=_headers(customer),
    )
    assert claimed.status_code == 200, claimed.text
    assert claimed.json()["status"] == "PAYMENT_CLAIMED"
    assert claimed.json()["booking_code"] == code

    with TestingSessionLocal() as db:
        stored = db.execute(select(Booking).where(Booking.booking_code == code)).scalar_one()
        slot = db.get(Slot, stored.slot_id)
        assert stored.status == "PAYMENT_CLAIMED"
        assert stored.payment_method == "UPI"
        assert stored.upi_utr == "ABCDEFGHIJKL"
        assert stored.payment_claimed_at is not None
        assert slot is not None and slot.reserved_until is not None
        remaining = slot.reserved_until - datetime.now(timezone.utc)
        assert timedelta(minutes=25) < remaining <= timedelta(minutes=30)

    ledger = client.get(
        "/api/v1/owner/bookings?date_filter=all&status_filter=payment_claimed",
        headers=_headers(owner),
    )
    assert ledger.status_code == 200, ledger.text
    assert any(item["booking_code"] == code for item in ledger.json()["items"])
    claimed_row = next(
        item for item in ledger.json()["items"] if item["booking_code"] == code
    )
    assert claimed_row["upi_utr"] == "ABCDEFGHIJKL"

    approved = client.post(
        f"/api/v1/venues/{venue['id']}/bookings/{code}/verify-payment",
        json={"approve": True},
        headers=_headers(owner),
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["approved"] is True

    with TestingSessionLocal() as db:
        stored = db.execute(select(Booking).where(Booking.booking_code == code)).scalar_one()
        slot = db.get(Slot, stored.slot_id)
        assert stored.status == "confirmed"
        assert stored.payment_status == "PAID"
        assert stored.payment_method == "UPI"
        assert slot is not None and slot.reserved_until is None

    reject_code = reject_booking["booking_code"]
    client.post(
        f"/api/v1/public/bookings/{reject_code}/claim-upi",
        json={},
        headers=_headers(customer),
    )
    rejected = client.post(
        f"/api/v1/venues/{venue['id']}/bookings/{reject_code}/verify-payment",
        json={"approve": False},
        headers=_headers(owner),
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "CANCELLED"

    with TestingSessionLocal() as db:
        stored = db.execute(
            select(Booking).where(Booking.booking_code == reject_code)
        ).scalar_one()
        slot = db.get(Slot, stored.slot_id)
        venue_row = db.get(Venue, int(venue["id"]))
        assert stored.status == "CANCELLED"
        assert stored.payment_status == "CANCELLED"
        assert slot is not None and slot.status == "available"
        assert venue_row is not None
        assert "checkout_secret" not in (venue_row.razorpay_key_secret or "")

    wrong_owner = _register(client, "+919810000007", "owner")
    refused = client.post(
        f"/api/v1/venues/{venue['id']}/bookings/{code}/verify-payment",
        json={"approve": True},
        headers=_headers(wrong_owner),
    )
    assert refused.status_code == 404


def test_cart_checkout_payment_options_cover_every_booking(client: TestClient) -> None:
    owner = _register(client, "+919810000008", "owner")
    customer = _register(client, "+919810000009", "user")
    venue = _create_venue(client, owner, "Cart Checkout Club")
    _configure_payment(client, owner, int(venue["id"]), razorpay=False)
    facility_id, first_slot = _add_unit_and_slot(client, owner, int(venue["id"]))
    second_slot = client.post(
        f"/facilities/{facility_id}/slots",
        json={"slot_date": SLOT_DATE, "start_time": "11:00", "end_time": "12:00"},
        headers=_headers(owner),
    )
    assert second_slot.status_code == 201, second_slot.text

    created = client.post(
        "/api/v1/public/bookings/cart",
        json={
            "venue_slug": venue["venue_code"],
            "customer_name": "Checkout Customer",
            "customer_phone": "+919810000009",
            "items": [
                {
                    "facility_id": facility_id,
                    "booking_date": SLOT_DATE,
                    "start_time": "09:00",
                    "duration_minutes": 60,
                },
                {
                    "facility_id": facility_id,
                    "booking_date": SLOT_DATE,
                    "start_time": "11:00",
                    "duration_minutes": 60,
                },
            ],
            "booking_source": "web",
        },
        headers=_headers(customer),
    )
    assert created.status_code == 201, created.text
    cart = created.json()
    assert cart["total_paise"] == 60_000
    assert all(
        item["upi_id"] == "checkout@upi" and "razorpay_key_secret" not in item
        for item in cart["bookings"]
    )

    claimed = client.post(
        f"/api/v1/public/bookings/{cart['cart_group_code']}/claim-upi",
        json={"utr": "CART12345678"},
        headers=_headers(customer),
    )
    assert claimed.status_code == 200, claimed.text
    assert claimed.json()["booking_code"] == cart["cart_group_code"]

    with TestingSessionLocal() as db:
        rows = db.execute(
            select(Booking).where(Booking.cart_group_code == cart["cart_group_code"])
        ).scalars().all()
        assert len(rows) == 2
        assert all(row.status == "PAYMENT_CLAIMED" for row in rows)
        assert all(row.upi_utr == "CART12345678" for row in rows)

    assert settings.APP_ENV in {"dev", "test"}
