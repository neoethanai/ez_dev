from datetime import date, timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import settings
from app.models.slot import Slot
from app.models.user import User, utc_now
from app.services import whatsapp_service
from tests.conftest import TestingSessionLocal

SLOT_DATE = date(2026, 12, 10)


def _register(client: TestClient, phone: str, role: str) -> str:
    otp_response = client.post("/auth/otp/request", json={"phone": phone, "role": role})
    assert otp_response.status_code == 200
    otp_code = otp_response.json()["otp"]
    verify_response = client.post("/auth/otp/verify", json={"phone": phone, "code": otp_code})
    assert verify_response.status_code == 200
    return str(verify_response.json()["access_token"])


def _create_active_venue(client: TestClient, token: str, name: str) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}"}
    venue_response = client.post(
        "/venues",
        json={"name": name, "address": "1 Main Road", "city": "Pune"},
        headers=headers,
    )
    assert venue_response.status_code == 201
    venue = venue_response.json()

    payment_response = client.post(f"/venues/{venue['id']}/pay-registration", headers=headers)
    assert payment_response.status_code == 201
    confirm_response = client.post(
        f"/payments/mock-confirm/{payment_response.json()['gateway_order_id']}"
    )
    assert confirm_response.status_code == 200
    return venue


def _create_facility(
    client: TestClient,
    token: str,
    venue_id: int,
    name: str,
    is_paid_booking: bool,
    price_per_slot_paise: int,
) -> int:
    response = client.post(
        f"/venues/{venue_id}/facilities",
        json={
            "name": name,
            "sport_or_category": "Football",
            "is_paid_booking": is_paid_booking,
            "price_per_slot_paise": price_per_slot_paise,
            "slot_duration_minutes": 60,
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 201
    return int(response.json()["id"])


def _create_slot(client: TestClient, token: str, facility_id: int) -> int:
    response = client.post(
        f"/facilities/{facility_id}/slots",
        json={
            "slot_date": SLOT_DATE.isoformat(),
            "start_time": "09:00",
            "end_time": "10:00",
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 201
    return int(response.json()["id"])


def _capture_whatsapp_text(
    monkeypatch: Any, sent: list[tuple[str, str]]
) -> None:
    def fake_send(phone: str, text: str) -> dict[str, Any]:
        sent.append((phone, text))
        return {"status": "ok"}

    monkeypatch.setattr(whatsapp_service, "send_whatsapp_text", fake_send)


def _send_hi_webhook(client: TestClient, sender_phone: str, message_text: str) -> None:
    response = client.post(
        "/webhooks/whatsapp",
        json={
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messaging_product": "whatsapp",
                                "messages": [
                                    {"from": sender_phone, "text": {"body": message_text}}
                                ],
                            }
                        }
                    ]
                }
            ],
        },
    )
    assert response.status_code == 200


def _extract_wa_token(message: str) -> str:
    for chunk in message.split():
        parsed = urlparse(chunk)
        if parsed.path.startswith("/book/"):
            token = parse_qs(parsed.query).get("wa_token")
            if token:
                return token[0]
    raise AssertionError(f"No wa_token found in WhatsApp message: {message!r}")


def _create_paid_facility_with_slot(
    client: TestClient,
    token: str,
    venue_id: int,
) -> tuple[int, int]:
    facility_id = _create_facility(
        client,
        token,
        venue_id,
        "Metro Turf",
        is_paid_booking=True,
        price_per_slot_paise=50000,
    )
    slot_id = _create_slot(client, token, facility_id)
    return facility_id, slot_id


def test_free_web_booking_confirms_immediately_and_blocks_duplicate(client: TestClient) -> None:
    owner_token = _register(client, "+916666660001", "owner")
    venue = _create_active_venue(client, owner_token, "Free Sports Club")
    facility_id = _create_facility(
        client, owner_token, venue["id"], "Free Court", is_paid_booking=False, price_per_slot_paise=0
    )
    slot_id = _create_slot(client, owner_token, facility_id)
    user_token = _register(client, "+916666660002", "user")
    headers = {"Authorization": f"Bearer {user_token}"}

    response = client.post("/bookings", json={"slot_id": slot_id}, headers=headers)
    assert response.status_code == 201
    booking = response.json()
    assert booking["status"] == "confirmed"
    assert booking["amount_paise"] == 0
    assert booking["booking_source"] == "web"
    assert booking["confirmation_sent_via"] == "web"
    assert booking["gateway_order_id"] is None
    assert booking["slot_id"] == slot_id
    assert booking["facility_id"] == facility_id
    assert booking["venue_id"] == venue["id"]
    assert booking["booking_code"].startswith("BK")

    duplicate = client.post("/bookings", json={"slot_id": slot_id}, headers=headers)
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"] == "Slot is not available for booking"

    mine = client.get("/bookings/me", headers=headers)
    assert mine.status_code == 200
    assert [item["id"] for item in mine.json()] == [booking["id"]]


def test_paid_whatsapp_booking_confirms_after_mock_payment(
    client: TestClient, monkeypatch: Any
) -> None:
    sent: list[tuple[str, str]] = []
    _capture_whatsapp_text(monkeypatch, sent)

    owner_token = _register(client, "+916666660003", "owner")
    venue = _create_active_venue(client, owner_token, "Paid Sports Club")
    facility_id = _create_facility(
        client, owner_token, venue["id"], "Paid Turf", is_paid_booking=True, price_per_slot_paise=50000
    )
    slot_id = _create_slot(client, owner_token, facility_id)
    user_phone = "+916666660004"
    user_token = _register(client, user_phone, "user")
    headers = {"Authorization": f"Bearer {user_token}"}

    response = client.post(
        "/bookings",
        json={"slot_id": slot_id, "booking_source": "whatsapp"},
        headers=headers,
    )
    assert response.status_code == 201
    booking = response.json()
    assert booking["status"] == "pending_payment"
    assert booking["amount_paise"] == 50000
    assert booking["booking_source"] == "whatsapp"
    assert booking["gateway_order_id"] is not None
    assert booking["confirmation_sent_via"] is None
    assert booking["payout_mode"] == "gateway_direct"
    assert booking["ticket_url"].endswith(f"/ticket/{booking['booking_code']}")
    assert sent == []

    confirm = client.post(f"/payments/mock-confirm/{booking['gateway_order_id']}")
    assert confirm.status_code == 200
    assert confirm.json()["status"] == "paid"
    assert confirm.json()["purpose"] == "slot_booking"

    mine = client.get("/bookings/me", headers=headers)
    assert mine.status_code == 200
    confirmed = next(item for item in mine.json() if item["id"] == booking["id"])
    assert confirmed["status"] == "confirmed"
    assert confirmed["gateway_order_id"] == booking["gateway_order_id"]
    assert confirmed["confirmation_sent_via"] == "whatsapp"
    assert len(sent) == 1
    assert sent[0][0] == user_phone
    assert booking["booking_code"] in sent[0][1]
    assert "EZZIBOOK ENTRY PASS" in sent[0][1]
    assert "Show this code at the counter (QR optional)" in sent[0][1]
    assert f"/ticket/{booking['booking_code']}" in sent[0][1]


def test_meta_webhook_verification_and_hi_venue_code(client: TestClient, monkeypatch: Any) -> None:
    owner_token = _register(client, "+916666660005", "owner")
    venue = _create_active_venue(client, owner_token, "Webhook Venue")

    verify = client.get(
        "/webhooks/whatsapp",
        params={
            "hub.mode": "subscribe",
            "hub.challenge": "123456",
            "hub.verify_token": settings.WHATSAPP_VERIFY_TOKEN,
        },
    )
    assert verify.status_code == 200
    assert verify.text == "123456"

    forbidden = client.get(
        "/webhooks/whatsapp",
        params={
            "hub.mode": "subscribe",
            "hub.challenge": "123456",
            "hub.verify_token": "wrong-token",
        },
    )
    assert forbidden.status_code == 403

    sent: list[tuple[str, str]] = []
    _capture_whatsapp_text(monkeypatch, sent)
    sender_phone = "+916666660006"
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "entry-1",
                "changes": [
                    {
                        "value": {
                            "messaging_product": "whatsapp",
                            "messages": [
                                {
                                    "from": sender_phone,
                                    "text": {"body": f" hi {venue['venue_code'].lower()} "},
                                }
                            ],
                        }
                    }
                ],
            }
        ],
    }
    response = client.post("/webhooks/whatsapp", json=payload)
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}

    assert sent and sent[-1][0] == sender_phone
    reply = sent[-1][1]
    assert f"Welcome to {venue['name']}!" in reply
    assert (
        f"{settings.FRONTEND_BASE_URL}/book/{venue['venue_code']}?source=whatsapp&wa_token="
        in reply
    )
    wa_token = _extract_wa_token(reply)
    session = client.post(
        "/auth/whatsapp-session",
        json={"wa_token": wa_token, "consent_accepted": True},
    )
    assert session.status_code == 200
    session_data = session.json()
    assert session_data["token_type"] == "bearer"
    assert session_data["role"] == "user"
    assert session_data["access_token"]
    # A WhatsApp booking token is not a general-purpose bearer token.
    assert (
        client.get(
            "/bookings/me",
            headers={"Authorization": f"Bearer {wa_token}"},
        ).status_code
        == 401
    )

    invalid_payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {"from": sender_phone, "text": {"body": "HI NOTAREALCODE"}}
                            ]
                        }
                    }
                ]
            }
        ]
    }
    invalid_response = client.post("/webhooks/whatsapp", json=invalid_payload)
    assert invalid_response.status_code == 200
    assert sent[-1] == (sender_phone, whatsapp_service.INVALID_VENUE_REPLY)


def test_entry_pass_whatsapp_flow_qr_ticket_and_single_check_in(
    client: TestClient, monkeypatch: Any
) -> None:
    sent: list[tuple[str, str]] = []
    _capture_whatsapp_text(monkeypatch, sent)

    owner_phone = "+916666660007"
    owner_token = _register(client, owner_phone, "owner")
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    venue = _create_active_venue(client, owner_token, "Metro Arena")

    payout_update = client.patch(
        f"/venues/{venue['id']}",
        json={"gateway_linked_account_id": "acc_metro123"},
        headers=owner_headers,
    )
    assert payout_update.status_code == 200
    assert payout_update.json()["payout_mode"] == "gateway_direct"
    assert payout_update.json()["gateway_linked_account_id"] == "acc_metro123"

    facility_id, slot_id = _create_paid_facility_with_slot(
        client, owner_token, venue["id"]
    )

    customer_phone = "+916666660008"
    _send_hi_webhook(client, customer_phone, f"HI {venue['venue_code']}")
    welcome_message = sent[-1][1]
    wa_token = _extract_wa_token(welcome_message)

    no_consent = client.post(
        "/auth/whatsapp-session",
        json={"wa_token": wa_token, "consent_accepted": False},
    )
    assert no_consent.status_code == 400
    assert "privacy policy" in no_consent.json()["detail"]

    session = client.post(
        "/auth/whatsapp-session",
        json={"wa_token": wa_token, "consent_accepted": True},
    )
    assert session.status_code == 200
    session_data = session.json()
    assert session_data["role"] == "user"
    assert session_data["requires_password_setup"] is True
    user_headers = {"Authorization": f"Bearer {session_data['access_token']}"}

    with TestingSessionLocal() as db:
        created_user = db.execute(
            select(User).where(User.phone == customer_phone)
        ).scalars().first()
        assert created_user is not None
        assert created_user.is_verified is True
        assert created_user.consent_accepted_at is not None

    booking_response = client.post(
        "/bookings",
        json={"slot_id": slot_id, "booking_source": "whatsapp"},
        headers=user_headers,
    )
    assert booking_response.status_code == 201
    booking = booking_response.json()
    booking_code = booking["booking_code"]
    assert booking["status"] == "pending_payment"
    assert booking["payout_mode"] == "gateway_direct"
    assert booking["gateway_linked_account_id"] == "acc_metro123"
    assert booking["upi_payment_link"] is None
    assert booking["ticket_url"].endswith(f"/ticket/{booking_code}")
    assert booking["checked_in_at"] is None
    assert booking["facility_id"] == facility_id

    with TestingSessionLocal() as db:
        reserved_slot = db.get(Slot, slot_id)
        assert reserved_slot is not None
        assert reserved_slot.status == "booked"
        assert reserved_slot.reserved_until is not None

    confirm = client.post(f"/payments/mock-confirm/{booking['gateway_order_id']}")
    assert confirm.status_code == 200
    assert confirm.json()["status"] == "paid"

    ticket_message = sent[-1][1]
    assert sent[-1][0] == customer_phone
    assert "EZZIBOOK ENTRY PASS" in ticket_message
    assert booking_code in ticket_message
    assert venue["name"] in ticket_message
    assert f"/ticket/{booking_code}" in ticket_message
    assert "Show this code at the counter (QR optional)" in ticket_message

    ticket_page = client.get(f"/ticket/{booking_code}")
    assert ticket_page.status_code == 200
    assert ticket_page.headers["content-type"].startswith("text/html")
    assert "Digital Entry Pass" in ticket_page.text

    ticket = client.get(f"/bookings/{booking_code}/ticket", headers=user_headers)
    assert ticket.status_code == 200
    ticket_data = ticket.json()
    assert ticket_data["status"] == "confirmed"
    assert ticket_data["venue_name"] == venue["name"]
    assert ticket_data["facility_name"] == "Metro Turf"
    assert ticket_data["qr_payload"] == f"EZZIBOOK:{booking_code}"
    assert ticket_data["checked_in_at"] is None

    qr = client.get(f"/bookings/{booking_code}/ticket-qr", headers=user_headers)
    assert qr.status_code == 200
    assert qr.json()["qr_payload"] == f"EZZIBOOK:{booking_code}"
    assert qr.json()["status"] == "confirmed"

    # Customers cannot self-check in, and other owners cannot scan this venue's pass.
    assert (
        client.post(f"/bookings/{booking_code}/check-in", headers=user_headers).status_code
        == 403
    )
    other_owner_token = _register(client, "+916666660009", "owner")
    assert (
        client.post(
            f"/bookings/{booking_code}/check-in",
            headers={"Authorization": f"Bearer {other_owner_token}"},
        ).status_code
        == 404
    )

    first_scan = client.post(f"/bookings/{booking_code}/check-in", headers=owner_headers)
    assert first_scan.status_code == 200
    first_data = first_scan.json()
    assert first_data["message"] == "Valid Entry Pass ✓"
    assert first_data["booking_code"] == booking_code
    assert first_data["status"] == "confirmed"
    assert first_data["checked_in_at"]

    checked_in_ticket = client.get(
        f"/bookings/{booking_code}/ticket", headers=user_headers
    ).json()
    assert checked_in_ticket["checked_in_at"] is not None

    second_scan = client.post(f"/bookings/{booking_code}/check-in", headers=owner_headers)
    assert second_scan.status_code == 409
    assert second_scan.json()["detail"] == "Already Checked In"

    assert (
        client.post(f"/bookings/{booking_code.lower()}/check-in", headers=owner_headers).status_code
        == 409
    )


def test_owner_upi_manual_booking_returns_direct_upi_link_and_notifies_owner(
    client: TestClient, monkeypatch: Any
) -> None:
    sent: list[tuple[str, str]] = []
    _capture_whatsapp_text(monkeypatch, sent)

    owner_phone = "+916666660010"
    owner_token = _register(client, owner_phone, "owner")
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    venue = _create_active_venue(client, owner_token, "UPI Sports Park")

    missing_upi = client.patch(
        f"/venues/{venue['id']}",
        json={"payout_mode": "owner_upi_manual"},
        headers=owner_headers,
    )
    assert missing_upi.status_code == 400
    assert missing_upi.json()["detail"] == (
        "owner_upi_id is required for owner_upi_manual payout mode"
    )

    upi_update = client.patch(
        f"/venues/{venue['id']}",
        json={"payout_mode": "owner_upi_manual", "owner_upi_id": "owner@okicici"},
        headers=owner_headers,
    )
    assert upi_update.status_code == 200
    assert upi_update.json()["payout_mode"] == "owner_upi_manual"
    assert upi_update.json()["owner_upi_id"] == "owner@okicici"

    _, slot_id = _create_paid_facility_with_slot(client, owner_token, venue["id"])
    user_token = _register(client, "+916666660011", "user")
    user_headers = {"Authorization": f"Bearer {user_token}"}

    response = client.post("/bookings", json={"slot_id": slot_id}, headers=user_headers)
    assert response.status_code == 201
    booking = response.json()
    assert booking["status"] == "pending_payment"
    assert booking["payout_mode"] == "owner_upi_manual"
    assert booking["gateway_linked_account_id"] is None
    upi_link = booking["upi_payment_link"]
    assert upi_link is not None
    assert upi_link.startswith("upi://pay?pa=owner@okicici")
    assert "am=500.00" in upi_link
    assert "cu=INR" in upi_link
    assert f"tn={booking['booking_code']}" in upi_link
    assert "pn=UPI%20Sports%20Park" in upi_link

    assert sent and sent[-1][0] == owner_phone
    assert booking["booking_code"] in sent[-1][1]
    assert "Direct UPI payment pending verification" in sent[-1][1]

    no_upi_available = client.patch(
        f"/venues/{venue['id']}",
        json={"owner_upi_id": None},
        headers=owner_headers,
    )
    assert no_upi_available.status_code == 400


def test_expired_payment_reservation_releases_slot(client: TestClient) -> None:
    owner_token = _register(client, "+916666660012", "owner")
    venue = _create_active_venue(client, owner_token, "Reservation Arena")
    facility_id, slot_id = _create_paid_facility_with_slot(
        client, owner_token, venue["id"]
    )

    first_user_token = _register(client, "+916666660013", "user")
    first_headers = {"Authorization": f"Bearer {first_user_token}"}
    booking_response = client.post(
        "/bookings", json={"slot_id": slot_id}, headers=first_headers
    )
    assert booking_response.status_code == 201
    booking = booking_response.json()

    with TestingSessionLocal() as db:
        slot = db.get(Slot, slot_id)
        assert slot is not None
        slot.reserved_until = utc_now() - timedelta(minutes=1)
        db.commit()

    listing = client.get(
        f"/facilities/{facility_id}/slots",
        params={"slot_date": SLOT_DATE.isoformat()},
    )
    assert listing.status_code == 200
    listed_slot = next(item for item in listing.json() if item["id"] == slot_id)
    assert listed_slot["status"] == "available"

    assert client.get(f"/bookings/{booking['booking_code']}/ticket").status_code == 404
    late_payment = client.post(f"/payments/mock-confirm/{booking['gateway_order_id']}")
    assert late_payment.status_code == 409
    assert late_payment.json()["detail"] == (
        "This slot reservation expired. Please book again."
    )

    second_user_token = _register(client, "+916666660014", "user")
    rebook = client.post(
        "/bookings",
        json={"slot_id": slot_id},
        headers={"Authorization": f"Bearer {second_user_token}"},
    )
    assert rebook.status_code == 201
    assert rebook.json()["slot_id"] == slot_id


def test_my_bookings_pagination_includes_display_fields(client: TestClient) -> None:
    owner_token = _register(client, "+916666660015", "owner")
    venue = _create_active_venue(client, owner_token, "Paginated Arena")
    facility_id = _create_facility(
        client,
        owner_token,
        venue["id"],
        "Paginated Court",
        is_paid_booking=False,
        price_per_slot_paise=0,
    )
    user_token = _register(client, "+916666660016", "user")
    headers = {"Authorization": f"Bearer {user_token}"}

    bookings: list[dict[str, Any]] = []
    for index in range(12):
        slot_response = client.post(
            f"/facilities/{facility_id}/slots",
            json={
                "slot_date": (SLOT_DATE + timedelta(days=index)).isoformat(),
                "start_time": "09:00",
                "end_time": "10:00",
            },
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert slot_response.status_code == 201
        booking_response = client.post(
            "/bookings",
            json={"slot_id": slot_response.json()["id"]},
            headers=headers,
        )
        assert booking_response.status_code == 201
        bookings.append(booking_response.json())

    first_page = client.get("/bookings/me", headers=headers)
    assert first_page.status_code == 200
    page_one = first_page.json()
    assert len(page_one) == 10
    assert [item["id"] for item in page_one] == [item["id"] for item in bookings[:10]]
    assert all(item["venue_name"] == "Paginated Arena" for item in page_one)
    assert all(item["facility_name"] == "Paginated Court" for item in page_one)
    assert all("is_upcoming" in item for item in page_one)
    assert page_one[0]["slot_date"] == SLOT_DATE.isoformat()
    assert page_one[0]["start_time"] == "09:00:00"
    assert page_one[0]["end_time"] == "10:00:00"

    second_page = client.get(
        "/bookings/me", params={"limit": 10, "offset": 10}, headers=headers
    )
    assert second_page.status_code == 200
    assert [item["id"] for item in second_page.json()] == [
        item["id"] for item in bookings[10:]
    ]

    limited = client.get("/bookings/me", params={"limit": 3}, headers=headers)
    assert len(limited.json()) == 3

    invalid = client.get("/bookings/me", params={"limit": 0}, headers=headers)
    assert invalid.status_code == 422

