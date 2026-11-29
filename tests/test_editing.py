from typing import Any

from fastapi.testclient import TestClient

from tests.test_passed_slots import _register


def _create_venue(client: TestClient, token: str) -> dict[str, Any]:
    response = client.post(
        "/venues",
        json={"name": "Edit Venue", "address": "Main Road", "city": "Pune"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 201
    return dict(response.json())


def test_owner_can_edit_profile_name(client: TestClient) -> None:
    token = _register(client, "+917000000031", "owner")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.patch("/auth/me", headers=headers, json={"full_name": "  Riya Sharma  "})
    assert response.status_code == 200
    assert response.json()["full_name"] == "Riya Sharma"

    me = client.get("/auth/me", headers=headers)
    assert me.json()["full_name"] == "Riya Sharma"


def test_contact_phone_requires_otp_and_has_15_day_cooldown(client: TestClient) -> None:
    token = _register(client, "+917000000032", "owner")
    headers = {"Authorization": f"Bearer {token}"}
    venue = _create_venue(client, token)
    venue_id = venue["id"]
    new_phone = "+917000000033"

    missing_otp = client.patch(
        f"/venues/{venue_id}", headers=headers, json={"contact_phone": new_phone}
    )
    assert missing_otp.status_code == 400

    otp_request = client.post(
        f"/venues/{venue_id}/contact-otp", headers=headers, json={"phone": new_phone}
    )
    assert otp_request.status_code == 200
    otp = str(otp_request.json()["otp"])

    wrong_otp = client.patch(
        f"/venues/{venue_id}",
        headers=headers,
        json={"contact_phone": new_phone, "contact_phone_otp": "000000"},
    )
    assert wrong_otp.status_code == 400

    updated = client.patch(
        f"/venues/{venue_id}",
        headers=headers,
        json={"contact_phone": new_phone, "contact_phone_otp": otp},
    )
    assert updated.status_code == 200
    assert updated.json()["contact_phone"] == new_phone
    assert updated.json()["contact_phone_updated_at"] is not None

    blocked_otp = client.post(
        f"/venues/{venue_id}/contact-otp", headers=headers, json={"phone": "+917000000034"}
    )
    assert blocked_otp.status_code == 409

    blocked_update = client.patch(
        f"/venues/{venue_id}",
        headers=headers,
        json={"contact_phone": "+917000000034", "contact_phone_otp": "111111"},
    )
    assert blocked_update.status_code == 409


def test_owner_dashboard_has_mobile_edit_modals(client: TestClient) -> None:
    html = client.get("/owner").text
    assert 'id="venue-edit-modal"' in html
    assert 'id="venue-edit-gps"' in html
    assert 'id="facility-edit-modal"' in html
    assert "prompt('Venue name'" not in html
    assert "prompt('Facility name'" not in html


def test_booking_pages_expose_profile_and_reschedule_helpers(client: TestClient) -> None:
    book_html = client.get("/book/VN1000").text
    assert 'id="edit-name-btn"' in book_html
    assert "Edit Name" in book_html

    app_js = client.get("/static/app.js").text
    assert "openEditNameModal" in app_js
    assert "openRescheduleModal" in app_js
