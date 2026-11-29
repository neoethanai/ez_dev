from typing import Any

from fastapi.testclient import TestClient

from tests.test_passed_slots import _register, _setup_facility

SLOT_DATE = "2026-12-10"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_slot(client: TestClient, token: str, facility_id: int, start: str) -> int:
    response = client.post(
        f"/facilities/{facility_id}/slots",
        json={
            "slot_date": SLOT_DATE,
            "start_time": start,
            "end_time": "23:59",
        },
        headers=_auth(token),
    )
    assert response.status_code == 201
    return int(response.json()["id"])


def _login_existing(client: TestClient, phone: str) -> str:
    otp = client.post(
        "/auth/otp/request", json={"phone": phone, "role": "user"}
    ).json()["otp"]
    response = client.post("/auth/otp/verify", json={"phone": phone, "code": otp})
    assert response.status_code == 200
    assert response.json()["role"] == "staff"
    return str(response.json()["access_token"])


def test_active_staff_can_run_counter_for_assigned_venue_only(client: TestClient) -> None:
    owner = _register(client, "+917000000030", "owner")
    facility_id = _setup_facility(client, owner)
    slot_id = _create_slot(client, owner, facility_id, "09:00")
    customer = _register(client, "+917000000031", "user")
    booking = client.post(
        "/bookings",
        json={"slot_id": slot_id, "payment_method": "PAY_AT_VENUE"},
        headers=_auth(customer),
    ).json()

    add = client.post(
        "/api/v1/owner/venues/1/staff",
        json={"staff_name": "Reception", "staff_phone": "+917000000032"},
        headers=_auth(owner),
    )
    assert add.status_code == 201
    staff_id = add.json()["id"]
    staff = _login_existing(client, "+917000000032")

    listings: list[dict[str, Any]] = client.get(
        "/api/v1/owner/bookings", params={"date_filter": "all", "limit": 50}, headers=_auth(staff)
    ).json()["items"]
    assert [item["booking_code"] for item in listings] == [booking["booking_code"]]

    facilities: list[dict[str, Any]] = client.get(
        "/api/v1/owner/counter/facilities", headers=_auth(staff)
    ).json()
    assert [item["id"] for item in facilities] == [facility_id]

    checked_in = client.post(
        f"/api/v1/owner/bookings/{booking['id']}/check-in", headers=_auth(staff)
    )
    assert checked_in.status_code == 200
    assert checked_in.json()["checked_in_at"] is not None

    # A second venue's bookings stay outside the staff member's scope.
    second_venue = client.post(
        "/venues",
        json={"name": "Second Venue", "address": "Other Road", "city": "Mumbai"},
        headers=_auth(owner),
    ).json()
    order = client.post(
        f"/venues/{second_venue['id']}/pay-registration", headers=_auth(owner)
    ).json()
    client.post(f"/payments/mock-confirm/{order['gateway_order_id']}")
    second_facility = client.post(
        f"/venues/{second_venue['id']}/facilities",
        json={
            "name": "Other Court",
            "sport_or_category": "Tennis",
            "is_paid_booking": False,
        },
        headers=_auth(owner),
    ).json()["id"]
    second_slot = _create_slot(client, owner, second_facility, "10:00")
    other_booking = client.post(
        "/bookings", json={"slot_id": second_slot}, headers=_auth(customer)
    ).json()
    scoped: list[dict[str, Any]] = client.get(
        "/api/v1/owner/bookings", params={"date_filter": "all", "limit": 50}, headers=_auth(staff)
    ).json()["items"]
    assert other_booking["booking_code"] not in [item["booking_code"] for item in scoped]

    for method, path, kwargs in (
        ("GET", "/venues/mine", {}),
        ("PATCH", "/venues/1", {"json": {"name": "Hacked"}}),
        ("POST", "/api/v1/owner/venues/1/staff", {"json": {"staff_name": "X", "staff_phone": "+917000000033"}}),
    ):
        denied = client.request(method, path, headers=_auth(staff), **kwargs)
        assert denied.status_code == 403

    removed = client.delete(
        f"/api/v1/owner/venues/1/staff/{staff_id}", headers=_auth(owner)
    )
    assert removed.status_code == 200
    after_removal = client.get("/api/v1/owner/bookings", headers=_auth(staff))
    assert after_removal.status_code == 403


def test_owner_html_exposes_staff_counter_controls(client: TestClient) -> None:
    html = client.get("/owner").text
    assert "requireCounterUser" in html
    assert "Staff Counter" in html
    assert "data-add-staff" in html
    assert "data-remove-staff" in html
    assert "/api/v1/owner/counter/facilities" in html


def test_existing_owner_phone_keeps_role_and_gains_counter_access(client: TestClient) -> None:
    owner_a_phone = "+917000000040"
    owner_a = _register(client, owner_a_phone, "owner")
    facility_a = _setup_facility(client, owner_a)

    owner_b_phone = "+917000000041"
    owner_b = _register(client, owner_b_phone, "owner")
    facility_b = _setup_facility(client, owner_b)

    venues_a: list[dict[str, Any]] = client.get("/venues/mine", headers=_auth(owner_a)).json()
    venues_b: list[dict[str, Any]] = client.get("/venues/mine", headers=_auth(owner_b)).json()
    assert len(venues_a) == 1 and len(venues_b) == 1
    venue_a_id = venues_a[0]["id"]
    venue_b_id = venues_b[0]["id"]

    # The venue owner already has full access; linking them as staff is pointless.
    denied = client.post(
        f"/api/v1/owner/venues/{venue_a_id}/staff",
        json={"staff_name": "Owner", "staff_phone": owner_a_phone},
        headers=_auth(owner_a),
    )
    assert denied.status_code == 400
    assert denied.json()["detail"] == "Venue owner already has full access to this venue"

    # Another owner may be linked as counter staff without losing their role.
    linked = client.post(
        f"/api/v1/owner/venues/{venue_b_id}/staff",
        json={"staff_name": "Owner A", "staff_phone": owner_a_phone},
        headers=_auth(owner_b),
    )
    assert linked.status_code == 201

    me = client.get("/auth/me", headers=_auth(owner_a))
    assert me.status_code == 200
    assert me.json()["role"] == "owner"

    mine: list[dict[str, Any]] = client.get("/venues/mine", headers=_auth(owner_a)).json()
    assert [venue["id"] for venue in mine] == [venue_a_id]

    counter_facilities: list[dict[str, Any]] = client.get(
        "/api/v1/owner/counter/facilities", headers=_auth(owner_a)
    ).json()
    assert facility_a in [item["id"] for item in counter_facilities]
    assert facility_b in [item["id"] for item in counter_facilities]

    # A booking at the second venue is reachable through the owner's counter scope.
    slot_id = _create_slot(client, owner_b, facility_b, "09:00")
    customer = _register(client, "+917000000042", "user")
    booking = client.post(
        "/bookings",
        json={"slot_id": slot_id, "payment_method": "PAY_AT_VENUE"},
        headers=_auth(customer),
    ).json()
    visible: list[dict[str, Any]] = client.get(
        "/api/v1/owner/bookings",
        params={"date_filter": "all", "limit": 50},
        headers=_auth(owner_a),
    ).json()["items"]
    assert booking["booking_code"] in [item["booking_code"] for item in visible]
