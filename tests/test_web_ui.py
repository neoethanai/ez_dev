from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient


def _register(client: TestClient, phone: str, role: str) -> str:
    otp_response = client.post("/auth/otp/request", json={"phone": phone, "role": role})
    assert otp_response.status_code == 200
    verify_response = client.post(
        "/auth/otp/verify",
        json={"phone": phone, "code": otp_response.json()["otp"]},
    )
    assert verify_response.status_code == 200
    return str(verify_response.json()["access_token"])


def _create_active_venue(client: TestClient, token: str, name: str) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}"}
    venue_response = client.post(
        "/venues",
        json={"name": name, "address": "10 Web Road", "city": "Pune"},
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


def test_web_pages_are_served_as_html(client: TestClient) -> None:
    expected = [
        ("/", "EzziBook"),
        ("/owner", "Owner Dashboard"),
        ("/admin", "Admin Console"),
        ("/book/TEST01", "Book a Slot"),
        ("/ticket/BK12345", "Digital Entry Pass"),
    ]
    for path, marker in expected:
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert marker in response.text


def test_static_javascript_is_served(client: TestClient) -> None:
    response = client.get("/static/app.js")
    assert response.status_code == 200
    assert "openAuthModal" in response.text


def test_customer_pass_and_bookings_ui_use_entry_pass(client: TestClient) -> None:
    book_page = client.get("/book/TEST01").text
    ticket_page = client.get("/ticket/BK12345").text

    assert "METRO PASS" not in book_page
    assert "METRO PASS" not in ticket_page
    assert "ENTRY PASS" in book_page
    assert "ENTRY PASS" in ticket_page

    assert 'id="delete-account"' not in book_page
    assert 'id="drawer-delete"' not in book_page
    assert "Privacy &amp; Account" in book_page
    assert 'id="bookings-load-more"' in book_page
    assert "Load more" in book_page
    assert "Upcoming" in book_page
    assert "Past" in book_page
    assert "View Pass" in book_page


def test_booking_page_uses_duration_stepper_and_court_dropdown(client: TestClient) -> None:
    page = client.get("/book/TEST01").text

    assert 'id="duration-minus"' in page
    assert 'id="duration-plus"' in page
    assert 'id="duration-label"' in page
    assert "data-duration=" not in page
    assert 'id="court-trigger"' in page
    assert 'id="court-options"' in page
    assert "No slots available for your time" in page


def test_booking_page_whatsapp_token_flow_and_ui_fixes(client: TestClient) -> None:
    page = client.get("/book/TEST01").text

    # wa_token confirm should not force-login when a WhatsApp token is present;
    # it must attempt exchange/await and only open login when no token+no session.
    assert "ensureWhatsAppSession()" in page
    assert "if (waToken || waExchangePromise)" in page
    assert "if (!EZB.session().token)" in page
    assert "if (waToken) {" in page
    assert "wa_token: waToken || undefined" in page
    assert "verifying your WhatsApp link" in page.lower()

    # corrupted cart icon replaced with reliable SVG (no ?? placeholder)
    assert "Cart Is Empty" in page
    assert ">??<" not in page
    assert '<circle cx="9" cy="20" r="1.5"></circle>' in page

    # About card dedupes a leading "About the Venue" line from description
    assert "normalized === 'about the venue'" in page


def test_venues_mine_requires_owner_and_returns_owned_venues(client: TestClient) -> None:
    token = _register(client, "+917777770001", "owner")
    venue = _create_active_venue(client, token, "UI Owner Venue")
    headers = {"Authorization": f"Bearer {token}"}

    anonymous = client.get("/venues/mine")
    assert anonymous.status_code == 401

    user_token = _register(client, "+917777770003", "user")
    forbidden = client.get("/venues/mine", headers={"Authorization": f"Bearer {user_token}"})
    assert forbidden.status_code == 403

    response = client.get("/venues/mine", headers=headers)
    assert response.status_code == 200
    venues = response.json()
    assert venue["venue_code"] in [item["venue_code"] for item in venues]
    required_keys = {"id", "name", "venue_code", "address", "city", "is_paid_active"}
    assert all(required_keys.issubset(item) for item in venues)


def test_public_venue_code_returns_active_venue_and_active_facilities(client: TestClient) -> None:
    token = _register(client, "+917777770002", "owner")
    venue = _create_active_venue(client, token, "UI WhatsApp Venue")
    headers = {"Authorization": f"Bearer {token}"}

    active_response = client.post(
        f"/venues/{venue['id']}/facilities",
        json={
            "name": "Active Court",
            "sport_or_category": "Badminton",
            "is_paid_booking": False,
            "price_per_slot_paise": 0,
            "slot_duration_minutes": 60,
        },
        headers=headers,
    )
    assert active_response.status_code == 201
    active_facility_id = active_response.json()["id"]
    # Only units with an upcoming open slot are exposed publicly.
    slot_date = datetime.now(ZoneInfo("Asia/Kolkata")).date() + timedelta(days=1)
    slot_response = client.post(
        f"/facilities/{active_facility_id}/slots",
        json={
            "slot_date": slot_date.isoformat(),
            "start_time": "09:00",
            "end_time": "10:00",
        },
        headers=headers,
    )
    assert slot_response.status_code == 201, slot_response.text

    inactive_response = client.post(
        f"/venues/{venue['id']}/facilities",
        json={
            "name": "Hidden Court",
            "sport_or_category": "Badminton",
            "is_paid_booking": False,
            "price_per_slot_paise": 0,
            "slot_duration_minutes": 60,
        },
        headers=headers,
    )
    assert inactive_response.status_code == 201
    update_response = client.patch(
        f"/venues/{venue['id']}/facilities/{inactive_response.json()['id']}",
        json={"is_active": False},
        headers=headers,
    )
    assert update_response.status_code == 200

    response = client.get(f"/venues/code/{venue['venue_code']}")
    assert response.status_code == 200
    data = response.json()
    assert data["id"] == venue["id"]
    assert data["venue_code"] == venue["venue_code"]
    assert data["is_paid_active"] is True
    assert [facility["id"] for facility in data["facilities"]] == [active_facility_id]

    lowercase = client.get(f"/venues/code/{venue['venue_code'].lower()}")
    assert lowercase.status_code == 200
    assert lowercase.json()["id"] == venue["id"]

    assert client.get("/venues/code/VNXXXX").status_code == 404

    unpaid_response = client.post(
        "/venues",
        json={"name": "Unpaid Venue", "address": "9 Off Road", "city": "Pune"},
        headers=headers,
    )
    assert unpaid_response.status_code == 201
    unpaid_code = unpaid_response.json()["venue_code"]
    assert client.get(f"/venues/code/{unpaid_code}").status_code == 404
