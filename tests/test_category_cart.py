from datetime import date
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import settings
from app.models.booking import Booking
from app.models.slot import Slot
from app.models.user import User
from app.services import whatsapp_service
from tests.conftest import TestingSessionLocal

SLOT_DATE = date(2026, 12, 5)  # Saturday, to exercise weekend pricing.
PAST_DATE = date(2026, 11, 1)


def _register(client: TestClient, phone: str, role: str) -> str:
    request = client.post("/auth/otp/request", json={"phone": phone, "role": role})
    assert request.status_code == 200, request.text
    verify = client.post(
        "/auth/otp/verify", json={"phone": phone, "code": request.json()["otp"]}
    )
    assert verify.status_code == 200, verify.text
    return str(verify.json()["access_token"])


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_active_venue(client: TestClient, token: str, name: str) -> dict[str, Any]:
    response = client.post(
        "/venues",
        json={"name": name, "address": "1 Cart Road", "city": "Pune"},
        headers=_headers(token),
    )
    assert response.status_code == 201, response.text
    venue = response.json()
    payment = client.post(f"/venues/{venue['id']}/pay-registration", headers=_headers(token))
    assert payment.status_code == 201, payment.text
    confirm = client.post(f"/payments/mock-confirm/{payment.json()['gateway_order_id']}")
    assert confirm.status_code == 200, confirm.text
    return venue


def _bulk(
    client: TestClient,
    token: str,
    venue_id: int,
    category: str,
    prefix: str,
    count: int = 1,
) -> list[dict[str, Any]]:
    response = client.post(
        f"/api/v1/venues/{venue_id}/facilities/bulk",
        json={
            "category": category,
            "unit_prefix": prefix,
            "start_number": 1,
            "count": count,
            "price_per_slot": 50000,
            "slot_duration_minutes": 60,
        },
        headers=_headers(token),
    )
    assert response.status_code == 201, response.text
    return list(response.json())


def _create_slot(
    client: TestClient,
    token: str,
    facility_id: int,
    start_time: str = "09:00",
    slot_date: date = SLOT_DATE,
) -> int:
    end_hour = int(start_time[:2]) + 1
    response = client.post(
        f"/facilities/{facility_id}/slots",
        json={
            "slot_date": slot_date.isoformat(),
            "start_time": start_time,
            "end_time": f"{end_hour:02d}:00",
        },
        headers=_headers(token),
    )
    assert response.status_code == 201, response.text
    return int(response.json()["id"])


def test_category_quota_unlock_is_idempotent_and_unit_cap_holds(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "")
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "")
    token = _register(client, "+919700000001", "owner")
    venue = _create_active_venue(client, token, "Category Quota Club")
    venue_id = int(venue["id"])

    assert len(_bulk(client, token, venue_id, "Badminton", "Court", count=8)) == 8
    ninth = client.post(
        f"/api/v1/venues/{venue_id}/facilities/bulk",
        json={
            "category": "Badminton",
            "unit_prefix": "Court",
            "start_number": 9,
            "count": 1,
            "price_per_slot": 50000,
        },
        headers=_headers(token),
    )
    assert ninth.status_code == 400
    assert ninth.json()["detail"]["code"] == "CATEGORY_UNIT_LIMIT"

    assert _bulk(client, token, venue_id, "Table Tennis", "Table")
    assert _bulk(client, token, venue_id, "Swimming", "Lane")
    over_quota = client.post(
        f"/venues/{venue_id}/facilities",
        json={
            "name": "Chair 1",
            "sport_or_category": "Salon",
            "category": "Salon",
            "is_paid_booking": True,
            "price_per_slot_paise": 50000,
        },
        headers=_headers(token),
    )
    assert over_quota.status_code == 402, over_quota.text
    detail = over_quota.json()["detail"]
    assert detail["code"] == "FACILITY_QUOTA_EXCEEDED"
    assert detail["current_count"] == 3
    assert detail["max_facilities"] == 3

    order = client.post(
        f"/api/v1/venues/{venue_id}/quota-unlock/order", headers=_headers(token)
    )
    assert order.status_code == 200, order.text
    payload = order.json()
    assert payload["mode"] == "manual_upi"
    assert payload["amount_paise"] == 50000
    assert "upi_id" in payload

    missing_confirm = client.post(
        f"/api/v1/venues/{venue_id}/quota-unlock/verify",
        json={"order_id": payload["gateway_order_id"]},
        headers=_headers(token),
    )
    assert missing_confirm.status_code == 400

    verify_body = {
        "order_id": payload["gateway_order_id"],
        "confirm_manual": True,
        "utr": "123456789012",
    }
    unlocked = client.post(
        f"/api/v1/venues/{venue_id}/quota-unlock/verify",
        json=verify_body,
        headers=_headers(token),
    )
    assert unlocked.status_code == 200, unlocked.text
    assert unlocked.json()["status"] == "unlocked"
    assert unlocked.json()["max_facilities"] == 4

    repeat = client.post(
        f"/api/v1/venues/{venue_id}/quota-unlock/verify",
        json=verify_body,
        headers=_headers(token),
    )
    assert repeat.status_code == 200
    assert repeat.json()["status"] == "already_unlocked"
    assert repeat.json()["max_facilities"] == 4

    added = client.post(
        f"/venues/{venue_id}/facilities",
        json={
            "name": "Salon Chair",
            "sport_or_category": "Salon",
            "category": "Salon",
            "is_paid_booking": True,
            "price_per_slot_paise": 50000,
        },
        headers=_headers(token),
    )
    assert added.status_code == 201, added.text


def test_cart_rollback_combined_ticket_and_delete_guard(
    client: TestClient,
) -> None:
    owner = _register(client, "+919700000002", "owner")
    customer = _register(client, "+919700000003", "user")
    venue = _create_active_venue(client, owner, "Combined Pass Club")
    venue_id = int(venue["id"])
    courtt = _bulk(client, owner, venue_id, "Badminton", "Court")[0]
    table = _bulk(client, owner, venue_id, "Table Tennis", "Table")[0]

    for facility in (courtt, table):
        patched = client.patch(
            f"/venues/{venue_id}/facilities/{facility['id']}",
            json={"weekend_price": 75000},
            headers=_headers(owner),
        )
        assert patched.status_code == 200, patched.text

    court_slot = _create_slot(client, owner, int(courtt["id"]), "09:00")
    table_slot = _create_slot(client, owner, int(table["id"]), "10:00")

    grid = client.get(
        f"/api/v1/public/venues/{venue['venue_code']}/availability-grid",
        params={"date": SLOT_DATE.isoformat(), "category": "Badminton"},
    )
    assert grid.status_code == 200, grid.text
    categories = grid.json()["categories"]
    assert [category["name"] for category in categories] == ["Badminton"]
    slots = categories[0]["facilities"][0]["slots"]
    assert len(slots) == 1
    assert slots[0]["price_paise"] == 75000
    assert slots[0]["available"] is True

    customer_headers = _headers(customer)
    cart_body = {
        "venue_slug": venue["venue_code"],
        "customer_name": "Asha Rao",
        "customer_phone": "+919700000003",
        "items": [
            {
                "facility_id": courtt["id"],
                "booking_date": SLOT_DATE.isoformat(),
                "start_time": "09:00",
                "duration_minutes": 60,
            },
            {
                "facility_id": table["id"],
                "booking_date": SLOT_DATE.isoformat(),
                "start_time": "10:00",
                "duration_minutes": 60,
            },
        ],
    }

    # Occupy the second slot so the whole cart must roll back atomically.
    occupied = client.post("/bookings", json={"slot_id": table_slot}, headers=customer_headers)
    assert occupied.status_code == 201, occupied.text
    conflict = client.post("/api/v1/public/bookings/cart", json=cart_body, headers=customer_headers)
    assert conflict.status_code == 409
    grid_after = client.get(
        f"/api/v1/public/venues/{venue['venue_code']}/availability-grid",
        params={"date": SLOT_DATE.isoformat()},
    )
    assert grid_after.status_code == 200
    court_after = next(
        facility
        for category in grid_after.json()["categories"]
        for facility in category["facilities"]
        if facility["id"] == courtt["id"]
    )
    assert court_after["slots"][0]["available"] is True

    # Release the occupied unit, then reserve both in one paid cart.
    with TestingSessionLocal() as db:
        occupied_booking = db.execute(
            select(Booking).where(Booking.booking_code == occupied.json()["booking_code"])
        ).scalars().first()
        assert occupied_booking is not None
        occupied_slot = db.get(Slot, occupied_booking.slot_id)
        assert occupied_slot is not None
        occupied_slot.status = "available"
        db.delete(occupied_booking)
        db.commit()
    cart = client.post("/api/v1/public/bookings/cart", json=cart_body, headers=customer_headers)
    assert cart.status_code == 201, cart.text
    result = cart.json()
    assert result["total_paise"] == 150000
    assert result["payment_method"] == "ONLINE"
    assert result["gateway_order_id"]
    assert len(result["bookings"]) == 2
    group_codes = {booking["cart_group_code"] for booking in result["bookings"]}
    assert group_codes == {result["cart_group_code"]}

    ticket = client.get(f"/api/v1/public/tickets/{result['cart_group_code']}")
    assert ticket.status_code == 200, ticket.text
    pass_data = ticket.json()
    assert pass_data["combined"] is True
    assert pass_data["booking_code"] == result["cart_group_code"]
    assert pass_data["total_paise"] == 150000
    assert len(pass_data["items"]) == 2
    assert {item["facility_id"] for item in pass_data["items"]} == {courtt["id"], table["id"]}

    confirm = client.post(f"/payments/mock-confirm/{result['gateway_order_id']}")
    assert confirm.status_code == 200, confirm.text
    paid_ticket = client.get(f"/bookings/{result['cart_group_code']}/ticket")
    assert paid_ticket.status_code == 200
    assert paid_ticket.json()["status"] == "confirmed"

    # A future confirmed booking blocks removing that unit; an unused unit is hard-deleted.
    blocked_delete = client.delete(
        f"/api/v1/venues/{venue_id}/facilities/{courtt['id']}", headers=_headers(owner)
    )
    assert blocked_delete.status_code == 409
    assert blocked_delete.json()["detail"]["code"] == "UPCOMING_BOOKINGS"

    unused = _bulk(client, owner, venue_id, "Table Tennis", "Spare")[0]
    deleted = client.delete(
        f"/api/v1/venues/{venue_id}/facilities/{unused['id']}", headers=_headers(owner)
    )
    assert deleted.status_code == 200
    assert deleted.json() == {"status": "deleted"}

    past_facility = _bulk(client, owner, venue_id, "Table Tennis", "Legacy")[0]
    with TestingSessionLocal() as db:
        user = db.execute(select(User).where(User.role == "user")).scalars().first()
        assert user is not None
        past_slot = Slot(
            facility_id=int(past_facility["id"]),
            slot_date=PAST_DATE,
            start_time="09:00",
            end_time="10:00",
            status="booked",
        )
        db.add(past_slot)
        db.flush()
        db.add(
            Booking(
                booking_code="BKPAST01",
                user_id=user.id,
                slot_id=past_slot.id,
                facility_id=int(past_facility["id"]),
                venue_id=venue_id,
                slot_date=PAST_DATE,
                start_time=past_slot.start_time,
                customer_name="Past Guest",
                customer_phone="+919700000003",
                booking_source="web",
                amount_paise=0,
                status="confirmed",
                payment_method="FREE",
                payment_status="PAID",
            )
        )
        db.commit()

    archived = client.delete(
        f"/api/v1/venues/{venue_id}/facilities/{past_facility['id']}", headers=_headers(owner)
    )
    assert archived.status_code == 200
    assert archived.json() == {"status": "archived"}


def test_cart_checkout_with_whatsapp_token_succeeds_without_login(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WhatsApp link flow: exchange wa_token -> session, then confirm cart (no OTP/login)."""
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "")
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "")
    owner = _register(client, "+919700009901", "owner")
    venue = _create_active_venue(client, owner, "WA Cart Club")
    venue_id = int(venue["id"])
    court = _bulk(client, owner, venue_id, "Badminton", "Court", count=1)[0]
    _create_slot(client, owner, int(court["id"]), "09:00")

    phone = "+919700009902"
    wa_token = whatsapp_service.create_whatsapp_booking_token(phone, venue["venue_code"])

    # Mirrors book.html: exchange wa_token for a session (no OTP modal).
    exchange = client.post("/auth/whatsapp-session", json={"wa_token": wa_token})
    assert exchange.status_code == 200, exchange.text
    token = exchange.json()["access_token"]
    assert token

    cart = client.post(
        "/api/v1/public/bookings/cart",
        json={
            "venue_slug": venue["venue_code"],
            "customer_name": "WA Guest",
            "customer_phone": phone,
            "items": [
                {
                    "facility_id": int(court["id"]),
                    "booking_date": SLOT_DATE.isoformat(),
                    "start_time": "09:00",
                    "duration_minutes": 60,
                }
            ],
            "booking_source": "whatsapp",
            "wa_token": wa_token,
        },
        headers=_headers(token),
    )
    assert cart.status_code == 201, cart.text
    body = cart.json()
    assert body["cart_group_code"]
    assert len(body["bookings"]) == 1


def test_my_bookings_groups_cart_into_one_combined_card(client: TestClient) -> None:
    """A cart renders as one card: combined interval, summed amount, group actions."""
    owner = _register(client, "+919700000011", "owner")
    venue = _create_active_venue(client, owner, "Grouped Cart Club")
    courts = _bulk(client, owner, int(venue["id"]), "Badminton", "Grouped Court", count=2)
    slot_date = date(2027, 1, 10)
    for court in courts:
        _create_slot(client, owner, int(court["id"]), slot_date=slot_date)
    phone = "+919700000012"
    customer = _register(client, phone, "user")

    cart = client.post(
        "/api/v1/public/bookings/cart",
        json={
            "venue_slug": venue["venue_code"],
            "customer_name": "Grouped Customer",
            "customer_phone": phone,
            "items": [
                {
                    "facility_id": int(court["id"]),
                    "booking_date": slot_date.isoformat(),
                    "start_time": "09:00",
                    "duration_minutes": 60,
                }
                for court in courts
            ],
            "booking_source": "web",
        },
        headers=_headers(customer),
    )
    assert cart.status_code == 201, cart.text
    group_code = cart.json()["cart_group_code"]
    child_codes = [item["booking_code"] for item in cart.json()["bookings"]]
    assert len(child_codes) == 2

    mine = client.get("/bookings/me", headers=_headers(customer))
    assert mine.status_code == 200
    group_cards = [item for item in mine.json() if item["cart_group_code"] == group_code]
    assert len(group_cards) == 1
    card = group_cards[0]
    assert card["amount_paise"] == 100000
    assert card["start_time"] == "09:00:00"
    assert card["end_time"] == "10:00:00"

    confirm = client.post(f"/payments/mock-confirm/{cart.json()['gateway_order_id']}")
    assert confirm.status_code == 200, confirm.text
    paid = client.get("/bookings/me", headers=_headers(customer))
    paid_card = next(item for item in paid.json() if item["cart_group_code"] == group_code)
    assert paid_card["status"] == "confirmed"
    assert paid_card["can_cancel"] is True
    assert paid_card["can_reschedule"] is False

    passes_url = whatsapp_service.build_whatsapp_bookings_url(phone)
    wa_token = parse_qs(urlparse(passes_url).query)["wa_token"][0]
    passes = client.get("/api/v1/public/whatsapp-passes", params={"wa_token": wa_token})
    assert passes.status_code == 200, passes.text
    assert len([item for item in passes.json() if item["cart_group_code"] == group_code]) == 1

    reschedule = client.post(
        f"/bookings/{child_codes[0]}/reschedule",
        json={"slot_id": 1},
        headers=_headers(customer),
    )
    assert reschedule.status_code == 409
    assert "multiple slots" in reschedule.json()["detail"]

    cancelled = client.post(
        f"/bookings/{child_codes[0]}/cancel",
        json={"reason": "Group cancel"},
        headers=_headers(customer),
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "CANCELLED"
    with TestingSessionLocal() as db:
        rows = db.execute(
            select(Booking).where(Booking.cart_group_code == group_code)
        ).scalars().all()
        assert {row.status for row in rows} == {"CANCELLED"}
