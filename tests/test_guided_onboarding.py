from io import BytesIO
from pathlib import Path
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from PIL import Image

from app.core.config import settings
from app.services import whatsapp_service


def _register(client: TestClient, phone: str, role: str = "owner") -> str:
    request = client.post("/auth/otp/request", json={"phone": phone, "role": role})
    assert request.status_code == 200, request.text
    verify = client.post(
        "/auth/otp/verify", json={"phone": phone, "code": request.json()["otp"]}
    )
    assert verify.status_code == 200, verify.text
    return str(verify.json()["access_token"])


def _create_active_venue(
    client: TestClient, token: str, name: str, **extra: Any
) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}"}
    response = client.post(
        "/venues",
        json={"name": name, "address": "12 Setup Road", "city": "Pune", **extra},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    venue = response.json()
    payment = client.post(f"/venues/{venue['id']}/pay-registration", headers=headers)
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
            "slot_duration_minutes": 45,
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 201, response.text
    return list(response.json())


def _add_slot(client: TestClient, token: str, facility_id: int) -> int:
    """Seed one upcoming open slot so the unit is visible to customers."""
    slot_date = datetime.now(ZoneInfo("Asia/Kolkata")).date() + timedelta(days=1)
    response = client.post(
        f"/facilities/{facility_id}/slots",
        json={
            "slot_date": slot_date.isoformat(),
            "start_time": "09:00",
            "end_time": "10:00",
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 201, response.text
    return int(response.json()["id"])


def _send_wa(client: TestClient, phone: str, message: str) -> None:
    response = client.post(
        "/webhooks/whatsapp",
        json={
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messaging_product": "whatsapp",
                                "messages": [
                                    {"from": phone, "text": {"body": message}}
                                ],
                            }
                        }
                    ]
                }
            ],
        },
    )
    assert response.status_code == 200, response.text


def test_presets_are_public_and_include_service_categories(client: TestClient) -> None:
    response = client.get("/api/v1/venues/presets")
    assert response.status_code == 200, response.text
    presets = {item["key"]: item for item in response.json()}
    assert {"sports", "salon", "custom"}.issubset(presets)
    badminton = next(
        category
        for category in presets["sports"]["categories"]
        if category["name"] == "Badminton"
    )
    assert badminton == {
        "name": "Badminton",
        "unit_prefix": "Court",
        "suggested_slot_duration_minutes": 60,
    }
    assert presets["custom"]["free_text"] is True


def test_bulk_units_and_onboarding_fields_reach_public_venue(client: TestClient) -> None:
    token = _register(client, "+919910000201")
    venue = _create_active_venue(
        client,
        token,
        "Guided Sports Club",
        venue_type="sports",
        house_rules="Remove footwear at the court entrance.",
    )

    created = _bulk(client, token, venue["id"], "Badminton", "Court", count=2)
    assert [item["name"] for item in created] == ["Court 1", "Court 2"]
    assert all(item["category"] == "Badminton" for item in created)
    assert all(item["price_per_slot_paise"] == 50000 for item in created)
    assert all(item["slot_duration_minutes"] == 45 for item in created)
    for unit in created:
        _add_slot(client, token, int(unit["id"]))

    patch = client.patch(
        f"/venues/{venue['id']}",
        json={"house_rules": "Respect your reserved slot.", "venue_type": "sports"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert patch.status_code == 200, patch.text

    public = client.get(f"/venues/code/{venue['venue_code']}")
    assert public.status_code == 200, public.text
    data = public.json()
    assert data["venue_type"] == "sports"
    assert data["house_rules"] == "Respect your reserved slot."
    assert [item["category"] for item in data["facilities"]] == [
        "Badminton",
        "Badminton",
    ]


def test_photo_upload_is_webp_and_delete_removes_file(
    client: TestClient, monkeypatch: Any, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    token = _register(client, "+919910000202")
    venue = _create_active_venue(client, token, "Photo Venue")

    buffer = BytesIO()
    Image.new("RGB", (1800, 600), "#4f46e5").save(buffer, format="PNG")
    upload = client.post(
        f"/api/v1/venues/{venue['id']}/photos",
        content=buffer.getvalue(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "image/png",
        },
    )
    assert upload.status_code == 200, upload.text
    photos = upload.json()["photos"]
    assert len(photos) == 1
    url = photos[0]
    assert url.startswith(f"/uploads/venues/{venue['id']}/") and url.endswith(".webp")

    disk_file = tmp_path / "venues" / str(venue["id"]) / Path(url).name
    assert disk_file.exists()
    with Image.open(disk_file) as saved:
        assert saved.format == "WEBP"
        assert saved.width <= 1280

    public = client.get(f"/venues/code/{venue['venue_code']}")
    assert public.json()["photos_json"] == [url]

    delete = client.delete(
        f"/api/v1/venues/{venue['id']}/photos",
        params={"url": url},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert delete.status_code == 200, delete.text
    assert delete.json()["photos"] == []
    assert not disk_file.exists()


def test_whatsapp_category_link_and_legacy_single_step(
    client: TestClient, monkeypatch: Any
) -> None:
    whatsapp_service.clear_whatsapp_selections()
    texts: list[str] = []
    cta_urls: list[str] = []
    cta_bodies: list[str] = []

    def fake_text(phone: str, text: str) -> dict[str, Any]:
        texts.append(text)
        return {"status": "ok"}

    def fake_cta(
        phone: str,
        body_text: str,
        url: str,
        button_text: str = "",
        footer_text: str = "",
    ) -> dict[str, Any]:
        cta_urls.append(url)
        cta_bodies.append(body_text)
        return {"status": "ok"}

    monkeypatch.setattr(whatsapp_service, "send_whatsapp_text", fake_text)
    monkeypatch.setattr(whatsapp_service, "send_whatsapp_booking_cta", fake_cta)

    token = _register(client, "+919910000203")
    venue = _create_active_venue(client, token, "Multi Category Club")
    for unit in _bulk(client, token, venue["id"], "Badminton", "Court"):
        _add_slot(client, token, int(unit["id"]))
    for unit in _bulk(client, token, venue["id"], "Table Tennis", "Table"):
        _add_slot(client, token, int(unit["id"]))

    phone = "919810000301"
    _send_wa(client, phone, f"HI {venue['venue_code']}")
    assert "SELECT_CATEGORY" in texts[-1]
    assert "1. Badminton" in texts[-1] and "2. Table Tennis" in texts[-1]

    _send_wa(client, phone, "1")
    assert not any("SELECT_FACILITY" in text for text in texts)
    assert cta_urls
    parsed = urlparse(cta_urls[-1])
    assert parsed.path.endswith(f"/book/{venue['venue_code']}")
    query = parse_qs(parsed.query)
    assert query.get("category") == ["Badminton"]
    assert "facility_id" not in query
    assert "date" in cta_bodies[-1] and "cart" in cta_bodies[-1]

    legacy = _create_active_venue(client, token, "Single Category Club")
    for unit in _bulk(client, token, legacy["id"], "Badminton", "Court"):
        _add_slot(client, token, int(unit["id"]))
    texts.clear()
    cta_urls.clear()
    cta_bodies.clear()
    _send_wa(client, "919810000302", f"HI {legacy['venue_code']}")
    assert not any("SELECT_CATEGORY" in text for text in texts)
    assert len(cta_urls) == 1
    assert "facility_id" not in cta_urls[0]


def test_public_terms_and_login_pages_are_served(client: TestClient) -> None:
    terms = client.get("/terms")
    assert terms.status_code == 200, terms.text
    assert "Cancellation" in terms.text
    assert "Venue Owner Merchant Terms" in terms.text

    login = client.get("/login")
    assert login.status_code == 200, login.text
    assert "Login / Register" in login.text
    assert "app.js?v=46" in login.text
