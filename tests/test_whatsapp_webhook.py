import json
from datetime import date, datetime, time, timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app.core.config import settings
from app.models.booking import Booking
from app.models.slot import Slot
from app.models.user import User
from app.models.venue import Facility, Venue
from app.services import booking_service, whatsapp_service
from tests.conftest import TestingSessionLocal

CUSTOMER_PHONE = "+919999990009"
IST_CREATED = datetime(2026, 11, 20, 10, 0)


def _capture(monkeypatch: Any) -> dict[str, list[Any]]:
    """Capture interactive Cloud API payloads and text mirrors without network calls."""
    state: dict[str, list[Any]] = {"texts": [], "payloads": []}
    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "WHATSAPP_ACCESS_TOKEN", "test-token")
    monkeypatch.setattr(settings, "WHATSAPP_PHONE_NUMBER_ID", "1234567890")

    def fake_text(phone: str, text: str) -> dict[str, Any]:
        state["texts"].append((phone, text))
        return {"status": "ok"}

    def fake_payload(payload: dict[str, Any]) -> dict[str, Any]:
        state["payloads"].append(payload)
        return {"status": "ok"}

    monkeypatch.setattr(whatsapp_service, "send_whatsapp_text", fake_text)
    monkeypatch.setattr(whatsapp_service, "_send_cloud_api_payload", fake_payload)
    whatsapp_service.clear_whatsapp_selections()
    return state


def _post_text(client: TestClient, phone: str, text: str) -> None:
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
                                "messages": [{"from": phone, "text": {"body": text}}],
                            }
                        }
                    ]
                }
            ],
        },
    )
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def _post_button(client: TestClient, phone: str, button_id: str) -> None:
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
                                        "from": phone,
                                        "interactive": {
                                            "type": "button_reply",
                                            "button_reply": {"id": button_id, "title": "x"},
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


def _seed_user(db: Any, phone: str, role: str = "user") -> User:
    user = User(phone=phone, full_name=phone, role=role, is_verified=True)
    db.add(user)
    db.flush()
    return user


def _seed_venue(
    db: Any, name: str, code: str, index: int, categories: tuple[str, ...]
) -> Venue:
    owner = _seed_user(db, f"+91970000{index:04d}", role="owner")
    venue = Venue(
        owner_id=owner.id,
        name=name,
        venue_code=code,
        address="1 Main Road",
        city="Pune",
        is_paid_active=True,
    )
    db.add(venue)
    db.flush()
    open_date = datetime.now(ZoneInfo("Asia/Kolkata")).date() + timedelta(days=1)
    for category in categories:
        facility = Facility(
            venue_id=venue.id,
            name=f"{category} 1",
            sport_or_category=category,
            category=category,
            is_paid_booking=True,
            price_per_slot_paise=30000,
        )
        db.add(facility)
        db.flush()
        # Public menus only expose categories with a real upcoming open slot.
        db.add(
            Slot(
                facility_id=facility.id,
                slot_date=open_date,
                start_time=time(10, 0),
                end_time=time(11, 0),
                status="available",
            )
        )
    db.flush()
    return venue


def _seed_booking(
    db: Any,
    customer: User,
    venue: Venue,
    code: str,
    created_at: datetime,
    slot_date: date,
    payment_status: str = "PAID",
    status: str = "CONFIRMED",
) -> Booking:
    facility = db.query(Facility).filter(Facility.venue_id == venue.id).first()
    slot = Slot(
        facility_id=facility.id,
        slot_date=slot_date,
        start_time=time(9, 0),
        end_time=time(10, 0),
        status="booked",
    )
    db.add(slot)
    db.flush()
    booking = Booking(
        booking_code=code,
        user_id=customer.id,
        slot_id=slot.id,
        facility_id=facility.id,
        venue_id=venue.id,
        slot_date=slot_date,
        start_time=time(9, 0),
        customer_name=customer.full_name,
        customer_phone=customer.phone,
        booking_source="WEB",
        amount_paise=30000,
        status=status,
        payment_status=payment_status,
        created_at=created_at,
    )
    db.add(booking)
    db.flush()
    return booking


def _buttons(payloads: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [
        button["reply"]
        for payload in payloads
        if payload["interactive"]["type"] == "button"
        for button in payload["interactive"]["action"]["buttons"]
    ]


def _lists(payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        payload["interactive"]
        for payload in payloads
        if payload["interactive"]["type"] == "list"
    ]


def _rows(interactive: dict[str, Any]) -> list[dict[str, str]]:
    return [row for section in interactive["action"]["sections"] for row in section["rows"]]


def test_brand_new_user_is_prompted_for_venue_code_without_leaking_venues(
    client: TestClient, monkeypatch: Any
) -> None:
    state = _capture(monkeypatch)
    with TestingSessionLocal() as db:
        _seed_venue(db, "Hidden Arena", "HIDDEN01", 1, ("Pool",))
        db.commit()

    _post_text(client, "+919000000001", "Hi")

    # One crisp bubble: no extra text mirror, just the prompt with Need Help.
    assert state["texts"] == []
    assert len(state["payloads"]) == 1
    interactive = state["payloads"][0]["interactive"]
    assert "Venue Code" in interactive["body"]["text"]
    assert "QR standee" in interactive["body"]["text"]
    assert not any("Hidden Arena" in json.dumps(payload) for payload in state["payloads"])
    buttons = _buttons(state["payloads"])
    assert len(buttons) <= 3
    assert [button["title"] for button in buttons] == ["Need Help"]
    assert all(len(button["title"]) <= 20 for button in buttons)


def test_venue_code_scopes_session_to_that_venue_categories_and_passes(
    client: TestClient, monkeypatch: Any
) -> None:
    state = _capture(monkeypatch)
    with TestingSessionLocal() as db:
        venue = _seed_venue(db, "Shakti Club", "SHAKTI01", 2, ("Pool", "Turf", "Badminton"))
        _seed_venue(db, "Unvisited Venue", "UNSEEN01", 3, ("Squash",))
        db.commit()
        venue_id = venue.id

    phone = "+919000000002"
    _post_text(client, phone, "Hi SHAKTI01")

    assert whatsapp_service.current_venue_id(phone) == venue_id
    # Three categories must be exactly one list bubble: no buttons, no raw
    # SELECT_CATEGORY text, no separate "View Categories" list.
    assert state["texts"] == []
    assert len(state["payloads"]) == 1
    interactive = state["payloads"][0]["interactive"]
    assert interactive["type"] == "list"
    assert interactive["body"]["text"] == (
        "Welcome to Shakti Club! Tap below to choose a category 👇"
    )
    assert interactive["action"]["button"] == "Choose Category"
    assert _buttons(state["payloads"]) == []
    assert not any("Unvisited Venue" in json.dumps(payload) for payload in state["payloads"])

    category_rows = _rows(interactive)
    assert [row["title"] for row in category_rows] == [
        "Book Badminton", "Book Pool", "Book Turf", "My Passes & Refunds"
    ]
    assert category_rows[0]["id"].startswith(f"CAT:{venue_id}:")
    assert category_rows[-1]["id"] == "MENU_PASSES"
    assert all(len(row["title"]) <= 24 for row in category_rows)
    assert all("Unvisited Venue" not in row["title"] for row in category_rows)


def test_two_category_venue_sends_one_button_bubble(
    client: TestClient, monkeypatch: Any
) -> None:
    state = _capture(monkeypatch)
    with TestingSessionLocal() as db:
        venue = _seed_venue(db, "Duo Club", "DUO0001", 21, ("Pool", "Turf"))
        db.commit()
        venue_id = venue.id

    _post_text(client, "+919000000021", "Hi DUO0001")

    assert state["texts"] == []
    assert len(state["payloads"]) == 1
    interactive = state["payloads"][0]["interactive"]
    assert interactive["type"] == "button"
    assert interactive["body"]["text"] == "Welcome to Duo Club! Tap a category to book 👇"
    assert [button["title"] for button in _buttons(state["payloads"])] == [
        "Book Pool", "Book Turf", "My Passes & Refunds"
    ]
    assert [button["id"] for button in _buttons(state["payloads"])] == [
        f"CAT:{venue_id}:Pool", f"CAT:{venue_id}:Turf", "MENU_PASSES"
    ]
    assert all(len(button["title"]) <= 20 for button in _buttons(state["payloads"]))


def test_offline_mode_sends_one_numbered_category_text(
    client: TestClient, monkeypatch: Any
) -> None:
    state = _capture(monkeypatch)
    # No live sender: the raw numbered text is the documented fallback.
    monkeypatch.setattr(settings, "WHATSAPP_ACCESS_TOKEN", "")
    with TestingSessionLocal() as db:
        _seed_venue(db, "Offline Club", "OFF0001", 22, ("Pool", "Turf", "Badminton"))
        db.commit()

    _post_text(client, "+919000000022", "Hi OFF0001")

    assert state["payloads"] == []
    assert len(state["texts"]) == 1
    text = state["texts"][0][1]
    assert "SELECT_CATEGORY" in text
    assert "1. Badminton" in text and "3. Turf" in text


def test_venue_with_no_open_slots_sends_crisp_message(
    client: TestClient, monkeypatch: Any
) -> None:
    """A fully booked venue never sends a dead Click Here booking link."""
    state = _capture(monkeypatch)
    with TestingSessionLocal() as db:
        _seed_venue(db, "Full House", "FULL0001", 23, ("Pool", "Turf"))
        db.query(Slot).delete()
        db.commit()

    _post_text(client, "+919000000023", "Hi FULL0001")

    assert state["payloads"] == []
    assert state["texts"] == [
        (
            "+919000000023",
            "No slots are currently open at Full House. Reply Hi to check other venues.",
        )
    ]


def test_returning_user_with_seven_plus_venues_gets_capped_menus(
    client: TestClient, monkeypatch: Any
) -> None:
    state = _capture(monkeypatch)
    with TestingSessionLocal() as db:
        customer = _seed_user(db, CUSTOMER_PHONE)
        for index in range(1, 9):
            venue = _seed_venue(db, f"Venue {index}", f"VN{9000 + index}", 10 + index, ("Pool",))
            created = IST_CREATED + timedelta(days=index)
            _seed_booking(
                db,
                customer,
                venue,
                f"BK{index:04d}",
                created,
                date(2026, 12, 1) + timedelta(days=index),
            )
        refund_venue = db.query(Venue).filter(Venue.venue_code == "VN9001").first()
        db.query(Booking).filter(Booking.booking_code == "BK0001").one().payment_status = (
            "REFUND_DUE"
        )
        _seed_venue(db, "Never Visited", "NEVER01", 99, ("Pool",))
        db.commit()
        assert refund_venue is not None

    _post_text(client, CUSTOMER_PHONE, "high")

    menu_buttons = _buttons(state["payloads"])
    assert len(menu_buttons) == 3
    assert [button["id"] for button in menu_buttons] == [
        "MENU_PASSES", "BOOK_PAST_VENUES", "NEW_VENUE_CODE"
    ]
    assert all(len(button["title"]) <= 20 for button in menu_buttons)

    _post_button(client, CUSTOMER_PHONE, "BOOK_PAST_VENUES")
    venue_lists = _lists(state["payloads"])
    venue_rows = _rows(venue_lists[-1])
    assert len(venue_rows) == 5
    assert all(len(row["title"]) <= 24 for row in venue_rows)
    assert "Venue 8" in venue_rows[0]["title"]
    assert all(f"Venue {index}" not in json.dumps(venue_lists[-1]) for index in range(1, 4))
    assert "Never Visited" not in json.dumps(venue_lists[-1])

    _post_button(client, CUSTOMER_PHONE, "MENU_PASSES")
    # One bubble: passes plus the My Bookings row inside the same list.
    assert state["payloads"][-1]["interactive"]["type"] == "list"
    pass_lists = _lists(state["payloads"])
    pass_rows = _rows(pass_lists[-1])
    assert len(pass_rows) == 9
    assert len(pass_rows) <= 10
    assert all(len(row["title"]) <= 24 for row in pass_rows)
    assert "BK0001" in pass_rows[0]["title"]
    assert pass_rows[-1]["id"] == "MY_BOOKINGS"
    assert len(pass_lists[-1]["action"]["sections"]) == 3
    assert "/my-bookings" not in pass_lists[-1]["body"]["text"]
    assert "/my-bookings?source=whatsapp&wa_token=" in (
        whatsapp_service.build_whatsapp_bookings_url(CUSTOMER_PHONE)
    )

    _post_button(client, CUSTOMER_PHONE, "PASS:BK0001")
    cta = state["payloads"][-1]["interactive"]
    assert cta["type"] == "cta_url"
    cta_url = cta["action"]["parameters"]["url"]
    assert urlparse(cta_url).path == "/ticket/BK0001"
    assert parse_qs(urlparse(cta_url).query).get("wa_token")
    assert all(len(button["title"]) <= 20 for button in _buttons(state["payloads"]))


def test_template_button_reply_is_handled_and_echoes_are_ignored(
    client: TestClient, monkeypatch: Any
) -> None:
    state = _capture(monkeypatch)
    phone = "+919000000010"

    # Legacy template quick replies arrive as {"type": "button", "button": {"payload": ...}}.
    response = client.post(
        "/webhooks/whatsapp",
        json={
            "entry": [
                {
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "messages": [
                                    {
                                        "from": phone,
                                        "type": "button",
                                        "button": {"payload": "MENU_PASSES", "text": "My Passes"},
                                    }
                                ]
                            },
                        }
                    ]
                }
            ]
        },
    )
    assert response.status_code == 200
    assert any("don't have any passes yet" in text for _, text in state["texts"])

    # Coexistence echoes are the business's own messages and must never be answered.
    state["texts"].clear()
    state["payloads"].clear()
    response = client.post(
        "/webhooks/whatsapp",
        json={
            "entry": [
                {
                    "changes": [
                        {
                            "field": "smb_message_echoes",
                            "value": {
                                "messages": [{"from": phone, "text": {"body": "SHAKTI01"}}]
                            },
                        }
                    ]
                }
            ]
        },
    )
    assert response.status_code == 200
    assert state["texts"] == []
    assert state["payloads"] == []


def test_media_message_gets_guidance_instead_of_silence(
    client: TestClient, monkeypatch: Any
) -> None:
    state = _capture(monkeypatch)
    response = client.post(
        "/webhooks/whatsapp",
        json={
            "entry": [
                {
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "messages": [
                                    {
                                        "from": "+919000000011",
                                        "type": "image",
                                        "image": {"id": "media-1"},
                                    }
                                ]
                            },
                        }
                    ]
                }
            ]
        },
    )
    assert response.status_code == 200
    assert state["texts"] == [
        ("+919000000011", whatsapp_service.UNSUPPORTED_MESSAGE_REPLY)
    ]


def test_refund_keyword_opens_passes_and_invalid_code_offers_history(
    client: TestClient, monkeypatch: Any
) -> None:
    state = _capture(monkeypatch)
    with TestingSessionLocal() as db:
        customer = _seed_user(db, "+919000000004")
        venue = _seed_venue(db, "Past Club", "PAST01", 40, ("Pool",))
        _seed_booking(
            db,
            customer,
            venue,
            "BK7777",
            IST_CREATED,
            date(2026, 12, 15),
            payment_status="REFUND_DUE",
        )
        db.commit()

    phone = "+919000000004"
    _post_text(client, phone, "where is my refund?")

    cta = state["payloads"][-1]["interactive"]
    assert cta["type"] == "cta_url"
    refund_url = cta["action"]["parameters"]["url"]
    assert urlparse(refund_url).path == "/ticket/BK7777"
    assert parse_qs(urlparse(refund_url).query).get("wa_token")

    state["texts"].clear()
    state["payloads"].clear()
    _post_text(client, phone, "Hi NOSUCHCODE")

    # One bubble: the exact error text plus the history shortcuts as buttons.
    assert state["texts"] == []
    assert len(state["payloads"]) == 1
    interactive = state["payloads"][0]["interactive"]
    assert interactive["body"]["text"] == whatsapp_service.INVALID_VENUE_REPLY
    assert "We couldn't find that Venue Code" in whatsapp_service.INVALID_VENUE_REPLY
    assert {button["id"] for button in _buttons(state["payloads"])} == {
        "MENU_PASSES", "BOOK_PAST_VENUES"
    }
    assert all(
        len(button["title"]) <= 20 for button in _buttons(state["payloads"])
    )

def test_long_category_button_reply_uses_id_and_matches_truncated_title(
    client: TestClient, monkeypatch: Any
) -> None:
    state = _capture(monkeypatch)
    with TestingSessionLocal() as db:
        venue = _seed_venue(
            db,
            "Long Name Club",
            "LONG0001",
            77,
            ("Wooden Court Badminton", "Turf"),
        )
        db.commit()
        venue_id = venue.id

    phone = "+919000000077"
    _post_text(client, phone, "Hi LONG0001")

    # The menu must expose a deterministic CAT id carrying the full category.
    assert state["payloads"], "expected a category menu"
    menu = state["payloads"][0]["interactive"]
    if menu["type"] == "button":
        choices = _buttons(state["payloads"])
    else:
        choices = _rows(menu)
    long_row = next(
        row for row in choices if str(row["id"]) == f"CAT:{venue_id}:Wooden Court Badminton"
    )
    assert len(long_row["title"]) <= (20 if menu["type"] == "button" else 24)

    state["texts"].clear()
    state["payloads"].clear()

    # Meta delivers the button reply id plus a visible title truncated to ~20 chars.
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
                                        "from": phone,
                                        "interactive": {
                                            "type": "button_reply",
                                            "button_reply": {
                                                "id": f"CAT:{venue_id}:Wooden Court Badminton",
                                                "title": "Book Wooden Court B...",
                                            },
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
    assert response.json() == {"status": "ok"}

    # Should resolve cleanly to the booking CTA, never the category-mismatch error.
    assert not any(
        "Please tap one of the categories" in str(text) for _, text in state["texts"]
    )
    assert state["payloads"], "expected a booking CTA payload"
    cta = state["payloads"][-1]["interactive"]
    assert cta["type"] == "cta_url"
    assert cta["action"]["name"] == "cta_url"
    params = cta["action"]["parameters"]
    assert params["display_text"] == "Click Here"
    booking_url = params["url"]
    parsed = urlparse(booking_url)
    assert parsed.path == "/book/LONG0001"
    qs = parse_qs(parsed.query)
    assert qs.get("source") == ["whatsapp"]
    assert qs.get("category") == ["Wooden Court Badminton"]
    assert qs.get("wa_token")


def test_owner_alert_consolidates_extended_booking_and_shows_customer_name(
    monkeypatch: Any,
) -> None:
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        whatsapp_service,
        "send_whatsapp_text",
        lambda phone, text: sent.append((phone, text)) or {"status": "ok"},
    )
    with TestingSessionLocal() as db:
        owner = _seed_user(db, "+919700009999", role="owner")
        customer = User(
            phone="+918087616404", full_name="Neo", role="user", is_verified=True
        )
        db.add(customer)
        db.flush()
        venue = Venue(
            owner_id=owner.id,
            name="Neo Arena",
            venue_code="NEO0001",
            address="1 Main Road",
            city="Pune",
            is_paid_active=True,
        )
        db.add(venue)
        db.flush()
        facility = Facility(
            venue_id=venue.id,
            name="Wooden Court 2",
            sport_or_category="Badminton",
            category="Badminton",
            is_paid_booking=True,
            price_per_slot_paise=30000,
        )
        db.add(facility)
        db.flush()
        day = date(2026, 12, 22)
        first_slot = Slot(
            facility_id=facility.id,
            slot_date=day,
            start_time=time(6, 0),
            end_time=time(7, 0),
            status="booked",
        )
        second_slot = Slot(
            facility_id=facility.id,
            slot_date=day,
            start_time=time(7, 0),
            end_time=time(8, 0),
            status="booked",
        )
        db.add_all([first_slot, second_slot])
        db.flush()
        rows = [
            Booking(
                booking_code="BKNEOA",
                cart_group_code="CARTNEO",
                user_id=customer.id,
                slot_id=first_slot.id,
                facility_id=facility.id,
                venue_id=venue.id,
                slot_date=day,
                start_time=time(6, 0),
                duration_minutes=90,
                customer_name="Neo",
                customer_phone=customer.phone,
                booking_source="WHATSAPP",
                amount_paise=30000,
                status="confirmed",
                payment_method="PAY_AT_VENUE",
                payment_status="PENDING",
            ),
            Booking(
                booking_code="BKNEOB",
                cart_group_code="CARTNEO",
                user_id=customer.id,
                slot_id=second_slot.id,
                facility_id=facility.id,
                venue_id=venue.id,
                slot_date=day,
                start_time=time(7, 0),
                duration_minutes=90,
                customer_name="Neo",
                customer_phone=customer.phone,
                booking_source="WHATSAPP",
                amount_paise=30000,
                status="confirmed",
                payment_method="PAY_AT_VENUE",
                payment_status="PENDING",
            ),
        ]
        db.add_all(rows)
        db.commit()

        booking_service._notify_venue_cart_booking_confirmed(
            db, venue=venue, bookings=rows, customer=customer
        )

    assert len(sent) == 1
    phone, text = sent[0]
    assert phone == "+919700009999"
    assert "Slots: 1" in text
    assert "Total: ₹600.00" in text
    assert "Customer: Neo (+918087616404)" in text
    assert "• Wooden Court 2: 22 Dec 2026 · 06:00 - 07:30" in text
    assert text.count("06:00") == 1
