from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app.services import whatsapp_service
from tests.test_passed_slots import _register


def _create_active_venue(
    client: TestClient,
    token: str,
    name: str,
    city: str,
    latitude: float | None = None,
    longitude: float | None = None,
) -> dict[str, Any]:
    response = client.post(
        "/venues",
        json={
            "name": name,
            "address": "Main Road",
            "city": city,
            "latitude": latitude,
            "longitude": longitude,
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 201
    venue = dict(response.json())
    order = client.post(
        f"/venues/{venue['id']}/pay-registration",
        headers={"Authorization": f"Bearer {token}"},
    ).json()
    client.post(f"/payments/mock-confirm/{order['gateway_order_id']}")
    return venue


def test_city_search_uses_case_insensitive_partial_match(client: TestClient) -> None:
    token = _register(client, "+917000000061", "owner")
    pune = _create_active_venue(client, token, "Pune Central", "Pune")
    pune_west = _create_active_venue(client, token, "Pune West", "Pune West")
    mumbai = _create_active_venue(client, token, "Mumbai Center", "Mumbai")

    response = client.get("/venues/search", params={"city": "pun"})
    assert response.status_code == 200
    ids = {item["id"] for item in response.json()}
    assert {pune["id"], pune_west["id"]} <= ids
    assert mumbai["id"] not in ids


def test_city_and_gps_search_use_or_logic(client: TestClient) -> None:
    token = _register(client, "+917000000062", "owner")
    nearby = _create_active_venue(client, token, "Near Court", "Pune", 18.5204, 73.8567)
    city_match = _create_active_venue(client, token, "Mumbai Hall", "Mumbai")

    response = client.get(
        "/venues/search",
        params={"city": "mumbai", "lat": 18.5204, "lng": 73.8567, "radius_km": 1},
    )
    assert response.status_code == 200
    ids = {item["id"] for item in response.json()}
    assert nearby["id"] in ids
    assert city_match["id"] in ids


def test_whatsapp_finds_venue_code_anywhere_in_message(
    client: TestClient, monkeypatch: Any
) -> None:
    token = _register(client, "+917000000063", "owner")
    venue = _create_active_venue(client, token, "Standee Venue", "Pune")
    headers = {"Authorization": f"Bearer {token}"}
    facility = client.post(
        f"/venues/{venue['id']}/facilities",
        json={
            "name": "Standee Court",
            "sport_or_category": "Badminton",
            "is_paid_booking": True,
            "price_per_slot_paise": 40000,
            "slot_duration_minutes": 60,
        },
        headers=headers,
    )
    assert facility.status_code == 201, facility.text
    slot_date = datetime.now(ZoneInfo("Asia/Kolkata")).date() + timedelta(days=1)
    slot = client.post(
        f"/facilities/{facility.json()['id']}/slots",
        json={
            "slot_date": slot_date.isoformat(),
            "start_time": "09:00",
            "end_time": "10:00",
        },
        headers=headers,
    )
    assert slot.status_code == 201, slot.text
    captured: dict[str, Any] = {}

    def fake_cta(
        phone: str,
        body_text: str,
        url: str,
        button_text: str = "Click Here",
        footer_text: str = "",
    ) -> dict[str, str]:
        captured["url"] = url
        captured["body"] = body_text
        return {"status": "ok"}

    monkeypatch.setattr(whatsapp_service, "send_whatsapp_booking_cta", fake_cta)
    monkeypatch.setattr(
        whatsapp_service,
        "send_whatsapp_text",
        lambda phone, text: captured.setdefault("invalid", text) or {"status": "ok"},
    )

    response = client.post(
        "/webhooks/whatsapp",
        json={
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messages": [
                                    {
                                        "from": "+917000000064",
                                        "text": {
                                            "body": f"Hello! I saw {venue['venue_code']} on the standee."
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                }
            ]
        },
    )
    assert response.status_code == 200
    assert venue["venue_code"] in captured["url"]
    assert "Standee Venue" in captured["body"]
    assert "invalid" not in captured
