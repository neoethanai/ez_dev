from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app.main import app as fastapi_app

PROJECT_ROOT = Path(__file__).resolve().parents[1]
STATIC_DIR = PROJECT_ROOT / "app" / "static"
AUDIT_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
STAFF_ROUTE_PREFIX = "/api/v1/owner/venues/{venue_id}/staff"


@dataclass(frozen=True)
class FrontendApiCall:
    method: str
    path: str
    source: str
    line: int


def _frontend_files() -> list[Path]:
    return [STATIC_DIR / "app.js", *sorted(STATIC_DIR.glob("*.html"))]


def _split_top_level(text: str, delimiter: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    quote: str | None = None
    escaped = False
    start = 0
    for index, char in enumerate(text):
        if quote is not None:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in "'\"`":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == delimiter and depth == 0:
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    return parts


def _matching_paren(text: str, start: int) -> int:
    depth = 1
    quote: str | None = None
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if quote is not None:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in "'\"`":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
            if depth == 0:
                return index
    raise ValueError("Unbalanced parentheses in frontend API call")


def _literal_string(token: str) -> str:
    quote = token[0]
    inner = token[1:-1] if len(token) > 1 and token.endswith(quote) else token[1:]
    if quote == "`":
        return re.sub(r"\$\{[^}]*\}", "{param}", inner)
    return inner


def _normalize_path_expression(expression: str) -> str:
    expression = expression.strip()
    if not expression:
        return ""
    if expression.startswith("`") and expression.endswith("`"):
        path = re.sub(r"\$\{[^}]*\}", "{param}", expression[1:-1])
    else:
        chunks: list[str] = []
        for part in _split_top_level(expression, "+"):
            token = part.strip()
            if not token:
                continue
            chunks.append(_literal_string(token) if token[0] in "'\"`" else "{param}")
        path = "".join(chunks)
    path = path.split("?", 1)[0].split("#", 1)[0]
    path = re.sub(r"/{2,}", "/", path)
    if not path.startswith("/"):
        path = "/" + path
    if len(path) > 1 and path.endswith("/"):
        path = path[:-1]
    return path


def _frontend_api_calls() -> list[FrontendApiCall]:
    call_pattern = re.compile(r"(?<![A-Za-z0-9_$])(?:EZB\.)?api\s*\(")
    calls: list[FrontendApiCall] = []
    for source_file in _frontend_files():
        source = source_file.read_text(encoding="utf-8")
        relative_name = source_file.relative_to(PROJECT_ROOT).as_posix()
        for match in call_pattern.finditer(source):
            prefix = source[max(0, match.start() - 24) : match.start()]
            if re.search(r"\bfunction\s*$", prefix):
                continue
            line_start = source.rfind("\n", 0, match.start()) + 1
            if "//" in source[line_start : match.start()]:
                continue
            open_paren = source.find("(", match.start())
            if open_paren < 0:
                continue
            close_paren = _matching_paren(source, open_paren + 1)
            args = _split_top_level(source[open_paren + 1 : close_paren], ",")
            if not args:
                continue
            path = _normalize_path_expression(args[0])
            if not path:
                continue
            options = args[1] if len(args) > 1 else ""
            method_match = re.search(r"\bmethod\s*:\s*(['\"])([A-Z]+)\1", options)
            method = method_match.group(2).upper() if method_match else "GET"
            if method not in AUDIT_METHODS:
                continue
            calls.append(
                FrontendApiCall(
                    method=method,
                    path=path,
                    source=relative_name,
                    line=source.count("\n", 0, match.start()) + 1,
                )
            )
    return calls


def _add_registered_route(
    routes: set[tuple[str, str]], path: object, methods: object
) -> None:
    if not isinstance(path, str) or not isinstance(methods, (set, frozenset, list, tuple)):
        return
    for value in methods:
        method = str(value).upper()
        if method in AUDIT_METHODS:
            routes.add((method, path))


def _registered_routes() -> set[tuple[str, str]]:
    routes: set[tuple[str, str]] = set()
    for route in fastapi_app.routes:
        if type(route).__name__ == "_IncludedRouter" and hasattr(route, "effective_candidates"):
            for candidate in route.effective_candidates():  # type: ignore[attr-defined]
                original = getattr(candidate, "original_route", None)
                path = getattr(candidate, "path", None) or getattr(original, "path", None)
                methods = getattr(original, "methods", None) or getattr(candidate, "methods", None)
                _add_registered_route(routes, path, methods)
            continue
        _add_registered_route(routes, getattr(route, "path", None), getattr(route, "methods", None))
    return routes


def _segment_regex(segment: str) -> str:
    pieces: list[str] = []
    last = 0
    for match in re.finditer(r"\{[^}]+\}", segment):
        pieces.append(re.escape(segment[last : match.start()]))
        pieces.append(r"[^/]+")
        last = match.end()
    pieces.append(re.escape(segment[last:]))
    return "".join(pieces)


def _paths_match(frontend_path: str, registered_path: str) -> bool:
    frontend_parts = [part for part in frontend_path.strip("/").split("/") if part]
    registered_parts = [part for part in registered_path.strip("/").split("/") if part]
    if len(frontend_parts) != len(registered_parts):
        return False
    for frontend_part, registered_part in zip(frontend_parts, registered_parts):
        frontend_has_param = "{" in frontend_part or "}" in frontend_part
        registered_has_param = "{" in registered_part or "}" in registered_part
        if not frontend_has_param and not registered_has_param:
            if frontend_part != registered_part:
                return False
            continue
        pattern = _segment_regex(
            frontend_part if frontend_has_param else registered_part
        )
        candidate = registered_part if frontend_has_param else frontend_part
        if re.fullmatch(pattern, candidate) is None:
            return False
    return True


def _is_route_missing(response) -> bool:
    if response.status_code != 404:
        return False
    try:
        detail = response.json().get("detail")
    except Exception:
        return True
    return detail == "Not Found"


def _assert_route_exists(response, method: str, path: str) -> None:
    assert not _is_route_missing(response), (
        f"Route missing: {method} {path} -> {response.status_code} {response.text}"
    )


def _register_and_login(client: TestClient, phone: str, role: str, password: str = "password123") -> str:
    req = client.post("/auth/otp/request", json={"phone": phone, "role": role})
    assert req.status_code == 200, req.text
    otp = req.json()["otp"]
    verify = client.post("/auth/otp/verify", json={"phone": phone, "code": otp})
    assert verify.status_code == 200, verify.text
    token = verify.json()["access_token"]
    set_pw = client.post(
        "/auth/set-password",
        json={"password": password, "full_name": f"{role.title()} User"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert set_pw.status_code == 200, set_pw.text
    login = client.post("/auth/login", json={"phone": phone, "password": password})
    assert login.status_code == 200, login.text
    return login.json()["access_token"]


def test_primary_api_routes_respond_without_404(client: TestClient) -> None:
    owner_token = _register_and_login(client, "+919900000101", "owner")
    user_token = _register_and_login(client, "+919900000102", "user")
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    user_headers = {"Authorization": f"Bearer {user_token}"}

    # Primary auth/public endpoints
    basic_checks = [
        ("POST", "/auth/phone-status", {"json": {"phone": "+919900000199"}}),
        ("POST", "/auth/otp/request", {"json": {"phone": "+919900000103", "role": "user"}}),
        ("POST", "/auth/login", {"json": {"phone": "+919900000102", "password": "password123"}}),
        ("GET", "/auth/me", {"headers": user_headers}),
        ("GET", "/health", {}),
        ("GET", "/venues/search?city=Delhi", {}),
        ("GET", "/venues/pricing-info", {"headers": owner_headers}),
        ("GET", "/venues/mine", {"headers": owner_headers}),
        ("GET", "/bookings/me?limit=10&offset=0", {"headers": user_headers}),
        ("GET", "/api/v1/owner/bookings?date_filter=all&limit=15&offset=0", {"headers": owner_headers}),
    ]
    for method, path, kwargs in basic_checks:
        response = client.request(method, path, **kwargs)
        _assert_route_exists(response, method, path)

    # Create minimal venue/facility/slot/booking to exercise id-based routes
    venue_payload = {
        "name": "Smoke Venue",
        "city": "Delhi",
        "address": "123 Test St",
        "description": "Smoke test venue",
        "contact_phone": "+919900000101",
        "latitude": 28.6139,
        "longitude": 77.2090,
    }
    r = client.post("/venues", json=venue_payload, headers=owner_headers)
    _assert_route_exists(r, "POST", "/venues")
    assert r.status_code == 201, r.text
    venue = r.json()

    # The owner dashboard's staff endpoints must resolve for a concrete venue id.
    staff_list = client.get(
        f"/api/v1/owner/venues/{venue['id']}/staff", headers=owner_headers
    )
    _assert_route_exists(staff_list, "GET", f"/api/v1/owner/venues/{venue['id']}/staff")
    assert staff_list.status_code == 200, staff_list.text

    staff_add = client.post(
        f"/api/v1/owner/venues/{venue['id']}/staff",
        json={"staff_name": "Smoke Staff", "staff_phone": "+919900000151"},
        headers=owner_headers,
    )
    _assert_route_exists(staff_add, "POST", f"/api/v1/owner/venues/{venue['id']}/staff")
    assert staff_add.status_code == 201, staff_add.text
    staff_id = staff_add.json()["id"]

    staff_delete = client.delete(
        f"/api/v1/owner/venues/{venue['id']}/staff/{staff_id}", headers=owner_headers
    )
    _assert_route_exists(
        staff_delete, "DELETE", f"/api/v1/owner/venues/{venue['id']}/staff/{staff_id}"
    )
    assert staff_delete.status_code == 200, staff_delete.text

    # Some deployments require registration payment before adding facilities.
    pay_reg = client.post(f"/venues/{venue['id']}/pay-registration", headers=owner_headers)
    _assert_route_exists(pay_reg, "POST", f"/venues/{venue['id']}/pay-registration")
    if pay_reg.status_code == 201:
        order_id = pay_reg.json().get("gateway_order_id")
        if order_id:
            confirm = client.post(f"/payments/mock-confirm/{order_id}", headers=owner_headers)
            _assert_route_exists(confirm, "POST", f"/payments/mock-confirm/{order_id}")
            assert confirm.status_code == 200, confirm.text

    facility_payload = {
        "name": "Court 1",
        "sport_or_category": "badminton",
        "is_paid_booking": False,
        "price_per_slot_paise": 0,
        "slot_duration_minutes": 60,
        "payment_mode": "BOTH",
    }
    r = client.post(f"/venues/{venue['id']}/facilities", json=facility_payload, headers=owner_headers)
    _assert_route_exists(r, "POST", f"/venues/{venue['id']}/facilities")
    assert r.status_code == 201, r.text
    facility = r.json()

    r = client.get(f"/venues/code/{venue['venue_code']}")
    _assert_route_exists(r, "GET", f"/venues/code/{venue['venue_code']}")
    assert r.status_code == 200, r.text

    r = client.get(f"/venues/{venue['id']}/facilities", headers=owner_headers)
    _assert_route_exists(r, "GET", f"/venues/{venue['id']}/facilities")
    assert r.status_code == 200, r.text

    slot_resp = client.post(
        f"/facilities/{facility['id']}/slots/generate",
        json={"start_date": "2026-11-25", "end_date": "2026-11-25", "open_time": "09:00", "close_time": "10:00"},
        headers=owner_headers,
    )
    _assert_route_exists(slot_resp, "POST", f"/facilities/{facility['id']}/slots/generate")
    assert slot_resp.status_code == 201, slot_resp.text
    generated_slots = slot_resp.json()['slots']
    assert generated_slots, slot_resp.text
    slot_id = generated_slots[0]["id"]

    r = client.get(f"/facilities/{facility['id']}/slots?slot_date=2026-11-25")
    _assert_route_exists(r, "GET", f"/facilities/{facility['id']}/slots")
    assert r.status_code == 200, r.text

    booking_resp = client.post("/bookings", json={"slot_id": slot_id, "payment_method": "PAY_AT_VENUE"}, headers=user_headers)
    _assert_route_exists(booking_resp, "POST", "/bookings")
    assert booking_resp.status_code == 201, booking_resp.text
    booking_code = booking_resp.json()["booking_code"]

    for method, path, kwargs in [
        ("GET", f"/bookings/{booking_code}/ticket", {}),
        ("GET", f"/bookings/{booking_code}/ticket-qr", {}),
    ]:
        resp = client.request(method, path, **kwargs)
        _assert_route_exists(resp, method, path)
        assert resp.status_code == 200, resp.text

    owner_bookings = client.get("/api/v1/owner/bookings?date_filter=all&limit=15&offset=0", headers=owner_headers)
    _assert_route_exists(owner_bookings, "GET", "/api/v1/owner/bookings")
    assert owner_bookings.status_code == 200, owner_bookings.text
    owner_payload = owner_bookings.json()
    items = owner_payload.get("items") or owner_payload.get("bookings") or []
    assert items, owner_bookings.text
    booking_id = items[0]["id"]

    r = client.post(f"/api/v1/owner/bookings/{booking_id}/check-in", headers=owner_headers)
    _assert_route_exists(r, "POST", f"/api/v1/owner/bookings/{booking_id}/check-in")
    assert r.status_code in {200, 400, 409}, r.text

    # Additional primary owner/booking/auth route existence checks (state may vary, but route must exist)
    extra_checks = [
        ("POST", f"/api/v1/owner/bookings/{booking_id}/mark-paid", {"headers": owner_headers}),
        ("POST", f"/api/v1/owner/bookings/{booking_id}/no-show", {"headers": owner_headers}),
        ("POST", f"/api/v1/owner/bookings/{booking_id}/cancel", {"json": {"reason": "test"}, "headers": owner_headers}),
        ("POST", "/auth/otp/verify", {"json": {"phone": "+919900000199", "code": "000000"}}),
        ("POST", "/auth/reset-password", {"json": {"phone": "+919900000199", "code": "000000", "new_password": "password123"}}),
    ]
    for method, path, kwargs in extra_checks:
        resp = client.request(method, path, **kwargs)
        _assert_route_exists(resp, method, path)


def test_owner_staff_routes_are_registered() -> None:
    expected = {
        ("GET", STAFF_ROUTE_PREFIX),
        ("POST", STAFF_ROUTE_PREFIX),
        ("DELETE", STAFF_ROUTE_PREFIX + "/{staff_id}"),
    }
    missing = sorted(expected - _registered_routes())
    assert not missing, f"Missing owner staff routes: {missing}"


def test_player_join_defaults_and_ticket_fields(client: TestClient) -> None:
    """Sports units allow joins, appointment units do not, and tickets expose it."""
    from datetime import date, timedelta

    owner_token = _register_and_login(client, "+919900000201", "owner")
    user_token = _register_and_login(client, "+919900000202", "user")
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    user_headers = {"Authorization": f"Bearer {user_token}"}

    venue = client.post(
        "/venues",
        json={
            "name": "Player Join Smoke Venue",
            "city": "Pune",
            "address": "1 Smoke Road",
            "contact_phone": "+919900000201",
            # This test books two free units on the same day for one player.
            "max_free_bookings_per_day": 0,
        },
        headers=owner_headers,
    )
    assert venue.status_code == 201, venue.text
    venue_id = venue.json()["id"]
    pay = client.post(f"/venues/{venue_id}/pay-registration", headers=owner_headers)
    if pay.status_code == 201 and pay.json().get("gateway_order_id"):
        client.post(f"/payments/mock-confirm/{pay.json()['gateway_order_id']}")

    def _facility(name: str, category: str) -> dict:
        response = client.post(
            f"/venues/{venue_id}/facilities",
            json={
                "name": name,
                "sport_or_category": category,
                "category": category,
                "is_paid_booking": False,
                "price_per_slot_paise": 0,
                "slot_duration_minutes": 60,
                "payment_mode": "BOTH",
            },
            headers=owner_headers,
        )
        assert response.status_code == 201, response.text
        return response.json()

    sports = _facility("Court 1", "Badminton")
    private = _facility("Consult Room 1", "Dental")
    assert sports["allow_player_joins"] is True
    assert private["allow_player_joins"] is False

    patched = client.patch(
        f"/venues/{venue_id}/facilities/{private['id']}",
        json={"allow_player_joins": True},
        headers=owner_headers,
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["allow_player_joins"] is True
    client.patch(
        f"/venues/{venue_id}/facilities/{private['id']}",
        json={"allow_player_joins": False},
        headers=owner_headers,
    )

    bulk = client.patch(
        f"/api/v1/venues/{venue_id}/categories/bulk-update",
        json={"category": "Badminton", "allow_player_joins": False},
        headers=owner_headers,
    )
    assert bulk.status_code == 200, bulk.text
    client.patch(
        f"/api/v1/venues/{venue_id}/categories/bulk-update",
        json={"category": "Badminton", "allow_player_joins": True},
        headers=owner_headers,
    )

    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    tickets: dict[str, dict] = {}
    booking_ids: dict[str, int] = {}
    for key, facility in (("sports", sports), ("private", private)):
        generated = client.post(
            f"/facilities/{facility['id']}/slots/generate",
            json={
                "start_date": tomorrow,
                "end_date": tomorrow,
                "open_time": "09:00",
                "close_time": "10:00",
            },
            headers=owner_headers,
        )
        assert generated.status_code == 201, generated.text
        slot_id = generated.json()["slots"][0]["id"]
        booked = client.post(
            "/bookings",
            json={"slot_id": slot_id, "payment_method": "PAY_AT_VENUE"},
            headers=user_headers,
        )
        assert booked.status_code == 201, booked.text
        booking_ids[key] = int(booked.json()["id"])
        ticket = client.get(f"/bookings/{booked.json()['booking_code']}/ticket")
        assert ticket.status_code == 200, ticket.text
        tickets[key] = ticket.json()

    assert tickets["sports"]["allow_player_joins"] is True
    assert tickets["sports"]["participants"] == []
    assert tickets["private"]["allow_player_joins"] is False
    assert tickets["private"]["participants"] == []

    blocked = client.post(
        f"/bookings/{booking_ids['private']}/open-game",
        json={"is_open_game": True, "players_needed": 2},
        headers=user_headers,
    )
    assert blocked.status_code == 409, blocked.text
    assert "Player joins are disabled" in blocked.json()["detail"]


def test_frontend_api_calls_match_registered_routes() -> None:
    calls = _frontend_api_calls()
    assert calls, "No frontend API calls were extracted; the audit is not running."
    routes = _registered_routes()

    unmatched: list[str] = []
    for call in calls:
        matches = any(
            call.method == method and _paths_match(call.path, registered_path)
            for method, registered_path in routes
        )
        if not matches:
            unmatched.append(
                f"{call.source}:{call.line}: {call.method} {call.path}"
            )

    staff_calls = {
        (call.method, call.path) for call in calls if "/staff" in call.path
    }
    expected_staff_calls = {
        ("GET", "/api/v1/owner/venues/{param}/staff"),
        ("POST", "/api/v1/owner/venues/{param}/staff"),
        ("DELETE", "/api/v1/owner/venues/{param}/staff/{param}"),
    }
    assert staff_calls == expected_staff_calls, (
        f"Expected all three staff calls in the audit, got: {sorted(staff_calls)}"
    )
    assert not unmatched, (
        "Frontend API calls without a registered FastAPI route/method:\n"
        + "\n".join(unmatched)
    )


def test_public_venue_discovery_route_is_registered() -> None:
    """The storefront's anonymous discovery feed has a real GET route."""
    assert ("GET", "/api/v1/public/venues") in _registered_routes()


def test_public_venue_discovery_filters_and_payload(client: TestClient) -> None:
    """Only paid, unsuspended, verified venues are returned with safe card fields."""
    from sqlalchemy import select
    from app.models.slot import Slot
    from app.models.user import User
    from app.models.venue import Venue
    from tests.conftest import TestingSessionLocal

    owner_token = _register_and_login(client, "+919900000301", "owner")
    headers = {"Authorization": f"Bearer {owner_token}"}

    # Four venues are created below to prove unverified venues stay hidden from
    # public discovery; lift the default per-owner venue cap first.
    with TestingSessionLocal() as db:
        owner_row = db.execute(
            select(User).where(User.phone == "+919900000301")
        ).scalars().first()
        if owner_row is not None:
            owner_row.max_venues = 10
            db.commit()

    def _venue(name: str, city: str, address: str) -> dict:
        response = client.post(
            "/venues",
            json={
                "name": name,
                "city": city,
                "address": address,
                "about_text": f"{name} description",
                "contact_phone": "+919900000301",
            },
            headers=headers,
        )
        assert response.status_code == 201, response.text
        venue = dict(response.json())
        # The API allows only one pending venue per owner; clear each registration
        # before creating the next one, then set the final states directly below.
        payment = client.post(
            f"/venues/{venue['id']}/pay-registration", headers=headers
        )
        assert payment.status_code == 201, payment.text
        order_id = payment.json().get("gateway_order_id")
        if order_id:
            confirmed = client.post(
                f"/payments/mock-confirm/{order_id}", headers=headers
            )
            assert confirmed.status_code == 200, confirmed.text
        return venue

    visible = _venue("Discovery Badminton Hub", "Pune", "12 Kharadi Road")
    suspended = _venue("Discovery Dental Suite", "Pune", "8 Baner Road")
    unpaid = _venue("Discovery Unpaid Studio", "Mumbai", "4 Andheri Lane")
    unverified = _venue("Discovery Unverified Court", "Pune", "9 Wadgaon Sheri Road")

    facility = client.post(
        f"/venues/{visible['id']}/facilities",
        json={
            "name": "Court 1",
            "category": "Badminton",
            "sport_or_category": "Badminton",
            "is_paid_booking": True,
            "price_per_slot_paise": 30_000,
            "slot_duration_minutes": 60,
            "payment_mode": "BOTH",
        },
        headers=headers,
    )
    assert facility.status_code == 201, facility.text

    unverified_facility = client.post(
        f"/venues/{unverified['id']}/facilities",
        json={
            "name": "Court 1",
            "category": "Badminton",
            "sport_or_category": "Badminton",
            "is_paid_booking": True,
            "price_per_slot_paise": 25_000,
            "slot_duration_minutes": 60,
            "payment_mode": "BOTH",
        },
        headers=headers,
    )
    assert unverified_facility.status_code == 201, unverified_facility.text

    with TestingSessionLocal() as db:
        for venue_id, is_active in (
            (visible["id"], True),
            (suspended["id"], True),
            (unpaid["id"], False),
            (unverified["id"], True),
        ):
            row = db.get(Venue, int(venue_id))
            assert row is not None
            row.is_paid_active = is_active
        verified = db.get(Venue, int(visible["id"]))
        assert verified is not None
        verified.is_verified = True
        paused = db.get(Venue, int(suspended["id"]))
        assert paused is not None
        paused.suspension_reason = "Safety inspection"
        # Discovery only surfaces venues with a real upcoming open slot.
        for slot_facility_id in (
            int(facility.json()["id"]),
            int(unverified_facility.json()["id"]),
        ):
            db.add(
                Slot(
                    facility_id=slot_facility_id,
                    slot_date=datetime.now(ZoneInfo("Asia/Kolkata")).date()
                    + timedelta(days=1),
                    start_time=time(10, 0),
                    end_time=time(11, 0),
                    status="available",
                )
            )
        db.commit()

    response = client.get("/api/v1/public/venues", params={"limit": 24})
    assert response.status_code == 200, response.text
    cards = response.json()
    codes = {card["venue_code"] for card in cards}
    assert visible["venue_code"] in codes
    assert suspended["venue_code"] not in codes
    assert unpaid["venue_code"] not in codes
    assert unverified["venue_code"] not in codes

    card = next(item for item in cards if item["venue_code"] == visible["venue_code"])
    assert card["slug"] == visible["venue_code"]
    assert card["name"] == visible["name"]
    assert card["city"] == "Pune"
    assert card["about_text"] == f"{visible['name']} description"
    assert card["categories"] == ["Badminton"]
    assert card["starting_price_paise"] == 30_000
    assert card["is_verified"] is True
    assert "cover_photo_url" in card
    for secret_key in (
        "contact_phone",
        "owner_upi_id",
        "upi_id",
        "razorpay_key_id",
        "razorpay_key_secret",
    ):
        assert secret_key not in card

    for term in ("Discovery Badminton", "Kharadi", "badminton"):
        filtered = client.get("/api/v1/public/venues", params={"q": term})
        assert filtered.status_code == 200, filtered.text
        assert [item["venue_code"] for item in filtered.json()] == [
            visible["venue_code"]
        ]

    for term in ("Discovery Dental", "Discovery Unpaid", "Discovery Unverified", "Baner", "Wadgaon"):
        filtered = client.get("/api/v1/public/venues", params={"q": term})
        assert filtered.status_code == 200, filtered.text
        assert filtered.json() == []


def test_landing_page_marketing_contract(client: TestClient) -> None:
    """The front page ships the exact industry-neutral marketing copy and shared design assets."""
    response = client.get("/")
    assert response.status_code == 200, response.text
    html = response.text

    assert "<title>EzziBook — Book venues, courts &amp; appointments in seconds</title>" in html
    assert "Book venues, courts &amp; appointments in seconds" in html
    assert "Instant confirmation · Digital QR Entry Pass" in html
    assert 'id="live-venues"' in html
    assert 'id="venue-search"' in html
    assert 'id="discovery-form"' in html
    assert 'href="/login?mode=owner"' in html
    assert 'href="/my-bookings"' in html
    assert "/static/css/tokens.css" in html
    assert "/static/css/components.css" in html
    assert "app.js?v=47" in html


def test_shared_cache_bust_matches_current_app_js() -> None:
    """Every legacy page loads the same current app.js build."""
    pages = (
        "index.html",
        "book.html",
        "ticket.html",
        "my-bookings.html",
        "owner.html",
        "admin.html",
        "login.html",
    )
    for name in pages:
        html = (STATIC_DIR / name).read_text(encoding="utf-8")
        assert "app.js?v=47" in html, f"{name} is not on the current app.js build"
        assert "app.js?v=39" not in html, f"{name} still references the old build"
