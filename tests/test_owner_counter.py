from typing import Any

from fastapi.testclient import TestClient

from tests.test_passed_slots import _register, _setup_facility

SLOT_DATE = "2026-12-10"


def _create_slot(client: TestClient, token: str, facility_id: int, start: str) -> int:
    response = client.post(
        f"/facilities/{facility_id}/slots",
        json={
            "slot_date": SLOT_DATE,
            "start_time": start,
            "end_time": f"{int(start[:2]) + 1:02d}:{start[3:]}",
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 201
    return int(response.json()["id"])


def test_owner_bookings_sorted_and_counter_filters(client: TestClient) -> None:
    owner = _register(client, "+917000000010", "owner")
    headers = {"Authorization": f"Bearer {owner}"}
    venue_id = 1
    _setup_facility(client, owner)
    paid_facility = client.post(
        f"/venues/{venue_id}/facilities",
        json={
            "name": "Paid Court",
            "sport_or_category": "Badminton",
            "is_paid_booking": True,
            "price_per_slot_paise": 40000,
            "payment_mode": "BOTH",
        },
        headers=headers,
    ).json()["id"]
    free_facility = client.post(
        f"/venues/{venue_id}/facilities",
        json={
            "name": "Free Court",
            "sport_or_category": "Tennis",
            "is_paid_booking": False,
        },
        headers=headers,
    ).json()["id"]

    late_slot = _create_slot(client, owner, paid_facility, "15:00")
    early_slot = _create_slot(client, owner, free_facility, "09:00")

    customer_one = _register(client, "+917000000011", "user")
    customer_two = _register(client, "+917000000012", "user")
    early = client.post(
        "/bookings",
        json={"slot_id": early_slot},
        headers={"Authorization": f"Bearer {customer_one}"},
    ).json()
    late = client.post(
        "/bookings",
        json={"slot_id": late_slot, "payment_method": "PAY_AT_VENUE"},
        headers={"Authorization": f"Bearer {customer_two}"},
    ).json()
    assert early["status"] == "confirmed"
    assert late["status"] == "confirmed"

    all_response = client.get(
        "/api/v1/owner/bookings",
        params={"date_filter": "upcoming", "limit": 50},
        headers=headers,
    )
    assert all_response.status_code == 200
    items: list[dict[str, Any]] = all_response.json()["items"]
    assert [item["booking_code"] for item in items] == [early["booking_code"], late["booking_code"]]

    by_facility: list[dict[str, Any]] = client.get(
        "/api/v1/owner/bookings",
        params={"date_filter": "all", "facility_id": free_facility, "limit": 50},
        headers=headers,
    ).json()["items"]
    assert [item["booking_code"] for item in by_facility] == [early["booking_code"]]

    due: list[dict[str, Any]] = client.get(
        "/api/v1/owner/bookings",
        params={"date_filter": "all", "status_filter": "pay_at_venue_due", "limit": 50},
        headers=headers,
    ).json()["items"]
    assert [item["booking_code"] for item in due] == [late["booking_code"]]

    checked_in = client.post(
        f"/api/v1/owner/bookings/{late['id']}/check-in", headers=headers
    )
    assert checked_in.status_code == 200
    checked: list[dict[str, Any]] = client.get(
        "/api/v1/owner/bookings",
        params={"date_filter": "all", "status_filter": "checked_in", "limit": 50},
        headers=headers,
    ).json()["items"]
    assert [item["booking_code"] for item in checked] == [late["booking_code"]]

    pending: list[dict[str, Any]] = client.get(
        "/api/v1/owner/bookings",
        params={"date_filter": "all", "status_filter": "pending_checkin", "limit": 50},
        headers=headers,
    ).json()["items"]
    assert [item["booking_code"] for item in pending] == [early["booking_code"]]


def test_owner_html_has_counter_filters_and_group_headers(client: TestClient) -> None:
    html = client.get("/owner").text
    for marker in (
        'id="booking-facility"',
        'data-status-filter="pending_checkin"',
        'data-status-filter="checked_in"',
        'data-status-filter="pay_at_venue_due"',
        "renderBookingGroups",
        " · '",
    ):
        assert marker in html
