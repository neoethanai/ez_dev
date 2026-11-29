from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

IST = ZoneInfo("Asia/Kolkata")


def _today() -> date:
    return datetime.now(IST).date()


def _register_owner(client: TestClient, phone: str) -> str:
    request = client.post("/auth/otp/request", json={"phone": phone, "role": "owner"})
    assert request.status_code == 200, request.text
    verify = client.post(
        "/auth/otp/verify", json={"phone": phone, "code": request.json()["otp"]}
    )
    assert verify.status_code == 200, verify.text
    return str(verify.json()["access_token"])


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_paid_venue(client: TestClient, token: str) -> int:
    created = client.post(
        "/venues",
        json={
            "name": "Schedule Court",
            "address": "1 Main Road",
            "city": "Pune",
            "contact_phone": "+919911110001",
        },
        headers=_headers(token),
    )
    assert created.status_code == 201, created.text
    venue_id = int(created.json()["id"])
    payment = client.post(
        f"/venues/{venue_id}/pay-registration", headers=_headers(token)
    )
    assert payment.status_code == 201, payment.text
    confirmed = client.post(
        f"/payments/mock-confirm/{payment.json()['gateway_order_id']}"
    )
    assert confirmed.status_code == 200, confirmed.text
    return venue_id


def _add_facility(
    client: TestClient, token: str, venue_id: int, name: str, category: str = "Court"
) -> int:
    created = client.post(
        f"/venues/{venue_id}/facilities",
        json={
            "name": name,
            "sport_or_category": "Badminton",
            "category": category,
            "is_paid_booking": True,
            "price_per_slot_paise": 50000,
            "slot_duration_minutes": 60,
        },
        headers=_headers(token),
    )
    assert created.status_code == 201, created.text
    return int(created.json()["id"])


def _generate(
    client: TestClient,
    token: str,
    facility_id: int,
    start: date,
    end: date,
    **extra: object,
):
    body: dict[str, object] = {
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "open_time": "09:00",
        "close_time": "10:00",
    }
    body.update(extra)
    return client.post(
        f"/facilities/{facility_id}/slots/generate",
        json=body,
        headers=_headers(token),
    )


def _overview(
    client: TestClient, token: str, venue_id: int, facility_id: int, days: int = 30
):
    return client.get(
        f"/api/v1/venues/{venue_id}/facilities/{facility_id}/schedule-overview",
        params={"days": days},
        headers=_headers(token),
    )


def test_bulk_actions_write_schedule_logs(client: TestClient) -> None:
    token = _register_owner(client, "+919922220001")
    venue_id = _create_paid_venue(client, token)
    facility_id = _add_facility(client, token, venue_id, "Court 1")
    today = _today()

    generated = _generate(
        client,
        token,
        facility_id,
        today,
        today + timedelta(days=3),
        skip_weekdays=[2],
        weekend_price=60000,
    )
    assert generated.status_code == 201, generated.text
    assert generated.json()["created_count"] > 0

    overview = _overview(client, token, venue_id, facility_id)
    assert overview.status_code == 200, overview.text
    logs = overview.json()["recent_logs"]
    assert len(logs) == 1
    assert logs[0]["action_type"] == "SLOTS_GENERATED"
    assert "09:00–10:00" in logs[0]["summary"]
    assert "Off: Wed" in logs[0]["summary"]
    assert "Weekend ₹600" in logs[0]["summary"]

    priced = client.post(
        f"/api/v1/owner/facilities/{facility_id}/slots/bulk-price",
        json={
            "start_date": today.isoformat(),
            "end_date": (today + timedelta(days=2)).isoformat(),
            "price_paise": 75000,
        },
        headers=_headers(token),
    )
    assert priced.status_code == 200, priced.text
    assert priced.json()["updated_count"] > 0

    blocked = client.post(
        f"/api/v1/owner/facilities/{facility_id}/slots/block-range",
        json={
            "start_date": (today + timedelta(days=1)).isoformat(),
            "end_date": (today + timedelta(days=2)).isoformat(),
            "reason": "Diwali Maintenance",
        },
        headers=_headers(token),
    )
    assert blocked.status_code == 200, blocked.text
    assert blocked.json()["updated_count"] > 0

    logs = _overview(client, token, venue_id, facility_id).json()["recent_logs"]
    actions = [log["action_type"] for log in logs]
    assert actions[:3] == ["HOLIDAY_BLOCKED", "PRICE_UPDATED", "SLOTS_GENERATED"]
    assert logs[0]["summary"] == "Blocked: Diwali Maintenance"
    assert logs[1]["summary"] == "₹750"


def test_schedule_overview_coverage_alert_levels_and_holidays(client: TestClient) -> None:
    token = _register_owner(client, "+919922220002")
    venue_id = _create_paid_venue(client, token)
    month = _add_facility(client, token, venue_id, "Court 30d")
    week = _add_facility(client, token, venue_id, "Court 7d")
    empty = _add_facility(client, token, venue_id, "Court empty")
    beyond = _add_facility(client, token, venue_id, "Court 45d", category="Turf")
    today = _today()

    assert _generate(client, token, month, today, today + timedelta(days=30)).status_code == 201
    assert _generate(client, token, week, today, today + timedelta(days=7)).status_code == 201
    assert _generate(client, token, beyond, today, today + timedelta(days=45)).status_code == 201

    month_view = _overview(client, token, venue_id, month).json()
    assert month_view["coverage_start"] == today.isoformat()
    assert month_view["coverage_end"] == (today + timedelta(days=30)).isoformat()
    assert month_view["days_remaining"] == 30
    assert month_view["expiry_alert_level"] == "warning"
    assert len(month_view["daily_status"]) == 30
    first_day = month_view["daily_status"][0]
    assert first_day["date"] == today.isoformat()
    assert first_day["available_count"] == 1
    assert first_day["booked_count"] == 0
    assert first_day["blocked_count"] == 0
    assert first_day["min_price_paise"] == 50000
    assert first_day["max_price_paise"] == 50000
    assert first_day["block_reason"] is None

    week_view = _overview(client, token, venue_id, week).json()
    assert week_view["days_remaining"] == 7
    assert week_view["expiry_alert_level"] == "urgent"

    empty_view = _overview(client, token, venue_id, empty).json()
    assert empty_view["coverage_start"] is None
    assert empty_view["coverage_end"] is None
    assert empty_view["days_remaining"] == 0
    assert empty_view["expiry_alert_level"] == "expired"
    assert all(day["available_count"] == 0 for day in empty_view["daily_status"])

    beyond_view = _overview(client, token, venue_id, beyond).json()
    assert beyond_view["days_remaining"] == 45
    assert beyond_view["expiry_alert_level"] == "ok"

    blocked = client.post(
        f"/api/v1/owner/facilities/{month}/slots/block-range",
        json={
            "start_date": (today + timedelta(days=1)).isoformat(),
            "end_date": (today + timedelta(days=2)).isoformat(),
            "reason": "Diwali Maintenance",
        },
        headers=_headers(token),
    )
    assert blocked.status_code == 200, blocked.text
    assert blocked.json()["updated_count"] == 2

    holiday_view = _overview(client, token, venue_id, month, days=5).json()
    assert len(holiday_view["daily_status"]) == 5
    assert holiday_view["daily_status"][1]["blocked_count"] == 1
    assert holiday_view["daily_status"][1]["block_reason"] == "Diwali Maintenance"
    assert holiday_view["daily_status"][2]["blocked_count"] == 1
    assert holiday_view["upcoming_holidays"] == [
        {
            "date_from": (today + timedelta(days=1)).isoformat(),
            "date_to": (today + timedelta(days=2)).isoformat(),
            "reason": "Diwali Maintenance",
            "blocked_slots_count": 2,
        }
    ]


def test_schedule_alerts_include_only_expiring_facilities(client: TestClient) -> None:
    token = _register_owner(client, "+919922220003")
    venue_id = _create_paid_venue(client, token)
    month = _add_facility(client, token, venue_id, "Court 30d")
    week = _add_facility(client, token, venue_id, "Court 7d")
    empty = _add_facility(client, token, venue_id, "Court empty")
    beyond = _add_facility(client, token, venue_id, "Court 45d", category="Turf")
    today = _today()

    assert _generate(client, token, month, today, today + timedelta(days=30)).status_code == 201
    assert _generate(client, token, week, today, today + timedelta(days=7)).status_code == 201
    assert _generate(client, token, beyond, today, today + timedelta(days=45)).status_code == 201

    response = client.get(
        f"/api/v1/venues/{venue_id}/schedule-alerts", headers=_headers(token)
    )
    assert response.status_code == 200, response.text
    alerts = {item["facility_id"]: item for item in response.json()}
    assert set(alerts) == {month, week, empty}
    assert alerts[month]["days_remaining"] == 30
    assert alerts[month]["expiry_alert_level"] == "warning"
    assert alerts[week]["days_remaining"] == 7
    assert alerts[week]["expiry_alert_level"] == "urgent"
    assert alerts[empty]["days_remaining"] == 0
    assert alerts[empty]["expiry_alert_level"] == "expired"
    assert all(item["venue_id"] == venue_id for item in alerts.values())


def test_unblock_range_restores_slots_and_logs_change(client: TestClient) -> None:
    token = _register_owner(client, "+919922220004")
    venue_id = _create_paid_venue(client, token)
    facility_id = _add_facility(client, token, venue_id, "Court 1")
    today = _today()
    assert _generate(client, token, facility_id, today, today + timedelta(days=3)).status_code == 201

    blocked = client.post(
        f"/api/v1/owner/facilities/{facility_id}/slots/block-range",
        json={
            "start_date": (today + timedelta(days=1)).isoformat(),
            "end_date": (today + timedelta(days=2)).isoformat(),
            "reason": "Diwali Maintenance",
        },
        headers=_headers(token),
    )
    assert blocked.status_code == 200, blocked.text

    unblocked = client.post(
        f"/api/v1/venues/{venue_id}/facilities/{facility_id}/unblock-range",
        json={
            "date_from": (today + timedelta(days=1)).isoformat(),
            "date_to": (today + timedelta(days=1)).isoformat(),
        },
        headers=_headers(token),
    )
    assert unblocked.status_code == 200, unblocked.text
    assert unblocked.json()["updated_count"] == 1

    view = _overview(client, token, venue_id, facility_id, days=4).json()
    assert view["daily_status"][1]["blocked_count"] == 0
    assert view["daily_status"][1]["available_count"] == 1
    assert view["daily_status"][2]["blocked_count"] == 1
    assert view["recent_logs"][0]["action_type"] == "HOLIDAY_UNBLOCKED"
    assert view["recent_logs"][0]["summary"] == "Unblocked: Diwali Maintenance"

    invalid = client.post(
        f"/api/v1/venues/{venue_id}/facilities/{facility_id}/unblock-range",
        json={
            "date_from": (today + timedelta(days=2)).isoformat(),
            "date_to": today.isoformat(),
        },
        headers=_headers(token),
    )
    assert invalid.status_code == 422


def test_apply_to_category_updates_every_active_unit(client: TestClient) -> None:
    token = _register_owner(client, "+919922220005")
    venue_id = _create_paid_venue(client, token)
    courts = [
        _add_facility(client, token, venue_id, f"Court {index}") for index in range(1, 4)
    ]
    turf = _add_facility(client, token, venue_id, "Turf 1", category="Turf")
    today = _today()

    generated = _generate(
        client,
        token,
        courts[0],
        today,
        today + timedelta(days=3),
        apply_to_category=True,
    )
    assert generated.status_code == 201, generated.text
    assert generated.json()["created_count"] == 12
    for facility_id in courts:
        overview = _overview(client, token, venue_id, facility_id).json()
        assert overview["days_remaining"] == 3
        assert overview["recent_logs"][0]["action_type"] == "SLOTS_GENERATED"
    assert _overview(client, token, venue_id, turf).json()["recent_logs"] == []

    priced = client.post(
        f"/api/v1/owner/facilities/{courts[0]}/slots/bulk-price?apply_to_category=true",
        json={
            "start_date": today.isoformat(),
            "end_date": (today + timedelta(days=3)).isoformat(),
            "price_paise": 75000,
        },
        headers=_headers(token),
    )
    assert priced.status_code == 200, priced.text
    assert priced.json()["updated_count"] == 12
    for facility_id in courts:
        slots = client.get(
            f"/facilities/{facility_id}/slots", params={"slot_date": today.isoformat()}
        ).json()
        assert slots and all(slot["effective_price_paise"] == 75000 for slot in slots)
        assert (
            _overview(client, token, venue_id, facility_id).json()["recent_logs"][0][
                "action_type"
            ]
            == "PRICE_UPDATED"
        )

    blocked = client.post(
        f"/api/v1/owner/facilities/{courts[0]}/slots/block-range",
        json={
            "start_date": today.isoformat(),
            "end_date": today.isoformat(),
            "reason": "Diwali Maintenance",
            "apply_to_category": True,
        },
        headers=_headers(token),
    )
    assert blocked.status_code == 200, blocked.text
    assert blocked.json()["updated_count"] == 3
    for facility_id in courts:
        overview = _overview(client, token, venue_id, facility_id).json()
        assert overview["daily_status"][0]["blocked_count"] == 1
        assert overview["recent_logs"][0]["action_type"] == "HOLIDAY_BLOCKED"
    assert _overview(client, token, venue_id, turf).json()["daily_status"][0]["blocked_count"] == 0
