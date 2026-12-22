from datetime import date, datetime, timedelta, time, timezone
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, quote, urlparse
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.config import settings
from app.models.booking import Booking
from app.models.slot import Slot
from app.models.venue import CustomerFollowUpLog, Venue
from app.services import venue_service
from tests.conftest import TestingSessionLocal

IST = ZoneInfo("Asia/Kolkata")


def _ist_today() -> date:
    return datetime.now(IST).date()


def _register(client: TestClient, phone: str, role: str = "owner") -> str:
    otp = client.post("/auth/otp/request", json={"phone": phone, "role": role})
    assert otp.status_code == 200, otp.text
    verify = client.post(
        "/auth/otp/verify", json={"phone": phone, "code": otp.json()["otp"]}
    )
    assert verify.status_code == 200, verify.text
    return str(verify.json()["access_token"])


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _setup_venue(
    client: TestClient, owner_phone: str = "+918000000001"
) -> tuple[dict[str, str], dict[str, Any], int, int]:
    token = _register(client, owner_phone)
    headers = _headers(token)
    created = client.post(
        "/venues",
        json={"name": "Follow-Up Turf", "address": "12 Main Road", "city": "Pune"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    venue = dict(created.json())
    venue_id = int(venue["id"])
    payment = client.post(f"/venues/{venue_id}/pay-registration", headers=headers)
    assert payment.status_code == 201, payment.text
    confirmed = client.post(f"/payments/mock-confirm/{payment.json()['gateway_order_id']}")
    assert confirmed.status_code == 200, confirmed.text
    facility = client.post(
        f"/venues/{venue_id}/facilities",
        json={
            "name": "Court 1",
            "sport_or_category": "Badminton",
            "is_paid_booking": False,
            "price_per_slot_paise": 0,
            "slot_duration_minutes": 60,
        },
        headers=headers,
    )
    assert facility.status_code == 201, facility.text
    with TestingSessionLocal() as db:
        owner_id = int(
            db.execute(select(Venue.owner_id).where(Venue.id == venue_id)).scalar_one()
        )
    return headers, venue, venue_id, owner_id


def _seed_booking(
    db: Any,
    venue_id: int,
    facility_id: int,
    user_id: int,
    slot_date: date,
    phone: str,
    name: str,
    status: str = "confirmed",
    source: str = "web",
) -> int:
    used = int(
        db.scalar(
            select(func.count(Slot.id)).where(
                Slot.facility_id == facility_id, Slot.slot_date == slot_date
            )
        )
        or 0
    )
    hour = 6 + (used % 14)
    slot = Slot(
        facility_id=facility_id,
        slot_date=slot_date,
        start_time=time(hour=hour),
        end_time=time(hour=hour + 1),
        status="booked",
    )
    db.add(slot)
    db.flush()
    booking = Booking(
        booking_code=f"FU{slot.id:08d}",
        user_id=user_id,
        slot_id=slot.id,
        facility_id=facility_id,
        venue_id=venue_id,
        slot_date=slot_date,
        start_time=slot.start_time,
        customer_name=name,
        customer_phone=phone,
        booking_source=source,
        amount_paise=0,
        status=status,
        payment_status="PAID",
        created_at=datetime.now(timezone.utc),
    )
    db.add(booking)
    db.commit()
    return int(booking.id)


# ---------- UNIT TESTS ----------


def test_placeholder_rendering_and_default_template_merge() -> None:
    rendered = venue_service.render_followup_template(
        "Hi {name} at {venue}, {visits}: {link} {unknown}",
        {
            "name": "Aarav",
            "venue": "Follow-Up Turf",
            "visits": "2nd Visit",
            "link": "https://wa.me/919999999999?text=Hi",
        },
    )
    assert rendered == (
        "Hi Aarav at Follow-Up Turf, 2nd Visit: "
        "https://wa.me/919999999999?text=Hi {unknown}"
    )

    defaults = venue_service.effective_followup_templates(
        SimpleNamespace(followup_templates_json=None)  # type: ignore[arg-type]
    )
    assert set(defaults) == {
        "first_visit",
        "milestone_visit",
        "recall_due",
        "no_show_recovery",
    }
    assert "{visits}" in defaults["milestone_visit"]
    assert "{link}" in defaults["recall_due"]

    overridden = venue_service.effective_followup_templates(
        SimpleNamespace(  # type: ignore[arg-type]
            followup_templates_json='{"first_visit": "Custom {name}"}'
        )
    )
    assert overridden["first_visit"] == "Custom {name}"
    assert overridden["no_show_recovery"] == defaults["no_show_recovery"]

    assert [venue_service._ordinal_visit(n) for n in (1, 2, 3, 4, 11, 21)] == [
        "1st Visit",
        "2nd Visit",
        "3rd Visit",
        "4th Visit",
        "11th Visit",
        "21st Visit",
    ]


# ---------- API ROUTE TESTS ----------


def test_custom_template_renders_placeholders_and_customer_wa_me_link(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Business number must be used for venue deep links; owner number must never appear.
    monkeypatch.setattr(settings, "WHATSAPP_BUSINESS_NUMBER", "+91 77777-00001")
    headers, venue, venue_id, owner_id = _setup_venue(client, "+918000000011")
    yesterday = _ist_today() - timedelta(days=1)
    with TestingSessionLocal() as db:
        _seed_booking(
            db, venue_id, 1, owner_id, yesterday, "+919876500011", "Ananya"
        )

    custom = "Hello {name}! {visits} at {venue}. Rebook: {link} {unknown}"
    recall = client.put(
        f"/api/v1/venues/{venue_id}/followup-settings",
        headers=headers,
        json={"followup_recall_days": 30},
    )
    assert recall.status_code == 200, recall.text
    saved = client.put(
        f"/api/v1/venues/{venue_id}/followup-settings",
        headers=headers,
        json={"followup_templates": {"first_visit": custom}},
    )
    assert saved.status_code == 200, saved.text
    saved_data = saved.json()
    assert saved_data["followup_recall_days"] == 30  # Templates-only save keeps the interval.
    assert saved_data["followup_templates"]["first_visit"] == custom
    assert (
        saved_data["followup_templates"]["recall_due"]
        == venue_service.DEFAULT_FOLLOWUP_TEMPLATES["recall_due"]
    )

    response = client.get(f"/api/v1/venues/{venue_id}/followups", headers=headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["due_count"] == 1
    item = payload["items"][0]
    assert item["customer_name"] == "Ananya"
    assert item["customer_phone"] == "+919876500011"
    assert item["milestone_label"] == "1st Visit"

    qr_text = f"Hi {venue['name']} ({venue['venue_code']})"
    encoded_qr = quote(qr_text, safe="-_.!~*'()")
    expected_qr = "https://wa.me/917777700001?text=" + encoded_qr
    assert expected_qr in item["message"]
    assert "918000000011" not in item["message"]  # owner phone must never leak
    assert "{unknown}" in item["message"]  # Only supported placeholders are replaced.

    parsed = urlparse(item["whatsapp_link"])
    assert parsed.path == "/919876500011"
    assert parse_qs(parsed.query)["text"][0] == item["message"]


def test_first_second_and_third_visit_milestones(client: TestClient) -> None:
    headers, _, venue_id, owner_id = _setup_venue(client, "+918000000021")
    today = _ist_today()
    yesterday = today - timedelta(days=1)
    profiles = [
        ("+919000100001", "First", 1, "first_visit", "1st Visit"),
        ("+919000100002", "Second", 2, "milestone_visit", "2nd Visit"),
        ("+919000100003", "Third", 3, "milestone_visit", "3rd Visit"),
    ]
    with TestingSessionLocal() as db:
        for phone, name, visits, _, _ in profiles:
            for days_ago in range(visits - 1, 0, -1):
                _seed_booking(
                    db, venue_id, 1, owner_id, today - timedelta(days=days_ago + 1),
                    phone, name,
                )
            _seed_booking(db, venue_id, 1, owner_id, yesterday, phone, name)

    response = client.get(f"/api/v1/venues/{venue_id}/followups", headers=headers)
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert response.json()["due_count"] == 3
    for phone, name, visits, trigger, label in profiles:
        item = next(row for row in items if row["customer_phone"] == phone)
        assert item["customer_name"] == name
        assert item["trigger_type"] == trigger
        assert item["milestone_label"] == label
        assert item["total_completed_visits"] == visits
        assert item["last_visit_date"] == yesterday.isoformat()


def test_recall_threshold_and_upcoming_booking_suppression(client: TestClient) -> None:
    headers, _, venue_id, owner_id = _setup_venue(client, "+918000000031")
    today = _ist_today()
    with TestingSessionLocal() as db:
        _seed_booking(
            db, venue_id, 1, owner_id, today - timedelta(days=15),
            "+919000200001", "FifteenDays",
        )
        _seed_booking(
            db, venue_id, 1, owner_id, today - timedelta(days=14),
            "+919000200002", "FourteenDays",
        )
        _seed_booking(
            db, venue_id, 1, owner_id, today - timedelta(days=30),
            "+919000200003", "Upcoming",
        )
        _seed_booking(
            db, venue_id, 1, owner_id, today + timedelta(days=2),
            "+919000200003", "Upcoming",
        )

    def due_phones() -> set[str]:
        response = client.get(f"/api/v1/venues/{venue_id}/followups", headers=headers)
        assert response.status_code == 200, response.text
        return {
            row["customer_phone"]
            for row in response.json()["items"]
            if row["trigger_type"] == "recall_due"
        }

    assert due_phones() == {"+919000200001"}
    assert client.put(
        f"/api/v1/venues/{venue_id}/followup-settings",
        headers=headers,
        json={"followup_recall_days": 7},
    ).status_code == 200
    assert due_phones() == {"+919000200001", "+919000200002"}


def test_no_show_recovery_within_three_days_and_newer_confirmed_guard(
    client: TestClient,
) -> None:
    headers, _, venue_id, owner_id = _setup_venue(client, "+918000000041")
    today = _ist_today()
    with TestingSessionLocal() as db:
        _seed_booking(
            db, venue_id, 1, owner_id, today - timedelta(days=1),
            "+919000300001", "NoShow", status="NO_SHOW",
        )
        _seed_booking(
            db, venue_id, 1, owner_id, today - timedelta(days=2),
            "+919000300002", "Recovered", status="CANCELLED",
        )
        _seed_booking(
            db, venue_id, 1, owner_id, today - timedelta(days=1),
            "+919000300002", "Recovered",
        )
        _seed_booking(
            db, venue_id, 1, owner_id, today - timedelta(days=5),
            "+919000300003", "OldCancellation", status="CANCELLED",
        )

    response = client.get(f"/api/v1/venues/{venue_id}/followups", headers=headers)
    assert response.status_code == 200, response.text
    recovery = [
        row
        for row in response.json()["items"]
        if row["trigger_type"] == "no_show_recovery"
    ]
    assert [row["customer_phone"] for row in recovery] == ["+919000300001"]
    assert "NO_SHOW" in recovery[0]["trigger_reason"]


def test_sent_today_and_active_snooze_clear_the_queue(client: TestClient) -> None:
    headers, _, venue_id, owner_id = _setup_venue(client, "+918000000051")
    yesterday = _ist_today() - timedelta(days=1)
    with TestingSessionLocal() as db:
        _seed_booking(db, venue_id, 1, owner_id, yesterday, "+919000400001", "Sent")
        _seed_booking(db, venue_id, 1, owner_id, yesterday, "+919000400002", "Snoozed")

    sent = client.post(
        f"/api/v1/venues/{venue_id}/followups/log",
        headers=headers,
        json={
            "customer_phone": "+919000400001",
            "trigger_type": "first_visit",
            "status": "sent",
        },
    )
    assert sent.status_code == 200, sent.text
    assert sent.json()["status"] == "sent"
    assert sent.json()["snooze_until"] is None

    snoozed = client.post(
        f"/api/v1/venues/{venue_id}/followups/log",
        headers=headers,
        json={
            "customer_phone": "9000400002",
            "trigger_type": "first_visit",
            "status": "snoozed",
        },
    )
    assert snoozed.status_code == 200, snoozed.text
    assert snoozed.json()["customer_phone"] == "+919000400002"
    assert snoozed.json()["snooze_until"] is not None

    empty = client.get(f"/api/v1/venues/{venue_id}/followups", headers=headers)
    assert empty.status_code == 200, empty.text
    assert empty.json()["due_count"] == 0

    with TestingSessionLocal() as db:
        logs = db.execute(
            select(CustomerFollowUpLog).where(CustomerFollowUpLog.venue_id == venue_id)
        ).scalars().all()
        assert {log.customer_phone for log in logs} == {
            "+919000400001", "+919000400002"
        }
        for log in logs:
            if log.status == "sent":
                log.created_at = datetime.now(timezone.utc) - timedelta(days=1)
            else:
                log.snooze_until = datetime.now(timezone.utc) - timedelta(hours=1)
        db.commit()

    restored = client.get(f"/api/v1/venues/{venue_id}/followups", headers=headers)
    assert restored.status_code == 200, restored.text
    assert {row["customer_phone"] for row in restored.json()["items"]} == {
        "+919000400001", "+919000400002"
    }


def test_assigned_staff_can_use_followups_but_other_owner_cannot(
    client: TestClient,
) -> None:
    headers, _, venue_id, owner_id = _setup_venue(client, "+918000000061")
    yesterday = _ist_today() - timedelta(days=1)
    with TestingSessionLocal() as db:
        _seed_booking(db, venue_id, 1, owner_id, yesterday, "+919000500001", "StaffVisit")

    assigned = client.post(
        f"/api/v1/owner/venues/{venue_id}/staff",
        headers=headers,
        json={"staff_name": "Counter Staff", "staff_phone": "+918000000062"},
    )
    assert assigned.status_code == 201, assigned.text
    staff_otp = client.post(
        "/auth/otp/request", json={"phone": "+918000000062", "role": "user"}
    )
    assert staff_otp.status_code == 200, staff_otp.text
    staff_login = client.post(
        "/auth/otp/verify",
        json={"phone": "+918000000062", "code": staff_otp.json()["otp"]},
    )
    assert staff_login.json()["role"] == "staff"
    staff_headers = _headers(str(staff_login.json()["access_token"]))

    staff_queue = client.get(
        f"/api/v1/venues/{venue_id}/followups", headers=staff_headers
    )
    assert staff_queue.status_code == 200, staff_queue.text
    assert staff_queue.json()["due_count"] == 1
    assert client.put(
        f"/api/v1/venues/{venue_id}/followup-settings",
        headers=staff_headers,
        json={"followup_recall_days": 30},
    ).status_code == 200
    assert client.post(
        f"/api/v1/venues/{venue_id}/followups/log",
        headers=staff_headers,
        json={
            "customer_phone": "+919000500001",
            "trigger_type": "first_visit",
            "status": "snoozed",
        },
    ).status_code == 200

    other_headers = _headers(_register(client, "+918000000063"))
    denied = client.get(
        f"/api/v1/venues/{venue_id}/followups", headers=other_headers
    )
    assert denied.status_code == 404


def test_completed_today_history_uses_ist_day_and_includes_names(client: TestClient) -> None:
    headers, _, venue_id, owner_id = _setup_venue(client, "+918000000071")
    yesterday = _ist_today() - timedelta(days=1)
    ist_midnight = datetime.combine(_ist_today(), time.min, tzinfo=IST)
    with TestingSessionLocal() as db:
        _seed_booking(db, venue_id, 1, owner_id, yesterday, "+919000600001", "SentToday")
        _seed_booking(db, venue_id, 1, owner_id, yesterday, "+919000600002", "SnoozedToday")
        _seed_booking(db, venue_id, 1, owner_id, yesterday, "+919000600003", "OldLog")
        _seed_booking(db, venue_id, 1, owner_id, yesterday, "+919000600005", "BeforeMidnight")
        for phone, created_at in (
            ("+919000600003", datetime.now(timezone.utc) - timedelta(days=1)),
            ("+919000600005", (ist_midnight - timedelta(seconds=1)).astimezone(timezone.utc)),
        ):
            db.add(
                CustomerFollowUpLog(
                    venue_id=venue_id,
                    customer_phone=phone,
                    trigger_type="first_visit",
                    status="sent",
                    created_at=created_at,
                )
            )
        # A log exactly at IST midnight belongs to today, even with no booking.
        db.add(
            CustomerFollowUpLog(
                venue_id=venue_id,
                customer_phone="+919000600004",
                trigger_type="recall_due",
                status="sent",
                created_at=ist_midnight.astimezone(timezone.utc),
            )
        )
        db.commit()

    sent = client.post(
        f"/api/v1/venues/{venue_id}/followups/log",
        headers=headers,
        json={
            "customer_phone": "+919000600001",
            "trigger_type": "first_visit",
            "status": "sent",
        },
    )
    assert sent.status_code == 200, sent.text
    snoozed = client.post(
        f"/api/v1/venues/{venue_id}/followups/log",
        headers=headers,
        json={
            "customer_phone": "+919000600002",
            "trigger_type": "first_visit",
            "status": "snoozed",
            "snooze_days": 7,
        },
    )
    assert snoozed.status_code == 200, snoozed.text

    response = client.get(f"/api/v1/venues/{venue_id}/followups", headers=headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    # Yesterday's/before-midnight sends no longer suppress the queue.
    assert payload["due_count"] == 2

    history = payload["completed_today"]
    by_phone = {row["customer_phone"]: row for row in history}
    assert set(by_phone) == {
        "+919000600001",
        "+919000600002",
        "+919000600004",
    }
    assert by_phone["+919000600001"]["id"] == sent.json()["id"]
    assert by_phone["+919000600001"]["customer_name"] == "SentToday"
    assert by_phone["+919000600001"]["trigger_type"] == "first_visit"
    assert by_phone["+919000600001"]["status"] == "sent"
    assert by_phone["+919000600001"]["snooze_until"] is None
    assert by_phone["+919000600002"]["id"] == snoozed.json()["id"]
    assert by_phone["+919000600002"]["customer_name"] == "SnoozedToday"
    assert by_phone["+919000600002"]["status"] == "snoozed"
    assert by_phone["+919000600002"]["snooze_until"] is not None
    assert by_phone["+919000600004"]["customer_name"] == "Customer"
    assert by_phone["+919000600004"]["trigger_type"] == "recall_due"
    day_start = ist_midnight.astimezone(timezone.utc)
    day_end = (ist_midnight + timedelta(days=1)).astimezone(timezone.utc)
    for row in history:
        created_at = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
        assert created_at.tzinfo is not None
        assert day_start <= created_at < day_end


def test_undo_followup_log_restores_due_queue_for_owner_and_staff(client: TestClient) -> None:
    headers, _, venue_id, owner_id = _setup_venue(client, "+918000000081")
    yesterday = _ist_today() - timedelta(days=1)
    with TestingSessionLocal() as db:
        _seed_booking(db, venue_id, 1, owner_id, yesterday, "+919000700001", "Undo Me")

    logged = client.post(
        f"/api/v1/venues/{venue_id}/followups/log",
        headers=headers,
        json={
            "customer_phone": "+919000700001",
            "trigger_type": "first_visit",
            "status": "snoozed",
        },
    )
    assert logged.status_code == 200, logged.text
    log_id = int(logged.json()["id"])

    before = client.get(f"/api/v1/venues/{venue_id}/followups", headers=headers)
    assert before.json()["due_count"] == 0
    assert [row["id"] for row in before.json()["completed_today"]] == [log_id]

    deleted = client.delete(
        f"/api/v1/venues/{venue_id}/followups/log/{log_id}", headers=headers
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["id"] == log_id

    after = client.get(f"/api/v1/venues/{venue_id}/followups", headers=headers)
    assert after.json()["due_count"] == 1
    assert after.json()["completed_today"] == []
    assert client.delete(
        f"/api/v1/venues/{venue_id}/followups/log/{log_id}", headers=headers
    ).status_code == 404

    re_logged = client.post(
        f"/api/v1/venues/{venue_id}/followups/log",
        headers=headers,
        json={
            "customer_phone": "+919000700001",
            "trigger_type": "first_visit",
            "status": "sent",
        },
    )
    assert re_logged.status_code == 200, re_logged.text
    re_log_id = int(re_logged.json()["id"])
    other_headers = _headers(_register(client, "+918000000082"))
    denied = client.delete(
        f"/api/v1/venues/{venue_id}/followups/log/{re_log_id}", headers=other_headers
    )
    assert denied.status_code == 404

    assigned = client.post(
        f"/api/v1/owner/venues/{venue_id}/staff",
        headers=headers,
        json={"staff_name": "Counter Staff", "staff_phone": "+918000000083"},
    )
    assert assigned.status_code == 201, assigned.text
    staff_otp = client.post(
        "/auth/otp/request", json={"phone": "+918000000083", "role": "user"}
    )
    assert staff_otp.status_code == 200, staff_otp.text
    staff_login = client.post(
        "/auth/otp/verify",
        json={"phone": "+918000000083", "code": staff_otp.json()["otp"]},
    )
    staff_headers = _headers(str(staff_login.json()["access_token"]))
    staff_delete = client.delete(
        f"/api/v1/venues/{venue_id}/followups/log/{re_log_id}", headers=staff_headers
    )
    assert staff_delete.status_code == 200, staff_delete.text

def test_followup_venue_link_uses_business_number_not_owner_phone(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "WHATSAPP_BUSINESS_NUMBER", "919999888877")
    headers, venue, venue_id, owner_id = _setup_venue(client, "+918000000091")
    yesterday = _ist_today() - timedelta(days=1)
    with TestingSessionLocal() as db:
        _seed_booking(db, venue_id, 1, owner_id, yesterday, "+919876500099", "Guest")

    response = client.get(f"/api/v1/venues/{venue_id}/followups", headers=headers)
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert len(items) == 1
    msg = items[0]["message"]
    # venue deep link embedded in the message must point to EzziBook business number
    assert "https://wa.me/919999888877?text=" in msg
    # owner's personal number must never appear
    assert "918000000091" not in msg
    assert "8000000091" not in msg
