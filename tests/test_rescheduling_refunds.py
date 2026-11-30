from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from tests.test_passed_slots import _register

IST = ZoneInfo("Asia/Kolkata")
FUTURE_DATE = "2026-12-10"


def _setup_venue(client: TestClient, token: str, *, contact_phone: str = "+919999888877") -> dict[str, Any]:
    venue = client.post(
        "/venues",
        json={"name": "Reschedule Venue", "address": "Main Road", "city": "Pune", "contact_phone": contact_phone},
        headers={"Authorization": f"Bearer {token}"},
    ).json()
    order = client.post(
        f"/venues/{venue['id']}/pay-registration",
        headers={"Authorization": f"Bearer {token}"},
    ).json()
    client.post(f"/payments/mock-confirm/{order['gateway_order_id']}")
    return dict(venue)


def _add_facility(client: TestClient, token: str, venue_id: int, price: int) -> int:
    response = client.post(
        f"/venues/{venue_id}/facilities",
        json={
            "name": f" Facility {price} ",
            "sport_or_category": "Badminton",
            "is_paid_booking": True,
            "price_per_slot_paise": price,
            "payment_mode": "BOTH",
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 201
    return int(response.json()["id"])


def _add_slot(
    client: TestClient, token: str, facility_id: int, start: str, end: str, slot_date: str = FUTURE_DATE
) -> int:
    response = client.post(
        f"/facilities/{facility_id}/slots",
        json={"slot_date": slot_date, "start_time": start, "end_time": end},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 201
    return int(response.json()["id"])


def _paid_booking(client: TestClient, owner_token: str, customer_token: str, slot_id: int) -> str:
    booking = client.post(
        "/bookings",
        json={"slot_id": slot_id, "booking_source": "web"},
        headers={"Authorization": f"Bearer {customer_token}"},
    )
    assert booking.status_code == 201
    order_id = booking.json()["gateway_order_id"]
    client.post(f"/payments/mock-confirm/{order_id}")
    return str(booking.json()["booking_code"])


def _owner_booking_id(client: TestClient, owner_token: str, code: str) -> int:
    rows = client.get(
        "/api/v1/owner/bookings?date_filter=all&status=all&payment=all",
        headers={"Authorization": f"Bearer {owner_token}"},
    )
    assert rows.status_code == 200
    for item in rows.json()["items"]:
        if item["booking_code"] == code:
            return int(item["id"])
    raise AssertionError(f"booking {code} not found for owner")


def test_customer_cancel_creates_refund_and_dispute(client: TestClient) -> None:
    owner = _register(client, "+917000000041", "owner")
    customer = _register(client, "+917000000042", "user")
    owner_headers = {"Authorization": f"Bearer {owner}"}
    customer_headers = {"Authorization": f"Bearer {customer}"}
    venue = _setup_venue(client, owner)
    facility = _add_facility(client, owner, venue["id"], 10000)
    slot = _add_slot(client, owner, facility, "09:00", "10:00")
    code = _paid_booking(client, owner, customer, slot)

    cancelled = client.post(
        f"/bookings/{code}/cancel",
        headers=customer_headers,
        json={"reason": "Plans changed", "customer_refund_upi": "customer@upi"},
    )
    assert cancelled.status_code == 200
    body = cancelled.json()
    assert body["status"] == "CANCELLED"
    assert body["refund_amount_paise"] == 10000
    assert body["refund_dispute_id"] is not None

    ticket = client.get(f"/bookings/{code}/ticket", headers=customer_headers)
    assert ticket.status_code == 200
    ticket_body = ticket.json()
    assert ticket_body["refund_status"] in {"REFUND_DUE", "PARTIAL_REFUND_DUE"}
    assert ticket_body["customer_refund_upi"] == "customer@upi"
    assert ticket_body["venue_support_phone"]

    dispute = client.post(
        f"/api/v1/public/bookings/{code}/raise-refund-dispute",
        headers=customer_headers,
        json={"note": "Refund not received yet"},
    )
    assert dispute.status_code == 200
    assert dispute.json()["status"] == "DISPUTED"

    mine = client.get("/refund-disputes/mine", headers=customer_headers)
    assert len(mine.json()) >= 1

    owner_disputes = client.get("/api/v1/owner/refund-disputes", headers=owner_headers)
    assert len(owner_disputes.json()) >= 1
    dispute_id = owner_disputes.json()[0]["id"]
    resolved = client.post(
        f"/api/v1/owner/refund-disputes/{dispute_id}/resolve",
        headers=owner_headers,
        json={"resolution_note": "Refund initiated"},
    )
    assert resolved.status_code == 200
    assert resolved.json()["status"] == "RESOLVED"


def test_reschedule_same_price_keeps_booking_confirmed(client: TestClient) -> None:
    owner = _register(client, "+917000000043", "owner")
    customer = _register(client, "+917000000044", "user")
    venue = _setup_venue(client, owner)
    facility = _add_facility(client, owner, venue["id"], 10000)
    old_slot = _add_slot(client, owner, facility, "09:00", "10:00")
    new_slot = _add_slot(client, owner, facility, "11:00", "12:00")
    code = _paid_booking(client, owner, customer, old_slot)

    response = client.post(
        f"/bookings/{code}/reschedule",
        headers={"Authorization": f"Bearer {customer}"},
        json={"slot_id": new_slot},
    )
    assert response.status_code == 200
    assert response.json()["topup_amount_paise"] == 0
    assert response.json()["refund_amount_paise"] == 0
    assert response.json()["status"] == "confirmed"
    assert response.json()["slot_id"] == new_slot

    slots = client.get(f"/facilities/{facility}/slots", params={"slot_date": FUTURE_DATE}).json()
    by_id = {slot["id"]: slot for slot in slots}
    assert by_id[old_slot]["status"] == "available"
    assert by_id[new_slot]["status"] == "booked"


def test_reschedule_higher_price_requires_top_up(client: TestClient) -> None:
    owner = _register(client, "+917000000045", "owner")
    customer = _register(client, "+917000000046", "user")
    venue = _setup_venue(client, owner)
    cheap = _add_facility(client, owner, venue["id"], 10000)
    premium = _add_facility(client, owner, venue["id"], 15000)
    old_slot = _add_slot(client, owner, cheap, "09:00", "10:00")
    new_slot = _add_slot(client, owner, premium, "11:00", "12:00")
    code = _paid_booking(client, owner, customer, old_slot)

    response = client.post(
        f"/bookings/{code}/reschedule",
        headers={"Authorization": f"Bearer {customer}"},
        json={"slot_id": new_slot},
    )
    assert response.status_code == 200
    assert response.json()["topup_amount_paise"] == 5000
    assert response.json()["status"] == "pending_payment"
    order_id = response.json()["topup_gateway_order_id"]
    assert order_id

    client.post(f"/payments/mock-confirm/{order_id}")
    mine = client.get(
        "/bookings/me", headers={"Authorization": f"Bearer {customer}"}
    ).json()
    booking = next(item for item in mine if item["booking_code"] == code)
    assert booking["amount_paise"] == 15000
    assert booking["status"] == "confirmed"
    assert booking["payment_status"] == "PAID"


def test_reschedule_lower_price_creates_refund(client: TestClient) -> None:
    owner = _register(client, "+917000000047", "owner")
    customer = _register(client, "+917000000048", "user")
    venue = _setup_venue(client, owner)
    premium = _add_facility(client, owner, venue["id"], 15000)
    cheap = _add_facility(client, owner, venue["id"], 10000)
    old_slot = _add_slot(client, owner, premium, "09:00", "10:00")
    new_slot = _add_slot(client, owner, cheap, "11:00", "12:00")
    code = _paid_booking(client, owner, customer, old_slot)

    response = client.post(
        f"/bookings/{code}/reschedule",
        headers={"Authorization": f"Bearer {customer}"},
        json={"slot_id": new_slot},
    )
    assert response.status_code == 200
    assert response.json()["refund_amount_paise"] == 5000
    assert response.json()["refund_dispute_id"] is not None
    assert response.json()["amount_paise"] == 10000
    assert response.json()["status"] == "confirmed"


def test_customer_pages_expose_manage_controls(client: TestClient) -> None:
    book_html = client.get("/book/VN1000").text
    assert "data-reschedule-code" in book_html
    assert "data-cancel-code" in book_html
    assert "data-dispute-code" in book_html

    ticket_html = client.get("/ticket/BK00000").text
    assert 'id="ticket-reschedule"' in ticket_html
    assert 'id="ticket-cancel"' in ticket_html
    assert 'id="ticket-dispute"' in ticket_html


def test_mark_refunded_requires_reference_and_hides_support_after_refund(client: TestClient) -> None:
    owner = _register(client, "+917000000051", "owner")
    customer = _register(client, "+917000000052", "user")
    owner_headers = {"Authorization": f"Bearer {owner}"}
    customer_headers = {"Authorization": f"Bearer {customer}"}
    venue = _setup_venue(client, owner, contact_phone="+919876543210")
    facility = _add_facility(client, owner, venue["id"], 10000)
    slot = _add_slot(client, owner, facility, "09:00", "10:00")
    code = _paid_booking(client, owner, customer, slot)

    cancelled = client.post(
        f"/bookings/{code}/cancel",
        headers=customer_headers,
        json={"reason": "Need refund", "customer_refund_upi": "refund@upi"},
    )
    assert cancelled.status_code == 200
    booking_id = _owner_booking_id(client, owner, code)

    missing_ref = client.post(
        f"/api/v1/owner/bookings/{booking_id}/mark-refunded",
        headers=owner_headers,
        json={},
    )
    assert missing_ref.status_code == 422

    bad_ref = client.post(
        f"/api/v1/owner/bookings/{booking_id}/mark-refunded",
        headers=owner_headers,
        json={"refund_reference": "bad"},
    )
    assert bad_ref.status_code == 400

    marked = client.post(
        f"/api/v1/owner/bookings/{booking_id}/mark-refunded",
        headers=owner_headers,
        json={"refund_reference": "UTR123456789"},
    )
    assert marked.status_code == 200
    assert marked.json()["payment_status"] == "REFUNDED"
    assert marked.json()["refund_reference"] == "UTR123456789"

    ticket = client.get(f"/bookings/{code}/ticket", headers=customer_headers)
    assert ticket.status_code == 200
    body = ticket.json()
    assert body["refund_status"] == "REFUNDED"
    assert body["venue_support_phone"] is None
    assert body["venue_contact_phone"] is None


def test_ticket_support_phone_visible_only_for_refund_due_or_disputed(client: TestClient) -> None:
    owner = _register(client, "+917000000053", "owner")
    customer = _register(client, "+917000000054", "user")
    owner_headers = {"Authorization": f"Bearer {owner}"}
    customer_headers = {"Authorization": f"Bearer {customer}"}
    venue = _setup_venue(client, owner, contact_phone="+919812345678")
    facility = _add_facility(client, owner, venue["id"], 10000)

    paid_slot = _add_slot(client, owner, facility, "09:00", "10:00")
    paid_code = _paid_booking(client, owner, customer, paid_slot)
    paid_ticket = client.get(f"/bookings/{paid_code}/ticket", headers=customer_headers)
    assert paid_ticket.status_code == 200
    assert paid_ticket.json()["venue_support_phone"] is None

    due_slot = _add_slot(client, owner, facility, "10:00", "11:00")
    due_code = _paid_booking(client, owner, customer, due_slot)
    client.post(f"/bookings/{due_code}/cancel", headers=customer_headers, json={"reason": "Cancel"})
    due_ticket = client.get(f"/bookings/{due_code}/ticket", headers=customer_headers)
    assert due_ticket.status_code == 200
    assert due_ticket.json()["venue_support_phone"]

    dispute = client.post(
        f"/api/v1/public/bookings/{due_code}/raise-refund-dispute",
        headers=customer_headers,
        json={"note": "Still waiting"},
    )
    assert dispute.status_code == 200
    disputed_ticket = client.get(f"/bookings/{due_code}/ticket", headers=customer_headers)
    assert disputed_ticket.status_code == 200
    assert disputed_ticket.json()["refund_status"] == "REFUND_DISPUTED"
    assert disputed_ticket.json()["venue_support_phone"]


def test_customer_can_dispute_after_refunded(client: TestClient) -> None:
    owner = _register(client, "+917000000055", "owner")
    customer = _register(client, "+917000000056", "user")
    owner_headers = {"Authorization": f"Bearer {owner}"}
    customer_headers = {"Authorization": f"Bearer {customer}"}
    venue = _setup_venue(client, owner, contact_phone="+919800001111")
    facility = _add_facility(client, owner, venue["id"], 10000)
    slot = _add_slot(client, owner, facility, "09:00", "10:00")
    code = _paid_booking(client, owner, customer, slot)
    client.post(f"/bookings/{code}/cancel", headers=customer_headers, json={"reason": "Cancel"})
    booking_id = _owner_booking_id(client, owner, code)
    marked = client.post(
        f"/api/v1/owner/bookings/{booking_id}/mark-refunded",
        headers=owner_headers,
        json={"refund_reference": "UTR999999999"},
    )
    assert marked.status_code == 200

    dispute = client.post(
        f"/api/v1/public/bookings/{code}/raise-refund-dispute",
        headers=customer_headers,
        json={"note": "Refund not received in account"},
    )
    assert dispute.status_code == 200
    assert dispute.json()["status"] == "DISPUTED"

    ticket = client.get(f"/bookings/{code}/ticket", headers=customer_headers)
    assert ticket.status_code == 200
    body = ticket.json()
    assert body["refund_status"] == "REFUND_DISPUTED"
    assert body["venue_support_phone"]


def test_cancel_inside_two_hour_cutoff_is_rejected(client: TestClient) -> None:
    owner = _register(client, "+917000000049", "owner")
    customer = _register(client, "+917000000050", "user")
    venue = _setup_venue(client, owner)
    facility = _add_facility(client, owner, venue["id"], 10000)
    soon = datetime.now(IST) + timedelta(hours=1)
    slot = _add_slot(
        client,
        owner,
        facility,
        soon.strftime("%H:%M"),
        (soon + timedelta(hours=1)).strftime("%H:%M"),
        slot_date=soon.date().isoformat(),
    )
    code = _paid_booking(client, owner, customer, slot)

    response = client.post(
        f"/bookings/{code}/cancel",
        headers={"Authorization": f"Bearer {customer}"},
        json={"reason": "Too late"},
    )
    assert response.status_code == 409
    assert "2 hours" in response.json()["detail"]
