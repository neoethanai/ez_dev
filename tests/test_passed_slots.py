from datetime import date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app.services import slot_service

IST = ZoneInfo("Asia/Kolkata")


def _register(client: TestClient, phone: str, role: str) -> str:
    otp = client.post("/auth/otp/request", json={"phone": phone, "role": role}).json()["otp"]
    response = client.post("/auth/otp/verify", json={"phone": phone, "code": otp})
    assert response.status_code == 200
    return str(response.json()["access_token"])


def _setup_facility(client: TestClient, token: str) -> int:
    headers = {"Authorization": f"Bearer {token}"}
    venue = client.post(
        "/venues",
        json={"name": "Passed Slot Venue", "address": "Main Road", "city": "Pune"},
        headers=headers,
    ).json()
    order = client.post(
        f"/venues/{venue['id']}/pay-registration", headers=headers
    ).json()
    client.post(f"/payments/mock-confirm/{order['gateway_order_id']}")
    facility = client.post(
        f"/venues/{venue['id']}/facilities",
        json={
            "name": "Court",
            "sport_or_category": "Badminton",
            "is_paid_booking": False,
        },
        headers=headers,
    )
    assert facility.status_code == 201
    return int(facility.json()["id"])


def test_slot_is_passed_helper_uses_ist_today() -> None:
    now = datetime(2026, 11, 24, 9, 30, tzinfo=IST)
    assert slot_service.slot_is_passed(date(2026, 11, 24), time(9, 30), now) is True
    assert slot_service.slot_is_passed(date(2026, 11, 24), time(9, 31), now) is False
    assert slot_service.slot_is_passed(date(2026, 11, 23), time(1, 0), now) is False


def test_today_slots_report_passed_state(client: TestClient) -> None:
    token = _register(client, "+917000000001", "owner")
    facility_id = _setup_facility(client, token)
    headers = {"Authorization": f"Bearer {token}"}
    today_ist = datetime.now(IST).date().isoformat()
    for start, end in (("00:00", "00:30"), ("23:30", "23:59")):
        response = client.post(
            f"/facilities/{facility_id}/slots",
            json={"slot_date": today_ist, "start_time": start, "end_time": end},
            headers=headers,
        )
        assert response.status_code == 201

    slots: list[dict[str, Any]] = client.get(
        f"/facilities/{facility_id}/slots", params={"slot_date": today_ist}
    ).json()
    by_start = {slot["start_time"]: slot for slot in slots}
    assert by_start["00:00:00"]["is_passed"] is True
    assert by_start["23:30:00"]["is_passed"] is False


def test_booking_page_hides_passed_slots_by_default(client: TestClient) -> None:
    html = client.get("/book/VN1000").text
    assert 'id="show-passed-slots"' in html
    assert "Show passed slots" in html
    assert "slot.is_passed" in html
    assert "Passed" in html
