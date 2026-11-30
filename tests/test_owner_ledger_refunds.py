from datetime import date, datetime, time, timedelta
from typing import Any, Callable
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.schemas.slot import BlockRangeRequest, BulkPriceUpdateRequest, SlotGenerateRequest
from app.services import slot_service
from tests.test_rescheduling_refunds import (
    _add_facility,
    _add_slot,
    _paid_booking,
    _register,
    _setup_venue,
)

IST = ZoneInfo("Asia/Kolkata")
START_DATE = date(2026, 12, 20)
END_DATE = date(2026, 12, 19)


def _owner_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _owner_booking(client: TestClient, token: str, code: str) -> dict[str, Any]:
    response = client.get(
        "/api/v1/owner/bookings",
        params={"date_filter": "all", "limit": 100},
        headers=_owner_headers(token),
    )
    assert response.status_code == 200, response.text
    return next(item for item in response.json()["items"] if item["booking_code"] == code)


def _pay_at_venue_booking(
    client: TestClient, customer_token: str, slot_id: int
) -> dict[str, Any]:
    response = client.post(
        "/bookings",
        json={"slot_id": slot_id, "payment_method": "PAY_AT_VENUE"},
        headers=_owner_headers(customer_token),
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


def test_reversed_date_range_rejected_by_schemas_and_slot_service() -> None:
    with pytest.raises(ValidationError):
        SlotGenerateRequest(
            start_date=START_DATE,
            end_date=END_DATE,
            open_time=time(9),
            close_time=time(10),
        )
    with pytest.raises(ValidationError):
        BulkPriceUpdateRequest(
            start_date=START_DATE, end_date=END_DATE, price_paise=1000
        )
    with pytest.raises(ValidationError):
        BlockRangeRequest(start_date=START_DATE, end_date=END_DATE, reason="Holiday")

    payloads: list[tuple[Callable[..., Any], Any]] = [
        (
            slot_service.generate_slots,
            SlotGenerateRequest.model_construct(
                start_date=START_DATE,
                end_date=END_DATE,
                open_time=time(9),
                close_time=time(10),
            ),
        ),
        (
            slot_service.bulk_update_slot_prices,
            BulkPriceUpdateRequest.model_construct(
                start_date=START_DATE, end_date=END_DATE, price_paise=1000
            ),
        ),
        (
            slot_service.block_slots_range,
            BlockRangeRequest.model_construct(
                start_date=START_DATE, end_date=END_DATE, reason="Holiday"
            ),
        ),
    ]
    for service_fn, payload in payloads:
        with pytest.raises(HTTPException) as exc:
            service_fn(db=MagicMock(), owner=MagicMock(), facility_id=1, payload=payload)
        assert exc.value.status_code == 400
        assert exc.value.detail == "end_date must be on or after start_date"


def test_owner_endpoints_reject_reversed_date_range(client: TestClient) -> None:
    owner = _register(client, "+917050000001", "owner")
    venue = _setup_venue(client, owner)
    facility = _add_facility(client, owner, venue["id"], 10000)
    headers = _owner_headers(owner)
    reversed_range = {"start_date": START_DATE.isoformat(), "end_date": END_DATE.isoformat()}

    generate = client.post(
        f"/facilities/{facility}/slots/generate",
        headers=headers,
        json={**reversed_range, "open_time": "09:00", "close_time": "10:00"},
    )
    bulk_price = client.post(
        f"/api/v1/owner/facilities/{facility}/slots/bulk-price",
        headers=headers,
        json={**reversed_range, "price_paise": 1000},
    )
    block_range = client.post(
        f"/api/v1/owner/facilities/{facility}/slots/block-range",
        headers=headers,
        json={**reversed_range, "reason": "Holiday"},
    )
    for response in (generate, bulk_price, block_range):
        assert response.status_code == 422, response.text
        assert "end_date must be on or after start_date" in response.text


def test_owner_ledger_bifurcation_and_custom_date_range(client: TestClient) -> None:
    owner = _register(client, "+917050000010", "owner")
    customer = _register(client, "+917050000011", "user")
    owner_h = _owner_headers(owner)
    customer_h = _owner_headers(customer)
    venue = _setup_venue(client, owner)
    facility = _add_facility(client, owner, venue["id"], 10000)
    slot_date = (datetime.now(IST).date() + timedelta(days=3)).isoformat()

    pending_slot = _add_slot(client, owner, facility, "09:00", "10:00", slot_date)
    paid_slot = _add_slot(client, owner, facility, "10:00", "11:00", slot_date)
    online_slot = _add_slot(client, owner, facility, "11:00", "12:00", slot_date)
    cancel_slot = _add_slot(client, owner, facility, "12:00", "13:00", slot_date)
    no_show_slot = _add_slot(client, owner, facility, "13:00", "14:00", slot_date)
    past_slot = _add_slot(client, owner, facility, "09:00", "10:00", "2020-01-01")

    pending = _pay_at_venue_booking(client, customer, pending_slot)
    paid = _pay_at_venue_booking(client, customer, paid_slot)
    client.post(
        f"/api/v1/owner/bookings/{_owner_booking(client, owner, paid['booking_code'])['id']}/mark-paid",
        headers=owner_h,
    )
    _paid_booking(client, owner, customer, online_slot)

    cancelled_code = _paid_booking(client, owner, customer, cancel_slot)
    cancel_response = client.post(
        f"/bookings/{cancelled_code}/cancel",
        headers=customer_h,
        json={"reason": "Plans changed"},
    )
    assert cancel_response.status_code == 200, cancel_response.text

    no_show_code = _paid_booking(client, owner, customer, no_show_slot)
    no_show_response = client.post(
        f"/api/v1/owner/bookings/{_owner_booking(client, owner, no_show_code)['id']}/no-show",
        headers=owner_h,
    )
    assert no_show_response.status_code == 200, no_show_response.text
    _pay_at_venue_booking(client, customer, past_slot)

    response = client.get(
        "/api/v1/owner/bookings",
        params={
            "date_filter": "all",
            "start_date": slot_date,
            "end_date": slot_date,
            "limit": 100,
        },
        headers=owner_h,
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["total"] == 5
    assert payload["summary"] == {
        "online_paid_total": 10000,
        "venue_paid_total": 10000,
        "venue_pending_total": 10000,
        "refunds_due_total": 10000,
        "open_disputes_count": 1,
        "no_show_count": 1,
        "cancelled_count": 1,
    }

    reversed_range = client.get(
        "/api/v1/owner/bookings",
        params={
            "date_filter": "all",
            "start_date": slot_date,
            "end_date": "2020-01-01",
        },
        headers=owner_h,
    )
    assert reversed_range.status_code == 400
    assert reversed_range.json()["detail"] == "end_date must be on or after start_date"


def test_mark_refunded_transitions_booking_and_resolves_disputes(client: TestClient) -> None:
    owner = _register(client, "+917050000020", "owner")
    customer = _register(client, "+917050000021", "user")
    owner_h = _owner_headers(owner)
    customer_h = _owner_headers(customer)
    venue = _setup_venue(client, owner)
    facility = _add_facility(client, owner, venue["id"], 10000)
    slot = _add_slot(client, owner, facility, "09:00", "10:00")
    cancelled_code = _paid_booking(client, owner, customer, slot)

    cancel_response = client.post(
        f"/bookings/{cancelled_code}/cancel",
        headers=customer_h,
        json={"reason": "Plans changed"},
    )
    assert cancel_response.status_code == 200, cancel_response.text
    dispute_response = client.post(
        f"/bookings/{cancelled_code}/refund-dispute",
        headers=customer_h,
        json={"reason": "Refund not received"},
    )
    assert dispute_response.status_code == 200, dispute_response.text
    assert dispute_response.json()["status"] == "DISPUTED"

    booking_id = _owner_booking(client, owner, cancelled_code)["id"]
    mark_response = client.post(
        f"/api/v1/owner/bookings/{booking_id}/mark-refunded",
        headers=owner_h,
        json={"refund_reference": "UTR123456789"},
    )
    assert mark_response.status_code == 200, mark_response.text
    assert mark_response.json()["payment_status"] == "REFUNDED"

    disputes = client.get("/api/v1/owner/refund-disputes", headers=owner_h).json()
    assert len(disputes) == 1
    assert disputes[0]["status"] == "RESOLVED"
    assert "UTR123456789" in (disputes[0]["resolution_note"] or "")
    assert disputes[0]["resolved_at"] is not None

    repeat = client.post(
        f"/api/v1/owner/bookings/{booking_id}/mark-refunded",
        headers=owner_h,
        json={"refund_reference": "UTR123456789"},
    )
    assert repeat.status_code == 200
    assert repeat.json()["payment_status"] == "REFUNDED"

    pending_slot = _add_slot(client, owner, facility, "10:00", "11:00")
    active = _pay_at_venue_booking(client, customer, pending_slot)
    active_id = _owner_booking(client, owner, active["booking_code"])["id"]
    invalid = client.post(
        f"/api/v1/owner/bookings/{active_id}/mark-refunded",
        headers=owner_h,
        json={"refund_reference": "UTR123456789"},
    )
    assert invalid.status_code == 409
