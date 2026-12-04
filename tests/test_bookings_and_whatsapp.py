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


def _capture_whatsapp_payloads(monkeypatch: Any) -> list[dict[str, Any]]:
    """Capture every native Cloud API payload (buttons, lists, CTA URLs)."""
    payloads: list[dict[str, Any]] = []

    def fake_payload(payload: dict[str, Any]) -> dict[str, Any]:
        payloads.append(payload)
        return {"status": "ok"}

    monkeypatch.setattr(whatsapp_service, "_send_cloud_api_payload", fake_payload)
    return payloads


def _last_cta_url(payloads: list[dict[str, Any]]) -> str:
    """The most recent interactive CTA URL, i.e. what the customer can tap."""
    for payload in reversed(payloads):
        interactive = payload.get("interactive") or {}
        if interactive.get("type") == "cta_url":
            return str(interactive["action"]["parameters"]["url"])
    raise AssertionError(f"No CTA URL in payloads: {payloads!r}")


def _last_cta_payload(payloads: list[dict[str, Any]]) -> dict[str, Any]:
    """The most recent interactive CTA payload (button text, body, footer)."""
    for payload in reversed(payloads):
        interactive = payload.get("interactive") or {}
        if interactive.get("type") == "cta_url":
            return payload
    raise AssertionError(f"No CTA payload in payloads: {payloads!r}")


def _token_from_url(url: str) -> str:
    token = parse_qs(urlparse(url).query).get("wa_token")
    if not token:
        raise AssertionError(f"No wa_token found in URL: {url!r}")
    return token[0]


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
    payloads = _capture_whatsapp_payloads(monkeypatch)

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
    assert len(sent) == 0
    assert payloads and payloads[-1]["to"] == user_phone
    cta = _last_cta_payload(payloads)["interactive"]
    assert cta["type"] == "cta_url"
    assert cta["action"]["parameters"]["display_text"] == "View Entry Pass"
    assert "EZZIBOOK ENTRY PASS" in cta["body"]["text"]
    assert "http" not in cta["body"]["text"]
    assert booking["booking_code"] in cta["footer"]["text"]
    pass_url = cta["action"]["parameters"]["url"]
    expected_base = (settings.PUBLIC_BASE_URL or settings.FRONTEND_BASE_URL).rstrip("/")
    assert pass_url.startswith(
        f"{expected_base}/ticket/{booking['booking_code']}?source=whatsapp&wa_token="
    )
    # The pass token is reusable and opens the ENTRY PASS without any session.
    pass_token = _token_from_url(pass_url)
    pass_ticket = client.get(
        f"/bookings/{booking['booking_code']}/ticket",
        params={"wa_token": pass_token},
    )
    assert pass_ticket.status_code == 200, pass_ticket.text
    assert pass_ticket.json()["can_view_entry_pass"] is True
    replay = client.get(
        f"/bookings/{booking['booking_code']}/ticket",
        params={"wa_token": pass_token},
    )
    assert replay.status_code == 200
    assert replay.json()["can_view_entry_pass"] is True


def test_meta_webhook_verification_and_hi_venue_code(client: TestClient, monkeypatch: Any) -> None:
    owner_token = _register(client, "+916666660005", "owner")
    venue = _create_active_venue(client, owner_token, "Webhook Venue")
    # Public booking CTAs only appear while a unit still has an open slot.
    webhook_facility = _create_facility(
        client, owner_token, venue["id"], "Webhook Court", is_paid_booking=True, price_per_slot_paise=50000
    )
    _create_slot(client, owner_token, webhook_facility)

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
    payloads = _capture_whatsapp_payloads(monkeypatch)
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

    assert payloads and payloads[-1]["to"] == sender_phone
    cta = payloads[-1]["interactive"]
    assert cta["type"] == "cta_url"
    assert cta["action"]["name"] == "cta_url"
    assert cta["action"]["parameters"]["display_text"] == "Click Here"
    body_text = cta["body"]["text"]
    assert "Please click the link below" in body_text
    assert venue["name"] in body_text
    assert "http" not in body_text
    assert venue["venue_code"] in cta["footer"]["text"]
    expected_base = (settings.PUBLIC_BASE_URL or settings.FRONTEND_BASE_URL).rstrip("/")
    cta_url = cta["action"]["parameters"]["url"]
    assert cta_url.startswith(
        f"{expected_base}/book/{venue['venue_code']}?source=whatsapp&wa_token="
    )
    wa_token = _extract_wa_token(cta_url)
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
    payloads = _capture_whatsapp_payloads(monkeypatch)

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
    wa_token = _extract_wa_token(_last_cta_url(payloads))

    no_consent = client.post(
        "/auth/whatsapp-session",
        json={"wa_token": wa_token},
    )
    assert no_consent.status_code == 200
    assert no_consent.json()["role"] == "user"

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

    cta = _last_cta_payload(payloads)["interactive"]
    ticket_message = cta["body"]["text"]
    assert payloads[-1]["to"] == customer_phone
    assert "EZZIBOOK ENTRY PASS" in ticket_message
    assert venue["name"] in ticket_message
    assert "http" not in ticket_message
    assert booking_code in cta["footer"]["text"]
    ticket_url = cta["action"]["parameters"]["url"]
    assert f"/ticket/{booking_code}" in ticket_url
    assert "counter" in cta["footer"]["text"]

    # A reusable pass token opens the same pass with zero OTP login.
    pass_token = _token_from_url(ticket_url)
    token_ticket = client.get(
        f"/bookings/{booking_code}/ticket", params={"wa_token": pass_token}
    )
    assert token_ticket.status_code == 200, token_ticket.text
    assert token_ticket.json()["can_view_entry_pass"] is True
    assert token_ticket.json()["venue_name"] == venue["name"]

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


def test_whatsapp_link_is_single_use_after_first_booking(
    client: TestClient, monkeypatch: Any
) -> None:
    """A booked WhatsApp link cannot open a session or create another booking."""
    sent: list[tuple[str, str]] = []
    _capture_whatsapp_text(monkeypatch, sent)
    payloads = _capture_whatsapp_payloads(monkeypatch)

    owner_token = _register(client, "+916666660021", "owner")
    venue = _create_active_venue(client, owner_token, "Single Use Club")
    first_facility_id, _ = _create_paid_facility_with_slot(
        client, owner_token, venue["id"]
    )
    second_facility_id, _ = _create_paid_facility_with_slot(
        client, owner_token, venue["id"]
    )

    customer_phone = "+916666660022"
    _send_hi_webhook(client, customer_phone, f"HI {venue['venue_code']}")
    wa_token = _extract_wa_token(_last_cta_url(payloads))

    session = client.post("/auth/whatsapp-session", json={"wa_token": wa_token})
    assert session.status_code == 200, session.text
    user_headers = {"Authorization": f"Bearer {session.json()['access_token']}"}

    def cart_body(facility_id: int, token: str | None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "venue_slug": venue["venue_code"],
            "customer_name": "WhatsApp Customer",
            "customer_phone": customer_phone,
            "items": [
                {
                    "facility_id": facility_id,
                    "booking_date": SLOT_DATE.isoformat(),
                    "start_time": "09:00",
                    "duration_minutes": 60,
                }
            ],
            "booking_source": "whatsapp",
        }
        if token is not None:
            body["wa_token"] = token
        return body

    first = client.post(
        "/api/v1/public/bookings/cart",
        json=cart_body(first_facility_id, wa_token),
        headers=user_headers,
    )
    assert first.status_code == 201, first.text
    group_code = first.json()["cart_group_code"]

    # Exchanging the link for a read-only session never burns it, so a genuine
    # refresh on the customer's phone still works after booking.
    replay_session = client.post("/auth/whatsapp-session", json={"wa_token": wa_token})
    assert replay_session.status_code == 200, replay_session.text

    # The link can no longer create a second booking, even with a valid session.
    replay_booking = client.post(
        "/api/v1/public/bookings/cart",
        json=cart_body(second_facility_id, wa_token),
        headers=user_headers,
    )
    assert replay_booking.status_code == 401
    assert "already been used" in replay_booking.json()["detail"]

    # The original customer's browser session still opens the ENTRY PASS.
    ticket = client.get(f"/bookings/{group_code}/ticket", headers=user_headers)
    assert ticket.status_code == 200
    assert ticket.json()["venue_name"] == venue["name"]

    # A fresh WhatsApp link still works for the same phone.
    _send_hi_webhook(client, customer_phone, f"HI {venue['venue_code']}")
    fresh_token = _extract_wa_token(_last_cta_url(payloads))
    fresh_session = client.post("/auth/whatsapp-session", json={"wa_token": fresh_token})
    assert fresh_session.status_code == 200


def test_whatsapp_passes_menu_and_my_bookings_zero_login(
    client: TestClient, monkeypatch: Any
) -> None:
    """Passes menu lists up to ten passes and links to a working /my-bookings."""
    payloads = _capture_whatsapp_payloads(monkeypatch)

    owner_token = _register(client, "+916666660031", "owner")
    venue = _create_active_venue(client, owner_token, "Pass List Club")
    facility_id = _create_facility(
        client,
        owner_token,
        venue["id"],
        "Pass Court",
        is_paid_booking=False,
        price_per_slot_paise=0,
    )
    first_slot = _create_slot(client, owner_token, facility_id)
    second = client.post(
        f"/facilities/{facility_id}/slots",
        json={
            "slot_date": SLOT_DATE.isoformat(),
            "start_time": "10:00",
            "end_time": "11:00",
        },
        headers={"Authorization": f"Bearer {owner_token}"},
    )
    assert second.status_code == 201, second.text
    second_slot = int(second.json()["id"])

    customer_phone = "+916666660032"
    user_token = _register(client, customer_phone, "user")
    headers = {"Authorization": f"Bearer {user_token}"}
    codes: list[str] = []
    for slot_id in (first_slot, second_slot):
        booked = client.post(
            "/bookings",
            json={"slot_id": slot_id, "booking_source": "whatsapp"},
            headers=headers,
        )
        assert booked.status_code == 201, booked.text
        codes.append(booked.json()["booking_code"])

    payloads.clear()
    with TestingSessionLocal() as db:
        whatsapp_service._send_passes_menu(db, customer_phone)

    # Exactly one bubble: passes plus a My Bookings row in the same list.
    assert len(payloads) == 1
    list_interactive = payloads[0]["interactive"]
    assert list_interactive["type"] == "list"
    rows = [
        row
        for section in list_interactive["action"]["sections"]
        for row in section["rows"]
    ]
    assert len(rows) == 3
    assert rows[-1]["id"] == "MY_BOOKINGS"
    assert all(len(row["title"]) <= 24 for row in rows)
    assert all(len(row["description"]) <= 72 for row in rows)
    assert "http" not in list_interactive["body"]["text"]

    history_url = whatsapp_service.build_whatsapp_bookings_url(customer_phone)
    expected_base = (settings.PUBLIC_BASE_URL or settings.FRONTEND_BASE_URL).rstrip("/")
    assert history_url.startswith(f"{expected_base}/my-bookings?source=whatsapp&wa_token=")
    token = _token_from_url(history_url)

    page = client.get("/my-bookings", params={"source": "whatsapp", "wa_token": token})
    assert page.status_code == 200, page.text
    assert "My Bookings" in page.text
    assert "app.js?v=46" in page.text

    passes = client.get("/api/v1/public/whatsapp-passes", params={"wa_token": token})
    assert passes.status_code == 200, passes.text
    returned_codes = {item["booking_code"] for item in passes.json()}
    assert set(codes).issubset(returned_codes)

    # A scoped pass token opens that single ticket with no Authorization header.
    scoped = whatsapp_service.build_whatsapp_pass_url(codes[0], customer_phone)
    scoped_token = _token_from_url(scoped)
    ticket = client.get(
        f"/bookings/{codes[0]}/ticket", params={"wa_token": scoped_token}
    )
    assert ticket.status_code == 200, ticket.text
    assert ticket.json()["can_view_entry_pass"] is True
    other = client.get(
        f"/bookings/{codes[1]}/ticket", params={"wa_token": scoped_token}
    )
    assert other.status_code == 200
    assert other.json()["can_view_entry_pass"] is False

