from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.booking import Booking
from app.models.slot import Slot
from app.models.user import User, utc_now
from app.models.venue import Facility, Venue
from app.services import reminder_service, whatsapp_service
from tests.conftest import TestingSessionLocal

IST = ZoneInfo("Asia/Kolkata")


def _register(client: TestClient, phone: str, role: str) -> str:
    req = client.post("/auth/otp/request", json={"phone": phone, "role": role})
    assert req.status_code == 200, req.text
    verify = client.post(
        "/auth/otp/verify", json={"phone": phone, "code": req.json()["otp"]}
    )
    assert verify.status_code == 200, verify.text
    return str(verify.json()["access_token"])


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _make_user(db: Session, phone: str, role: str) -> User:
    user = User(phone=phone, role=role, is_verified=True)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _make_venue(db: Session, owner_id: int, name: str, code: str) -> Venue:
    venue = Venue(
        owner_id=owner_id,
        name=name,
        venue_code=code,
        address="1 Test Road",
        city="Pune",
        is_paid_active=True,
    )
    db.add(venue)
    db.commit()
    db.refresh(venue)
    return venue


def _make_facility(db: Session, venue_id: int, name: str, category: str) -> Facility:
    facility = Facility(
        venue_id=venue_id,
        name=name,
        sport_or_category=category,
        category=category,
        is_paid_booking=False,
        price_per_slot_paise=0,
        slot_duration_minutes=60,
        payment_mode="BOTH",
        is_active=True,
    )
    db.add(facility)
    db.commit()
    db.refresh(facility)
    return facility


def _make_slot(
    db: Session, facility_id: int, slot_date: date, start_time: time, end_time: time
) -> Slot:
    slot = Slot(
        facility_id=facility_id,
        slot_date=slot_date,
        start_time=start_time,
        end_time=end_time,
        status="available",
    )
    db.add(slot)
    db.commit()
    db.refresh(slot)
    return slot


def _capture_payloads(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Force the interactive branch and record every outgoing Cloud API payload."""
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(whatsapp_service, "_offline_interactive", lambda: False)

    def _capture(payload: dict[str, Any]) -> dict[str, Any]:
        captured.append(payload)
        return {"status": "sent"}

    monkeypatch.setattr(whatsapp_service, "_send_cloud_api_payload", _capture)
    return captured


def _section_rows(payload: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    sections = payload["interactive"]["action"]["sections"]
    return {str(section["title"]): list(section["rows"]) for section in sections}


def _row_titles(rows: list[dict[str, Any]]) -> list[str]:
    return [str(row["title"]) for row in rows]


def test_whatsapp_venue_menu_paginates_more_than_eight_categories(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _capture_payloads(monkeypatch)
    phone = "+919900000701"
    with TestingSessionLocal() as db:
        owner = _make_user(db, "+919900000711", "owner")
        venue = _make_venue(db, owner.id, "Mega Sports Arena", "MEGA01")
        categories = [f"Category {i:02d}" for i in range(1, 13)]
        upcoming = datetime.now(IST).date() + timedelta(days=3)
        for index, category in enumerate(categories):
            facility = _make_facility(db, venue.id, f"Unit {index + 1}", category)
            _make_slot(db, facility.id, upcoming, time(10, 0), time(11, 0))

        active = whatsapp_service.active_categories(db, venue)
        assert len(active) == 12, active

        whatsapp_service._send_venue_menu(phone, venue, active, page=0)
        page0 = _section_rows(captured[-1])
        assert len(page0["Choose Category"]) == 4
        assert len(page0["More Categories"]) == 4
        manage0 = _row_titles(page0["Manage Bookings"])
        assert "Next Categories (4) →" in manage0

        whatsapp_service._send_venue_menu(phone, venue, active, page=1)
        page1 = _section_rows(captured[-1])
        assert len(page1["Choose Category"]) == 4
        manage1 = _row_titles(page1["Manage Bookings"])
        assert "← First Categories" in manage1

        # Categories 9–12 must be reachable on page 1, never silently dropped.
        all_titles: set[str] = set()
        all_titles.update(_row_titles(page0["Choose Category"]))
        all_titles.update(_row_titles(page0["More Categories"]))
        all_titles.update(_row_titles(page1["Choose Category"]))
        assert all_titles == {f"Book {category}" for category in active}


def test_whatsapp_passes_menu_paginates_more_than_eight_passes(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _capture_payloads(monkeypatch)
    phone = "+919900000702"
    with TestingSessionLocal() as db:
        owner = _make_user(db, "+919900000712", "owner")
        venue = _make_venue(db, owner.id, "Pass Venue", "PASS01")
        facility = _make_facility(db, venue.id, "Court 1", "Badminton")
        customer = _make_user(db, phone, "user")
        base = datetime.now(IST).date() + timedelta(days=3)
        for index in range(12):
            slot_date = base + timedelta(days=index // 8)
            slot = Slot(
                facility_id=facility.id,
                slot_date=slot_date,
                start_time=time(8 + (index % 8), 0),
                end_time=time(9 + (index % 8), 0),
                status="available",
            )
            db.add(slot)
            db.flush()
            db.add(
                Booking(
                    booking_code=f"WP{slot.id:06d}",
                    user_id=customer.id,
                    slot_id=slot.id,
                    facility_id=facility.id,
                    venue_id=venue.id,
                    slot_date=slot_date,
                    start_time=slot.start_time,
                    customer_name="Customer",
                    customer_phone=phone,
                    booking_source="WEB",
                    amount_paise=0,
                    status="confirmed",
                    payment_method="PAY_AT_VENUE",
                    payment_status="PAID",
                    created_at=utc_now() - timedelta(minutes=index),
                )
            )
        db.commit()

        whatsapp_service._send_passes_menu(db, phone, page=0)
        page0 = _section_rows(captured[-1])
        pass_rows0 = page0["Upcoming & Recent"] + page0["Earlier Passes"]
        assert len(pass_rows0) == 8
        more0 = _row_titles(page0["More"])
        assert "Older Passes (4) →" in more0
        assert "← Latest Passes" not in more0

        whatsapp_service._send_passes_menu(db, phone, page=1)
        page1 = _section_rows(captured[-1])
        pass_rows1 = page1["Upcoming & Recent"] + page1.get("Earlier Passes", [])
        assert len(pass_rows1) == 4
        more1 = _row_titles(page1["More"])
        assert "← Latest Passes" in more1
        assert "Older Passes" not in more1


def test_whatsapp_single_category_sends_direct_booking_link(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    whatsapp_service.clear_whatsapp_selections()
    captured = _capture_payloads(monkeypatch)
    phone = "+919900000703"
    with TestingSessionLocal() as db:
        owner = _make_user(db, "+919900000713", "owner")
        venue = _make_venue(db, owner.id, "Dental Clinic", "CLINIC01")
        facility = _make_facility(db, venue.id, "Consult Room 1", "Consultation")
        upcoming = datetime.now(IST).date() + timedelta(days=3)
        _make_slot(db, facility.id, upcoming, time(10, 0), time(11, 0))

        active = whatsapp_service.active_categories(db, venue)
        assert active == ["Consultation"]

        body = whatsapp_service._handle_venue_scope(db, phone, venue)

        cta = [
            payload
            for payload in captured
            if payload.get("type") == "interactive"
            and payload["interactive"]["type"] == "cta_url"
        ]
        assert len(cta) == 1, captured
        url = cta[0]["interactive"]["action"]["parameters"]["url"]
        assert f"/book/{venue.venue_code}" in url

        lists = [
            payload
            for payload in captured
            if payload.get("type") == "interactive"
            and payload["interactive"]["type"] == "list"
        ]
        assert lists == []
        assert "category" not in body.lower()


def test_per_booking_custom_followup_appears_when_due(client: TestClient) -> None:
    owner_phone = "+919900000704"
    customer_phone = "+919900000714"
    token = _register(client, owner_phone, "owner")
    owner_headers = _headers(token)

    with TestingSessionLocal() as db:
        owner = db.execute(
            select(User).where(User.phone == owner_phone)
        ).scalars().first()
        assert owner is not None
        venue = _make_venue(db, owner.id, "Follow-Up Venue", "FU0001")
        facility = _make_facility(db, venue.id, "Court 1", "Badminton")
        customer = _make_user(db, customer_phone, "user")
        upcoming = datetime.now(IST).date() + timedelta(days=3)
        slot = _make_slot(db, facility.id, upcoming, time(10, 0), time(11, 0))
        booking = Booking(
            booking_code="FU0000001",
            user_id=customer.id,
            slot_id=slot.id,
            facility_id=facility.id,
            venue_id=venue.id,
            slot_date=slot.slot_date,
            start_time=slot.start_time,
            customer_name="Follow-Up Customer",
            customer_phone=customer_phone,
            booking_source="WEB",
            amount_paise=0,
            status="confirmed",
            payment_method="PAY_AT_VENUE",
            payment_status="PAID",
            created_at=utc_now(),
        )
        db.add(booking)
        db.commit()
        db.refresh(booking)
        booking_id = booking.id
        venue_id = venue.id

    patch = client.patch(
        f"/api/v1/bookings/{booking_id}/followup",
        json={"followup_days": 5},
        headers=owner_headers,
    )
    assert patch.status_code == 200, patch.text
    expected = (datetime.now(IST).date() + timedelta(days=5)).isoformat()
    assert patch.json()["followup_date"] == expected

    # Simulate the follow-up day arriving, then confirm it surfaces in the queue.
    with TestingSessionLocal() as db:
        row = db.get(Booking, booking_id)
        assert row is not None
        row.followup_date = datetime.now(IST).date().isoformat()
        db.commit()

    due = client.get(f"/api/v1/venues/{venue_id}/followups", headers=owner_headers)
    assert due.status_code == 200, due.text
    scheduled = [
        item
        for item in due.json()["items"]
        if item["trigger_type"] == "scheduled_followup"
    ]
    assert scheduled, due.text
    assert any(item["customer_phone"] == customer_phone for item in scheduled)


def test_superadmin_reminder_lead_time_and_worker(client: TestClient) -> None:
    admin_token = _register(client, "8780140537", "owner")
    admin_headers = _headers(admin_token)

    settings_patch = client.patch(
        "/api/v1/admin/settings",
        json={"reminder_lead_minutes": 180},
        headers=admin_headers,
    )
    assert settings_patch.status_code == 200, settings_patch.text
    assert settings_patch.json()["reminder_lead_minutes"] == 180

    # A confirmed booking that starts in ~2 hours, inside the 180-minute window.
    start_dt = datetime.now(IST) + timedelta(minutes=120)
    slot_date = start_dt.date()
    start_time = time(start_dt.hour, start_dt.minute)
    end_dt = start_dt + timedelta(minutes=60)
    end_time = time(end_dt.hour, end_dt.minute)

    with TestingSessionLocal() as db:
        owner = _make_user(db, "+919900000716", "owner")
        venue = _make_venue(db, owner.id, "Reminder Venue", "REM0001")
        facility = _make_facility(db, venue.id, "Court 1", "Badminton")
        customer = _make_user(db, "+919900000715", "user")
        slot = _make_slot(db, facility.id, slot_date, start_time, end_time)
        booking = Booking(
            booking_code="REM0000001",
            user_id=customer.id,
            slot_id=slot.id,
            facility_id=facility.id,
            venue_id=venue.id,
            slot_date=slot_date,
            start_time=start_time,
            customer_name="Guest",
            customer_phone="+919900000715",
            booking_source="WEB",
            amount_paise=0,
            status="confirmed",
            payment_method="PAY_AT_VENUE",
            payment_status="PAID",
            created_at=utc_now(),
        )
        db.add(booking)
        db.commit()
        db.refresh(booking)
        booking_id = booking.id

    with TestingSessionLocal() as db:
        sent = reminder_service.process_upcoming_reminders(db)
    assert sent == 1

    with TestingSessionLocal() as db:
        row = db.get(Booking, booking_id)
        assert row is not None
        assert row.reminder_sent_at is not None

    with TestingSessionLocal() as db:
        sent_again = reminder_service.process_upcoming_reminders(db)
    assert sent_again == 0
