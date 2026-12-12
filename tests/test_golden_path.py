"""End-to-end golden path for owner onboarding, bookings, desk and billing.

The suite talks to the real FastAPI app through the shared ``client`` fixture
(real routers, services and PostgreSQL test database) instead of mocking the
business layer.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

IST = ZoneInfo("Asia/Kolkata")
OWNER_PHONE = "+917000000101"
CUSTOMER_PHONE = "+917000000102"
MAHARASHTRA_GSTIN = "27AAAAA0000A1Z5"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _register(client: TestClient, phone: str, role: str) -> str:
    otp_response = client.post("/auth/otp/request", json={"phone": phone, "role": role})
    assert otp_response.status_code == 200, otp_response.text
    otp = otp_response.json().get("otp")
    assert otp, "dev OTP should be returned by the API in dev mode"
    verified = client.post("/auth/otp/verify", json={"phone": phone, "code": otp})
    assert verified.status_code == 200, verified.text
    return str(verified.json()["access_token"])


def _create_venue(client: TestClient, token: str) -> dict[str, Any]:
    response = client.post(
        "/venues",
        json={
            "name": "Golden Path Arena",
            "address": "12 MG Road",
            "city": "Pune",
            "contact_phone": "+919999888877",
            "gstin": MAHARASHTRA_GSTIN,
            "venue_type": "sports",
        },
        headers=_auth(token),
    )
    assert response.status_code == 201, response.text
    venue = dict(response.json())
    order = client.post(f"/venues/{venue['id']}/pay-registration", headers=_auth(token))
    assert order.status_code in {200, 201}, order.text
    confirmed = client.post(f"/payments/mock-confirm/{order.json()['gateway_order_id']}")
    assert confirmed.status_code in {200, 201}, confirmed.text
    return venue


def _set_policy(client: TestClient, token: str, venue_id: int) -> dict[str, Any]:
    response = client.patch(
        f"/venues/{venue_id}",
        json={"cancellation_cutoff_hours": 12, "max_free_bookings_per_day": 1},
        headers=_auth(token),
    )
    assert response.status_code == 200, response.text
    return dict(response.json())


def _add_facility(
    client: TestClient,
    token: str,
    venue_id: int,
    *,
    name: str,
    category: str,
    is_paid: bool,
    price_paise: int,
) -> dict[str, Any]:
    response = client.post(
        f"/venues/{venue_id}/facilities",
        json={
            "name": name,
            "sport_or_category": category,
            "category": category,
            "is_paid_booking": is_paid,
            "price_per_slot_paise": price_paise,
            "slot_duration_minutes": 60,
            "payment_mode": "BOTH",
        },
        headers=_auth(token),
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


def _generate_tomorrow_slots(
    client: TestClient, token: str, facility_id: int
) -> tuple[str, list[dict[str, Any]]]:
    tomorrow = (datetime.now(IST).date() + timedelta(days=1)).isoformat()
    generated = client.post(
        f"/facilities/{facility_id}/slots/generate",
        json={
            "start_date": tomorrow,
            "end_date": tomorrow,
            "open_time": "06:00",
            "close_time": "12:00",
        },
        headers=_auth(token),
    )
    assert generated.status_code == 201, generated.text
    slots = client.get(
        f"/facilities/{facility_id}/slots",
        params={"slot_date": tomorrow},
        headers=_auth(token),
    )
    assert slots.status_code == 200, slots.text
    rows = list(slots.json())
    assert rows, "slot generation should produce bookable slots for tomorrow"
    return tomorrow, rows


def _soon_slot_window() -> tuple[str, str, str]:
    """A future slot that is inside the 12-hour cancellation cutoff."""
    now = datetime.now(IST)
    start = (now + timedelta(hours=2)).replace(minute=0, second=0, microsecond=0)
    if start.hour >= 23 or start.date() != now.date():
        start = (now + timedelta(days=1)).replace(
            hour=0, minute=30, second=0, microsecond=0
        )
    if start <= now:
        start += timedelta(hours=1)
    end = start + timedelta(hours=1)
    assert now < start < now + timedelta(hours=12)
    return start.date().isoformat(), start.strftime("%H:%M"), end.strftime("%H:%M")


def _create_slot(
    client: TestClient,
    token: str,
    facility_id: int,
    slot_date: str,
    start: str,
    end: str,
) -> dict[str, Any]:
    response = client.post(
        f"/facilities/{facility_id}/slots",
        json={"slot_date": slot_date, "start_time": start, "end_time": end},
        headers=_auth(token),
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


def _book_paid(client: TestClient, token: str, slot_id: int, *, confirm: bool) -> dict[str, Any]:
    response = client.post(
        "/bookings",
        json={"slot_id": slot_id, "booking_source": "web", "payment_method": "ONLINE"},
        headers=_auth(token),
    )
    assert response.status_code == 201, response.text
    booking = dict(response.json())
    if confirm:
        order_id = booking.get("gateway_order_id")
        assert order_id, "online booking should expose a gateway order id"
        confirmed = client.post(f"/payments/mock-confirm/{order_id}")
        assert confirmed.status_code in {200, 201}, confirmed.text
    return booking


def _slot_status(
    client: TestClient, token: str, facility_id: int, slot_date: str, slot_id: int
) -> str:
    rows = client.get(
        f"/facilities/{facility_id}/slots",
        params={"slot_date": slot_date},
        headers=_auth(token),
    )
    assert rows.status_code == 200, rows.text
    for row in rows.json():
        if int(row["id"]) == slot_id:
            return str(row["status"])
    raise AssertionError(f"slot {slot_id} not found on {slot_date}")


@pytest.fixture()
def golden(client: TestClient) -> dict[str, Any]:
    owner_token = _register(client, OWNER_PHONE, "owner")
    customer_token = _register(client, CUSTOMER_PHONE, "user")
    venue = _create_venue(client, owner_token)
    updated_venue = _set_policy(client, owner_token, int(venue["id"]))
    free_unit = _add_facility(
        client,
        owner_token,
        int(venue["id"]),
        name="Free Court",
        category="Badminton",
        is_paid=False,
        price_paise=0,
    )
    paid_unit = _add_facility(
        client,
        owner_token,
        int(venue["id"]),
        name="Paid Turf",
        category="Football",
        is_paid=True,
        price_paise=50000,
    )
    free_date, free_slots = _generate_tomorrow_slots(
        client, owner_token, int(free_unit["id"])
    )
    paid_date, paid_slots = _generate_tomorrow_slots(
        client, owner_token, int(paid_unit["id"])
    )
    return {
        "owner_token": owner_token,
        "customer_token": customer_token,
        "venue": venue,
        "updated_venue": updated_venue,
        "free_unit": free_unit,
        "paid_unit": paid_unit,
        "free_date": free_date,
        "free_slots": free_slots,
        "paid_date": paid_date,
        "paid_slots": paid_slots,
    }


def test_owner_onboarding_and_venue_policy_setup(
    client: TestClient, golden: dict[str, Any]
) -> None:
    owner_headers = _auth(golden["owner_token"])
    venue_id = int(golden["venue"]["id"])

    assert golden["updated_venue"]["cancellation_cutoff_hours"] == 12
    assert golden["updated_venue"]["max_free_bookings_per_day"] == 1

    mine = client.get("/venues/mine", headers=owner_headers)
    assert mine.status_code == 200, mine.text
    venue = next(row for row in mine.json() if int(row["id"]) == venue_id)
    assert venue["cancellation_cutoff_hours"] == 12
    assert venue["max_free_bookings_per_day"] == 1

    facilities = client.get(f"/venues/{venue_id}/facilities", headers=owner_headers)
    assert facilities.status_code == 200, facilities.text
    assert len(facilities.json()) == 2

    assert golden["free_date"] == golden["paid_date"]
    assert all(row["slot_date"] == golden["free_date"] for row in golden["free_slots"])
    assert all(row["slot_date"] == golden["paid_date"] for row in golden["paid_slots"])


def test_free_booking_anti_hoarding_guard_and_slot_release(
    client: TestClient, golden: dict[str, Any]
) -> None:
    customer_headers = _auth(golden["customer_token"])
    owner_headers = _auth(golden["owner_token"])
    facility_id = int(golden["free_unit"]["id"])
    first_slot, second_slot = golden["free_slots"][0], golden["free_slots"][1]

    first = client.post("/bookings", json={"slot_id": first_slot["id"]}, headers=customer_headers)
    assert first.status_code in {200, 201}, first.text
    first_code = first.json()["booking_code"]
    assert first_code
    assert first.json()["amount_paise"] == 0

    hoarded = client.post(
        "/bookings", json={"slot_id": second_slot["id"]}, headers=customer_headers
    )
    assert hoarded.status_code == 400, hoarded.text
    assert "free booking" in hoarded.json()["detail"].lower()

    cancelled = client.post(
        f"/bookings/{first_code}/cancel",
        json={"reason": "Changed plans"},
        headers=customer_headers,
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "CANCELLED"
    assert _slot_status(
        client, owner_headers, facility_id, golden["free_date"], int(first_slot["id"])
    ) == "available"

    again = client.post(
        "/bookings", json={"slot_id": second_slot["id"]}, headers=customer_headers
    )
    assert again.status_code in {200, 201}, again.text
    assert again.json()["booking_code"] != first_code


def test_unpaid_paid_hold_cancels_inside_cutoff(
    client: TestClient, golden: dict[str, Any]
) -> None:
    customer_headers = _auth(golden["customer_token"])
    owner_headers = _auth(golden["owner_token"])
    facility_id = int(golden["paid_unit"]["id"])
    slot_date, start, end = _soon_slot_window()
    slot = _create_slot(client, golden["owner_token"], facility_id, slot_date, start, end)

    hold = _book_paid(client, golden["customer_token"], int(slot["id"]), confirm=False)
    assert hold["status"] in {"pending", "pending_payment"}
    assert hold["payment_status"] in {"PENDING", "pending"}

    released = client.post(
        f"/bookings/{hold['booking_code']}/cancel",
        json={"reason": "Cancel & Edit Selection"},
        headers=customer_headers,
    )
    assert released.status_code == 200, released.text
    assert released.json()["status"] == "CANCELLED"
    assert released.json()["payment_status"] == "CANCELLED"
    assert _slot_status(
        client, owner_headers, facility_id, slot_date, int(slot["id"])
    ) == "available"


def test_owner_today_desk_pagination_and_cancel_refund(
    client: TestClient, golden: dict[str, Any]
) -> None:
    owner_headers = _auth(golden["owner_token"])
    first = _book_paid(
        client, golden["customer_token"], int(golden["paid_slots"][0]["id"]), confirm=True
    )
    second = _book_paid(
        client, golden["customer_token"], int(golden["paid_slots"][1]["id"]), confirm=True
    )

    page_one = client.get(
        "/api/v1/owner/bookings",
        params={"date_filter": "all", "limit": 1, "offset": 0, "sort": "newest"},
        headers=owner_headers,
    )
    assert page_one.status_code == 200, page_one.text
    payload = page_one.json()
    assert payload["limit"] == 1
    assert payload["offset"] == 0
    assert payload["total"] >= 2
    assert len(payload["items"]) == 1

    page_two = client.get(
        "/api/v1/owner/bookings",
        params={"date_filter": "all", "limit": 1, "offset": 1, "sort": "newest"},
        headers=owner_headers,
    )
    assert page_two.status_code == 200, page_two.text
    assert page_two.json()["offset"] == 1
    assert page_two.json()["items"][0]["booking_code"] != payload["items"][0]["booking_code"]

    today = client.get("/api/v1/owner/bookings", headers=owner_headers)
    assert today.status_code == 200, today.text
    today_iso = datetime.now(IST).date().isoformat()
    assert all(row["slot_date"] == today_iso for row in today.json()["items"])

    booking_id = int(first["id"])
    missing_reason = client.post(
        f"/api/v1/owner/bookings/{booking_id}/cancel",
        json={"reason": ""},
        headers=owner_headers,
    )
    assert missing_reason.status_code == 400, missing_reason.text

    cancelled = client.post(
        f"/api/v1/owner/bookings/{booking_id}/cancel",
        json={"reason": "Venue maintenance"},
        headers=owner_headers,
    )
    assert cancelled.status_code == 200, cancelled.text
    body = cancelled.json()
    assert body["status"] == "CANCELLED"
    assert body["cancelled_by"] == "OWNER"
    assert body["payment_status"] in {"REFUND_DUE", "REFUNDED"}
    assert _slot_status(
        client,
        golden["owner_token"],
        int(golden["paid_unit"]["id"]),
        golden["paid_date"],
        int(golden["paid_slots"][0]["id"]),
    ) == "available"
    assert second["booking_code"] != first["booking_code"]


def test_owner_billing_and_gst_breakdown(
    client: TestClient, golden: dict[str, Any]
) -> None:
    owner_headers = _auth(golden["owner_token"])

    pricing = client.get("/venues/pricing-info", headers=owner_headers)
    assert pricing.status_code == 200, pricing.text
    pricing_body = pricing.json()
    plan = pricing_body["current_plan"]
    rate = float(plan["gst_rate_percent"])
    assert rate == 18.0

    sample_taxable = 100_000
    sample_tax = round(sample_taxable * rate / 100)
    supplier_state = str(plan.get("supplier_state_code") or "")
    if supplier_state == "27":
        sgst = sample_tax // 2
        cgst = sample_tax - sgst
        assert (cgst, sgst) == (9000, 9000)
    else:
        assert sample_tax == 18000

    subscription = client.get("/api/v1/owner/subscription", headers=owner_headers)
    assert subscription.status_code == 200, subscription.text
    summary = subscription.json()
    assert summary["plan_name"]
    assert summary["plan_id"] == plan["id"]
    assert summary["amount_due_paise"] >= 0

    if summary.get("needs_pricing_consent") or summary.get("accepted_pricing_plan_id") is None:
        consent = client.post(
            "/api/v1/owner/subscription/consent",
            json={
                "accepted_pricing_plan_id": summary["plan_id"],
                "gstin": MAHARASHTRA_GSTIN,
            },
            headers=owner_headers,
        )
        assert consent.status_code == 200, consent.text

    payment = client.post("/api/v1/owner/subscription/pay", headers=owner_headers)
    if payment.status_code == 200:
        verified = client.post(
            "/api/v1/owner/subscription/verify",
            json={"gateway_order_id": payment.json()["gateway_order_id"]},
            headers=owner_headers,
        )
        assert verified.status_code == 200, verified.text
    else:
        assert payment.status_code in {400, 409}, payment.text

    invoices = client.get("/api/v1/owner/invoices", headers=owner_headers)
    assert invoices.status_code == 200, invoices.text
    rows = list(invoices.json())
    invoice_rows = [row for row in rows if row["kind"] == "invoice"]
    for row in invoice_rows:
        taxable = int(row["taxable_value_paise"])
        cgst = int(row["cgst_amount_paise"])
        sgst = int(row["sgst_amount_paise"])
        igst = int(row["igst_amount_paise"])
        tax = cgst + sgst + igst
        assert int(row["amount_paise"]) == taxable + tax
        if tax:
            assert abs(tax - round(taxable * rate / 100)) <= 1
            if igst:
                assert cgst == 0 and sgst == 0
            else:
                assert abs(cgst - sgst) <= 1
    if invoice_rows and plan.get("gst_enabled"):
        assert any(
            int(row["cgst_amount_paise"])
            + int(row["sgst_amount_paise"])
            + int(row["igst_amount_paise"])
            > 0
            for row in invoice_rows
        )


def test_cancel_and_edit_releases_multi_court_pending_order(
    client: TestClient, golden: dict[str, Any]
) -> None:
    """Cancel & Edit must release every slot of a multi-court pending order."""
    customer_headers = _auth(golden["customer_token"])
    owner_headers = _auth(golden["owner_token"])
    facility_id = int(golden["paid_unit"]["id"])
    first_slot, second_slot = golden["paid_slots"][0], golden["paid_slots"][1]
    cart_body = {
        "venue_slug": golden["venue"]["venue_code"],
        "customer_name": "Golden Customer",
        "customer_phone": CUSTOMER_PHONE,
        "booking_source": "web",
        "payment_method": "ONLINE",
        "items": [
            {
                "facility_id": facility_id,
                "booking_date": golden["paid_date"],
                "start_time": first_slot["start_time"],
                "duration_minutes": 60,
            },
            {
                "facility_id": facility_id,
                "booking_date": golden["paid_date"],
                "start_time": second_slot["start_time"],
                "duration_minutes": 60,
            },
        ],
    }

    pending = client.post(
        "/api/v1/public/bookings/cart", json=cart_body, headers=customer_headers
    )
    assert pending.status_code == 201, pending.text
    order = pending.json()
    assert len(order["bookings"]) == 2
    codes = [row["booking_code"] for row in order["bookings"]]
    for slot in (first_slot, second_slot):
        assert _slot_status(
            client, owner_headers, facility_id, golden["paid_date"], int(slot["id"])
        ) == "booked"

    for code in codes:
        cancelled = client.post(
            f"/bookings/{code}/cancel",
            json={"reason": "Customer cancelled to edit selection"},
            headers=customer_headers,
        )
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "CANCELLED"

    for slot in (first_slot, second_slot):
        assert _slot_status(
            client, owner_headers, facility_id, golden["paid_date"], int(slot["id"])
        ) == "available"

    rebooked = client.post(
        "/api/v1/public/bookings/cart", json=cart_body, headers=customer_headers
    )
    assert rebooked.status_code == 201, rebooked.text
    assert len(rebooked.json()["bookings"]) == 2
