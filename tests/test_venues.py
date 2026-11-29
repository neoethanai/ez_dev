from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import settings
from app.models.user import User
from app.models.venue import AdminAuditLog, Venue
from app.services import whatsapp_service
from tests.conftest import TestingSessionLocal


FACILITY_PAYLOAD: dict[str, Any] = {
    "name": "Turf A",
    "sport_or_category": "Football",
    "is_paid_booking": True,
    "price_per_slot_paise": 50000,
    "slot_duration_minutes": 60,
}


def _register(client: TestClient, phone: str, role: str = "owner") -> str:
    otp_response = client.post("/auth/otp/request", json={"phone": phone, "role": role})
    assert otp_response.status_code == 200
    verify_response = client.post(
        "/auth/otp/verify",
        json={"phone": phone, "code": otp_response.json()["otp"]},
    )
    assert verify_response.status_code == 200
    return str(verify_response.json()["access_token"])


def _create_venue(
    client: TestClient,
    headers: dict[str, str],
    name: str,
    contact_phone: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": name,
        "address": "12 Main Road",
        "city": "Bengaluru",
    }
    if contact_phone is not None:
        payload["contact_phone"] = contact_phone
    response = client.post("/venues", json=payload, headers=headers)
    assert response.status_code == 201
    return dict(response.json())


def _expected_whatsapp_link(name: str, venue_code: str, digits: str) -> str:
    message = f"Hi {name} ({venue_code})"
    encoded = quote(message, safe="-_.!~*'()")
    return f"https://wa.me/{digits}?text={encoded}"


def _add_facility(
    client: TestClient, headers: dict[str, str], venue_id: int, name: str = "Turf A"
) -> Any:
    return client.post(
        f"/venues/{venue_id}/facilities",
        json={**FACILITY_PAYLOAD, "name": name},
        headers=headers,
    )


def _pay_and_confirm(
    client: TestClient, headers: dict[str, str], venue_id: int, path: str = "pay-registration"
) -> dict[str, Any]:
    payment_response = client.post(f"/venues/{venue_id}/{path}", headers=headers)
    assert payment_response.status_code == 201
    payment = dict(payment_response.json())
    confirm_response = client.post(f"/payments/mock-confirm/{payment['gateway_order_id']}")
    assert confirm_response.status_code == 200
    assert confirm_response.json()["status"] == "paid"
    return payment


def test_owner_can_load_my_venues_and_pricing_info(client: TestClient) -> None:
    """The owner dashboard loads both endpoints on page load without a 500."""
    token = _register(client, "+919999999999")
    headers = {"Authorization": f"Bearer {token}"}
    venue = _create_venue(client, headers, "Owner Dashboard Venue")

    mine = client.get("/venues/mine", headers=headers)
    assert mine.status_code == 200
    assert [item["id"] for item in mine.json()] == [venue["id"]]
    assert mine.json()[0]["venue_code"] == venue["venue_code"]
    assert mine.json()[0]["payout_mode"] == "gateway_direct"

    info = client.get("/venues/pricing-info", headers=headers)
    assert info.status_code == 200
    assert info.json()["pending_venue_count"] == 1
    assert info.json()["venues"][0]["id"] == venue["id"]


def test_first_venue_facility_quota_and_extra_slot_payment(client: TestClient) -> None:
    token = _register(client, "+919999999900")
    headers = {"Authorization": f"Bearer {token}"}

    info = client.get("/venues/pricing-info", headers=headers)
    assert info.status_code == 200
    assert info.json()["current_plan"]["first_venue_paise"] == 150000
    assert info.json()["current_plan"]["extra_facility_paise"] == 50000

    venue = _create_venue(client, headers, "Greenfields Sports Complex")
    assert venue["is_paid_active"] is False
    assert venue["included_facilities_quota"] == 3
    assert venue["paid_extra_facilities"] == 0
    venue_id = int(venue["id"])

    blocked = _add_facility(client, headers, venue_id, "Unpaid Turf")
    assert blocked.status_code == 403

    payment = _pay_and_confirm(client, headers, venue_id)
    assert payment["purpose"] == "owner_venue_registration"
    assert payment["amount_paise"] == 150000

    for index in range(3):
        assert _add_facility(client, headers, venue_id, f"Turf {index + 1}").status_code == 201

    over_quota = _add_facility(client, headers, venue_id, "Fourth Turf")
    assert over_quota.status_code == 402
    quota_detail = over_quota.json()["detail"]
    assert quota_detail["code"] == "FACILITY_QUOTA_EXCEEDED"
    assert quota_detail["message"] == (
        "Category quota reached (3/3). Pay ₹500 to unlock 1 additional facility category."
    )
    assert quota_detail["unlock_price_paise"] == 50000
    assert quota_detail["current_count"] == 3
    assert quota_detail["max_facilities"] == 3

    extra_payment = _pay_and_confirm(client, headers, venue_id, "pay-extra-facility")
    assert extra_payment["purpose"] == "extra_facility_slot"
    assert extra_payment["amount_paise"] == 50000
    assert _add_facility(client, headers, venue_id, "Fourth Turf").status_code == 201

    info = client.get("/venues/pricing-info", headers=headers).json()
    usage = next(item for item in info["venues"] if item["id"] == venue_id)
    assert usage["facility_count"] == 4
    assert usage["included_facilities_quota"] == 3
    assert usage["paid_extra_facilities"] == 1
    assert usage["total_allowed"] == 4
    assert usage["remaining_slots"] == 0

    assert client.post("/users/consent", json={"privacy_policy_version": "v1.0"}, headers=headers).status_code == 200
    assert client.delete("/users/me", headers=headers).status_code == 200
    assert client.get("/venues/mine", headers=headers).status_code == 403


def test_second_venue_uses_additional_price_and_pending_venue_guard(client: TestClient) -> None:
    token = _register(client, "+919999999901")
    headers = {"Authorization": f"Bearer {token}"}

    first = _create_venue(client, headers, "First Venue")
    first_payment = _pay_and_confirm(client, headers, int(first["id"]))
    assert first_payment["amount_paise"] == 150000
    assert first["included_facilities_quota"] == 3

    second = _create_venue(client, headers, "Second Venue")
    assert second["included_facilities_quota"] == 2
    second_payment = _pay_and_confirm(client, headers, int(second["id"]))
    assert second_payment["amount_paise"] == 100000

    third = _create_venue(client, headers, "Third Venue")
    blocked = client.post(
        "/venues",
        json={"name": "Blocked Venue", "address": "12 Main Road", "city": "Bengaluru"},
        headers=headers,
    )
    assert blocked.status_code == 409
    assert blocked.json()["detail"] == "Complete payment for your pending venue before creating another one"

    third_payment = _pay_and_confirm(client, headers, int(third["id"]))
    assert third_payment["amount_paise"] == 100000

    info = client.get("/venues/pricing-info", headers=headers).json()
    assert info["paid_venue_count"] == 3
    assert info["pending_venue_count"] == 0
    assert all(item["included_facilities_quota"] == 2 for item in info["venues"] if item["id"] != first["id"])


def test_admin_scheduled_and_immediate_pricing_notify_owners(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin_phone = "+916666666661"
    owner_phone = "+919999999902"
    monkeypatch.setattr(settings, "ADMIN_PHONE", admin_phone)

    owner_token = _register(client, owner_phone)
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    admin_token = _register(client, admin_phone, "owner")
    admin_headers = {"Authorization": f"Bearer {admin_token}"}

    assert client.get("/admin/pricing", headers=owner_headers).status_code == 403
    overview = client.get("/admin/pricing", headers=admin_headers)
    assert overview.status_code == 200
    assert overview.json()["current_plan"]["first_venue_paise"] == 150000
    assert overview.json()["upcoming_plan"] is None

    sent: list[tuple[str, str]] = []

    def capture_text(phone: str, text: str) -> dict[str, str]:
        sent.append((phone, text))
        return {"status": "stub"}

    monkeypatch.setattr(whatsapp_service, "send_whatsapp_text", capture_text)

    future = datetime.now(timezone.utc) + timedelta(days=2)
    scheduled_payload: dict[str, Any] = {
        "effective_mode": "scheduled",
        "effective_from": future.isoformat(),
        "notice_message": "Heads up: rates change soon",
        "first_venue_paise": 180000,
        "first_venue_included_facilities": 4,
        "additional_venue_paise": 120000,
        "additional_venue_included_facilities": 3,
        "extra_facility_paise": 60000,
    }
    scheduled = client.post("/admin/pricing", json=scheduled_payload, headers=admin_headers)
    assert scheduled.status_code == 200
    scheduled_data = scheduled.json()
    assert scheduled_data["plan"]["notice_message"] == "Heads up: rates change soon"
    assert scheduled_data["current_plan"]["first_venue_paise"] == 150000
    assert scheduled_data["upcoming_plan"]["id"] == scheduled_data["plan"]["id"]
    assert scheduled_data["notified_owners"] == 1
    assert len(sent) == 1
    assert sent[0][0] == owner_phone
    assert "Heads up: rates change soon" in sent[0][1]
    assert "₹1,800" not in sent[0][1]  # rupees are rendered without thousands separators
    assert "₹1800" in sent[0][1]
    assert "₹600" in sent[0][1]

    info = client.get("/venues/pricing-info", headers=owner_headers).json()
    assert info["current_plan"]["first_venue_paise"] == 150000
    assert info["upcoming_plan"]["id"] == scheduled_data["plan"]["id"]
    assert "Heads up: rates change soon" in info["notice_banner"]

    immediate_payload: dict[str, Any] = {
        "effective_mode": "immediate",
        "notice_message": "Effective now",
        "first_venue_paise": 175000,
        "first_venue_included_facilities": 3,
        "additional_venue_paise": 110000,
        "additional_venue_included_facilities": 2,
        "extra_facility_paise": 55000,
    }
    immediate = client.post("/admin/pricing", json=immediate_payload, headers=admin_headers)
    assert immediate.status_code == 200
    immediate_data = immediate.json()
    assert immediate_data["current_plan"]["first_venue_paise"] == 175000
    assert immediate_data["upcoming_plan"] is None

    info = client.get("/venues/pricing-info", headers=owner_headers).json()
    assert info["current_plan"]["first_venue_paise"] == 175000
    assert info["current_plan"]["extra_facility_paise"] == 55000
    assert info["upcoming_plan"] is None
    assert info["notice_banner"] is None
    assert len(sent) == 2

    venue = _create_venue(client, owner_headers, "New Rate Venue")
    payment = _pay_and_confirm(client, owner_headers, int(venue["id"]))
    assert payment["amount_paise"] == 175000


def test_owner_can_update_venue_details_without_changing_code(client: TestClient) -> None:
    token = _register(client, "+919999999910")
    headers = {"Authorization": f"Bearer {token}"}
    venue = _create_venue(client, headers, "Old Venue Name")
    venue_id = int(venue["id"])

    response = client.patch(
        f"/venues/{venue_id}",
        json={
            "name": "Protrader",
            "address": "42 New Road",
            "city": "Pune",
            "latitude": 18.5476,
            "longitude": 73.9135,
        },
        headers=headers,
    )
    assert response.status_code == 200
    updated = response.json()
    assert updated["name"] == "Protrader"
    assert updated["address"] == "42 New Road"
    assert updated["city"] == "Pune"
    assert updated["venue_code"] == venue["venue_code"]

    mine = client.get("/venues/mine", headers=headers).json()
    assert mine[0]["name"] == "Protrader"
    assert mine[0]["venue_code"] == venue["venue_code"]

    other_token = _register(client, "+919999999911")
    forbidden = client.patch(
        f"/venues/{venue_id}", json={"name": "Not Yours"},
        headers={"Authorization": f"Bearer {other_token}"},
    )
    assert forbidden.status_code == 404

    partial = client.patch(f"/venues/{venue_id}", json={"name": "Protrader 2"}, headers=headers)
    assert partial.status_code == 200
    assert partial.json()["address"] == "42 New Road"
    assert partial.json()["venue_code"] == venue["venue_code"]


def test_public_venue_code_exposes_whatsapp_booking_link(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = _register(client, "+919999999912")
    headers = {"Authorization": f"Bearer {token}"}
    venue = _create_venue(client, headers, "WhatsApp Link Venue", "8087616505")
    _pay_and_confirm(client, headers, int(venue["id"]))
    name = str(venue["name"])
    code = str(venue["venue_code"])

    monkeypatch.setattr(settings, "WHATSAPP_BUSINESS_NUMBER", "")
    fallback = client.get(f"/venues/code/{code}")
    assert fallback.status_code == 200
    assert fallback.json()["whatsapp_deep_link"] == _expected_whatsapp_link(
        name, code, "918087616505"
    )

    monkeypatch.setattr(settings, "WHATSAPP_BUSINESS_NUMBER", "+91 9876543210")
    stripped = client.get(f"/venues/code/{code}")
    assert stripped.status_code == 200
    assert stripped.json()["whatsapp_deep_link"] == _expected_whatsapp_link(
        name, code, "919876543210"
    )

    monkeypatch.setattr(settings, "WHATSAPP_BUSINESS_NUMBER", "919876543210")
    configured = client.get(f"/venues/code/{code}")
    assert configured.status_code == 200
    assert configured.json()["whatsapp_deep_link"] == _expected_whatsapp_link(
        name, code, "919876543210"
    )

    monkeypatch.setattr(settings, "WHATSAPP_BUSINESS_NUMBER", "7016094080")
    local_number = client.get(f"/venues/code/{code}")
    assert local_number.status_code == 200
    assert local_number.json()["whatsapp_deep_link"] == _expected_whatsapp_link(
        name, code, "917016094080"
    )


def test_owner_account_erasure_deactivates_owned_venues(client: TestClient) -> None:
    token = _register(client, "+919999999920")
    headers = {"Authorization": f"Bearer {token}"}
    venue = _create_venue(client, headers, "Erased Owner Venue")
    venue_id = int(venue["id"])
    _pay_and_confirm(client, headers, venue_id)

    with TestingSessionLocal() as db:
        active_venue = db.get(Venue, venue_id)
        assert active_venue is not None
        assert active_venue.is_paid_active is True

    assert client.delete("/users/me", headers=headers).status_code == 200

    with TestingSessionLocal() as db:
        erased_venue = db.get(Venue, venue_id)
        assert erased_venue is not None
        assert erased_venue.is_paid_active is False

    assert client.get(f"/venues/code/{venue['venue_code']}").status_code == 404


def test_admin_can_suspend_and_restore_venue_with_audit_log(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin_phone = "+916666666662"
    owner_phone = "+919999999930"
    monkeypatch.setattr(settings, "ADMIN_PHONE", admin_phone)

    owner_headers = {"Authorization": f"Bearer {_register(client, owner_phone)}"}
    admin_headers = {"Authorization": f"Bearer {_register(client, admin_phone, 'owner')}"}

    venue = _create_venue(client, owner_headers, "Moderated Venue")
    venue_id = int(venue["id"])
    _pay_and_confirm(client, owner_headers, venue_id)

    def audit_logs() -> list[AdminAuditLog]:
        with TestingSessionLocal() as db:
            return list(
                db.execute(
                    select(AdminAuditLog).where(
                        AdminAuditLog.target_type == "venue",
                        AdminAuditLog.target_id == venue_id,
                    ).order_by(AdminAuditLog.id)
                ).scalars().all()
            )

    with TestingSessionLocal() as db:
        admin_id = int(
            db.execute(select(User.id).where(User.phone == admin_phone)).scalar_one()
        )

    forbidden = client.patch(
        f"/admin/venues/{venue_id}/status",
        json={"is_paid_active": False, "reason": "Not allowed"},
        headers=owner_headers,
    )
    assert forbidden.status_code == 403

    suspended = client.patch(
        f"/admin/venues/{venue_id}/status",
        json={"is_paid_active": False, "reason": "Safety inspection"},
        headers=admin_headers,
    )
    assert suspended.status_code == 200
    suspended_data = suspended.json()
    assert suspended_data["target_type"] == "venue"
    assert suspended_data["target_id"] == venue_id
    assert suspended_data["action"] == "suspend"
    assert suspended_data["is_paid_active"] is False
    assert suspended_data["upcoming_confirmed_bookings_count"] == 0
    assert client.get(f"/venues/code/{venue['venue_code']}").status_code == 404

    with TestingSessionLocal() as db:
        paused = db.get(Venue, venue_id)
        assert paused is not None
        assert paused.is_paid_active is False
        assert paused.suspension_reason == "Safety inspection"
    logs = audit_logs()
    assert len(logs) == 1
    assert logs[0].admin_id == admin_id
    assert logs[0].action == "suspend"
    assert logs[0].reason == "Safety inspection"

    restored = client.patch(
        f"/admin/venues/{venue_id}/status",
        json={"is_paid_active": True, "reason": "Inspection passed"},
        headers=admin_headers,
    )
    assert restored.status_code == 200
    restored_data = restored.json()
    assert restored_data["action"] == "restore"
    assert restored_data["is_paid_active"] is True
    assert client.get(f"/venues/code/{venue['venue_code']}").status_code == 200

    with TestingSessionLocal() as db:
        active = db.get(Venue, venue_id)
        assert active is not None
        assert active.is_paid_active is True
        assert active.suspension_reason is None
    logs = audit_logs()
    assert [log.action for log in logs] == ["suspend", "restore"]
    assert [log.reason for log in logs] == ["Safety inspection", "Inspection passed"]

    overview = client.get("/admin/overview", headers=admin_headers)
    assert overview.status_code == 200
    actions = overview.json()["recent_actions"]
    assert any(
        action["target_type"] == "venue"
        and action["target_id"] == venue_id
        and action["action"] == "restore"
        for action in actions
    )


def test_admin_overview_pending_payment_and_suspended_venue_states(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin_phone = "+916666666664"
    owner_phone = "+919999999941"
    monkeypatch.setattr(settings, "ADMIN_PHONE", admin_phone)

    admin_headers = {"Authorization": f"Bearer {_register(client, admin_phone, 'owner')}"}
    owner_token = _register(client, owner_phone)
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    assert client.post(
        "/auth/set-password",
        json={"password": "strongpass123", "full_name": "Dhiren"},
        headers=owner_headers,
    ).status_code == 200

    venue = _create_venue(client, owner_headers, "Pending Payment Venue")
    venue_id = int(venue["id"])

    def overview_venue() -> dict[str, Any]:
        overview = client.get("/admin/overview", headers=admin_headers)
        assert overview.status_code == 200
        return next(item for item in overview.json()["venues"] if item["id"] == venue_id)

    pending = overview_venue()
    assert pending["is_paid_active"] is False
    assert pending["suspension_reason"] is None
    assert pending["owner_name"] == "Dhiren"

    blocked = client.patch(
        f"/admin/venues/{venue_id}/status",
        json={"is_paid_active": True, "reason": "Free activation"},
        headers=admin_headers,
    )
    assert blocked.status_code == 409

    _pay_and_confirm(client, owner_headers, venue_id)
    suspended = client.patch(
        f"/admin/venues/{venue_id}/status",
        json={"is_paid_active": False, "reason": "Safety inspection"},
        headers=admin_headers,
    )
    assert suspended.status_code == 200

    paused = overview_venue()
    assert paused["is_paid_active"] is False
    assert paused["suspension_reason"] == "Safety inspection"


def test_admin_overview_search_status_filter_and_pagination(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin_phone = "+916666666665"
    monkeypatch.setattr(settings, "ADMIN_PHONE", admin_phone)
    admin_headers = {"Authorization": f"Bearer {_register(client, admin_phone, 'owner')}"}

    profiles = [
        ("+919999999950", "Aarav", "Pune", True),
        ("+919999999951", "Meera", "Jaipur", False),
        ("+919999999952", "Kabir", "Kochi", True),
    ]
    owner_ids: dict[str, int] = {}
    venue_codes: dict[str, str] = {}
    for phone, name, city, paid in profiles:
        token = _register(client, phone)
        headers = {"Authorization": f"Bearer {token}"}
        assert client.post(
            "/auth/set-password",
            json={"password": "strongpass123", "full_name": name},
            headers=headers,
        ).status_code == 200
        venue = _create_venue(client, headers, f"{name} Turf")
        venue_id = int(venue["id"])
        updated = client.patch(f"/venues/{venue_id}", json={"city": city}, headers=headers)
        assert updated.status_code == 200
        venue_codes[name] = str(updated.json()["venue_code"])
        if paid:
            _pay_and_confirm(client, headers, venue_id)
        with TestingSessionLocal() as db:
            owner_ids[name] = int(
                db.execute(select(User.id).where(User.phone == phone)).scalar_one()
            )

    assert client.patch(
        f"/admin/owners/{owner_ids['Kabir']}/status",
        json={"is_active": False, "reason": "Complaint"},
        headers=admin_headers,
    ).status_code == 200

    def overview(params: dict[str, Any]) -> dict[str, Any]:
        response = client.get("/admin/overview", params=params, headers=admin_headers)
        assert response.status_code == 200
        return dict(response.json())

    searched = overview({"q": "mEeRa"})
    assert searched["total_matching_owners"] == 1
    assert searched["page"] == 1
    assert searched["page_size"] == 20
    assert [owner["full_name"] for owner in searched["owners"]] == ["Meera"]
    grouped_venue = searched["owners"][0]["venues"][0]
    assert grouped_venue["venue_code"] == venue_codes["Meera"]
    assert grouped_venue["owner_name"] == "Meera"
    assert grouped_venue["facility_count"] == 0

    for query, expected_name in [
        (venue_codes["Aarav"].lower(), "Aarav"),
        ("jaipur", "Meera"),
        ("+919999999951", "Meera"),
    ]:
        result = overview({"q": query})
        assert result["total_matching_owners"] == 1
        assert [owner["full_name"] for owner in result["owners"]] == [expected_name]

    for status_value, expected_names in [
        ("all", ["Aarav", "Meera", "Kabir"]),
        ("active", ["Aarav"]),
        ("pending_payment", ["Meera"]),
        ("suspended", ["Kabir"]),
    ]:
        result = overview({"status": status_value})
        assert result["total_matching_owners"] == len(expected_names)
        assert [owner["full_name"] for owner in result["owners"]] == expected_names

    first_page = overview({"page": 1, "page_size": 2})
    assert first_page["total_matching_owners"] == 3
    assert [owner["full_name"] for owner in first_page["owners"]] == ["Aarav", "Meera"]
    second_page = overview({"page": 2, "page_size": 2})
    assert [owner["full_name"] for owner in second_page["owners"]] == ["Kabir"]
    empty_page = overview({"page": 3, "page_size": 2})
    assert empty_page["owners"] == []
    assert empty_page["page"] == 3
    assert empty_page["page_size"] == 2

    combined = overview({"q": "turf", "status": "pending_payment", "page_size": 1})
    assert combined["total_matching_owners"] == 1
    assert [owner["full_name"] for owner in combined["owners"]] == ["Meera"]
