"""Real-browser end-to-end checks for EzziBook.

The FastAPI app runs in-process on a local ephemeral port against the shared
PostgreSQL ``TEST_DATABASE_URL``; headless Chromium drives the real HTML/JS at
both a desktop (1280x800) and a mobile (375x812) viewport.

Run with::

    .\\.venv\\Scripts\\python.exe -m pytest -q tests/test_browser_e2e.py
"""

from __future__ import annotations

import json
import re
import socket
import threading
import time as time_module
from collections.abc import Generator
from datetime import date, time as dt_time, timedelta
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import httpx
import pytest
import uvicorn
from playwright.sync_api import Browser, Page, expect, sync_playwright

from app.core.config import settings
from app.core.database import Base
from app.main import app as fastapi_app
from app.models.booking import Booking
from app.models.slot import Slot
from app.services import auth_service, whatsapp_service
from tests.conftest import TestingSessionLocal, test_engine

DESKTOP_VIEWPORT: dict[str, int] = {"width": 1280, "height": 800}
MOBILE_VIEWPORT: dict[str, int] = {"width": 375, "height": 812}

_IDT_OFFSET = timedelta(hours=5, minutes=30)


def _ist_today() -> date:
    """Return today's date in Asia/Kolkata, matching the application clock."""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).astimezone(
        timezone(_IDT_OFFSET)
    ).date()


def _free_port() -> int:
    """Reserve (then release) an ephemeral localhost TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _phone() -> str:
    """Return a unique, syntactically valid Indian mobile number."""
    return "+919" + f"{uuid4().int % 1_000_000_000:09d}"


def _request(
    base_url: str,
    method: str,
    path: str,
    *,
    token: str | None = None,
    payload: dict[str, Any] | None = None,
) -> Any:
    """Make an authenticated JSON request against the live test server."""
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with httpx.Client(base_url=base_url, timeout=30.0) as client:
        response = client.request(method, path, json=payload, headers=headers)
    assert response.status_code < 400, (
        f"{method} {path} returned {response.status_code}: {response.text}"
    )
    return response.json()


def _register(base_url: str, role: str, phone: str | None = None) -> tuple[str, str]:
    """Register a fresh user through OTP and return (token, phone)."""
    phone = phone or _phone()
    requested = _request(
        base_url, "POST", "/auth/otp/request", payload={"phone": phone, "role": role}
    )
    verified = _request(
        base_url,
        "POST",
        "/auth/otp/verify",
        payload={"phone": phone, "code": requested["otp"]},
    )
    return str(verified["access_token"]), phone


def _create_paid_venue(base_url: str, token: str, name: str) -> dict[str, Any]:
    """Create a venue and clear its registration payment through the API."""
    venue = _request(
        base_url,
        "POST",
        "/venues",
        token=token,
        payload={"name": name, "address": "12 E2E Road", "city": "Pune"},
    )
    payment = _request(
        base_url,
        "POST",
        f"/venues/{venue['id']}/pay-registration",
        token=token,
    )
    _request(
        base_url,
        "POST",
        f"/payments/mock-confirm/{payment['gateway_order_id']}",
    )
    return dict(venue)


def _bulk_units(
    base_url: str,
    token: str,
    venue_id: int,
    category: str,
    prefix: str,
    count: int,
    price_paise: int,
    is_paid: bool,
) -> list[dict[str, Any]]:
    """Create numbered units through the owner bulk endpoint."""
    result = _request(
        base_url,
        "POST",
        f"/api/v1/venues/{venue_id}/facilities/bulk",
        token=token,
        payload={
            "category": category,
            "unit_prefix": prefix,
            "start_number": 1,
            "count": count,
            "price_per_slot": price_paise,
            "is_paid": is_paid,
            "slot_duration_minutes": 60,
        },
    )
    return [dict(item) for item in result]


def _generate_slots(
    base_url: str, token: str, facility_id: int, start: date, end: date
) -> None:
    """Generate one month of slots for a unit."""
    _request(
        base_url,
        "POST",
        f"/facilities/{facility_id}/slots/generate",
        token=token,
        payload={
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "open_time": "06:00",
            "close_time": "22:00",
            "weekly_off_days": [],
            "break_start": None,
            "break_end": None,
            "weekend_price": None,
            "apply_to_category": False,
        },
    )


def _seed_past_booking(venue_id: int, facility_id: int, user_id: int) -> None:
    """Add a completed historical booking so DELETE archives instead of purging."""
    past_day = _ist_today() - timedelta(days=30)
    with TestingSessionLocal() as db:
        slot = Slot(
            facility_id=facility_id,
            slot_date=past_day,
            start_time=dt_time(9, 0),
            end_time=dt_time(10, 0),
            status="booked",
        )
        db.add(slot)
        db.flush()
        booking = Booking(
            booking_code=f"EB{uuid4().hex[:10].upper()}",
            user_id=user_id,
            slot_id=slot.id,
            facility_id=facility_id,
            venue_id=venue_id,
            slot_date=past_day,
            start_time=dt_time(9, 0),
            amount_paise=30_000,
            status="completed",
            payment_status="PAID",
        )
        db.add(booking)
        db.commit()


def _owner_facilities(
    base_url: str, token: str, venue_id: int
) -> list[dict[str, Any]]:
    """List a venue's facilities as the owner sees them."""
    result = _request(base_url, "GET", f"/venues/{venue_id}/facilities", token=token)
    return [dict(item) for item in result]


def _new_page(
    browser: Browser,
    viewport: dict[str, int],
    token: str | None = None,
    full_name: str = "E2E Owner",
    role: str = "owner",
) -> tuple[Any, Page]:
    """Create an isolated browser context and page for a viewport."""
    context = browser.new_context(
        viewport=viewport,
        is_mobile=viewport == MOBILE_VIEWPORT,
        has_touch=viewport == MOBILE_VIEWPORT,
        device_scale_factor=1,
        accept_downloads=True,
    )
    if token:
        # Guard the write: init scripts also run on about:blank where storage is
        # unavailable, and that would surface as a spurious pageerror.
        script = (
            "try { if (location.protocol === 'http:' || location.protocol === 'https:') {"
            "localStorage.setItem('ezzibook_token', " + json.dumps(token) + ");"
            "localStorage.setItem('ezzibook_role', " + json.dumps(role) + ");"
            "localStorage.setItem('ezzibook_phone', '9999999999');"
            "localStorage.setItem('ezzibook_full_name', " + json.dumps(full_name) + ");"
            "} } catch (err) {}"
        )
        context.add_init_script(script=script)
    page = context.new_page()
    return context, page


def _attach_error_collectors(page: Page) -> dict[str, list[str]]:
    """Capture uncaught page errors and console.error events."""
    captured: dict[str, list[str]] = {"pageerror": [], "console_error": []}
    page.on("pageerror", lambda exc: captured["pageerror"].append(str(exc)))
    page.on(
        "console",
        lambda msg: captured["console_error"].append(msg.text)
        if msg.type == "error"
        else None,
    )
    return captured


def _assert_clean(captured: dict[str, list[str]], label: str) -> None:
    """Fail if the browser reported any uncaught JS or console errors."""
    assert not captured["pageerror"], (
        f"{label}: uncaught pageerror events: {captured['pageerror']}"
    )
    assert not captured["console_error"], (
        f"{label}: console.error events: {captured['console_error']}"
    )


def _assert_no_horizontal_overflow(page: Page, label: str) -> None:
    """Assert the document does not scroll horizontally at this viewport."""
    metrics = page.evaluate(
        "() => ({scrollWidth: document.documentElement.scrollWidth, "
        "innerWidth: window.innerWidth})"
    )
    assert int(metrics["scrollWidth"]) <= int(metrics["innerWidth"]), (
        f"{label}: horizontal overflow scrollWidth={metrics['scrollWidth']} "
        f"innerWidth={metrics['innerWidth']}"
    )


def _record_dialogs(page: Page, *, accept: bool = True) -> list[str]:
    """Capture window.confirm prompts and accept (or dismiss) them."""
    messages: list[str] = []

    def _on_dialog(dialog: Any) -> None:
        messages.append(dialog.message)
        if accept:
            dialog.accept()
        else:
            dialog.dismiss()

    page.on("dialog", _on_dialog)
    return messages


def _pick_category(page: Page, category: str) -> None:
    """Select a category pill in the new category-first booking flow."""
    tab = page.locator(f'#category-tabs [data-category="{category}"]')
    expect(tab).to_be_visible(timeout=25_000)
    tab.click()
    expect(tab).to_have_class(re.compile(r"bg-emerald-600"), timeout=25_000)


def _pick_tomorrow(page: Page) -> None:
    """Choose tomorrow via the date input to avoid passed IST slots."""
    tomorrow = (_ist_today() + timedelta(days=1)).isoformat()
    page.locator("#slot-date").evaluate(
        "(el, value) => { el.value = value; el.dispatchEvent(new Event('change', {bubbles: true})); }",
        tomorrow,
    )


def _open_unit_picker(page: Page) -> Any:
    """Open the inline unit picker (Court / Turf dropdown) for the chosen time.

    The first bookable time group is auto-selected once a category and date load,
    so the unit picker is already on screen. Tapping the trigger reveals the unit
    checkboxes ("-- Select Court / Turf --" on sports venues, "-- Select Unit --"
    elsewhere).
    """
    trigger = page.locator("#court-trigger")
    expect(trigger).to_be_visible(timeout=25_000)
    trigger.click()
    dropdown = page.locator("#court-dropdown")
    expect(dropdown).to_be_visible(timeout=25_000)
    return dropdown


def _check_unit(page: Page, name: str) -> None:
    """Toggle a unit by its visible label in the open unit picker.

    The checkbox itself is ``sr-only``; clicking the wrapping label is the
    reliable, user-visible way to select a unit.
    """
    page.locator("#court-options label", has_text=name).first.click()


def _add_button(page: Page, viewport: dict[str, int]) -> Any:
    """The Add to Cart CTA lives in the inline unit picker at both sizes."""
    return page.locator("#court-add")


def _human_date(value: date) -> str:
    """Render a date exactly as the selected-date badge does."""
    return f"{value.strftime('%a')}, {value.day} {value.strftime('%b')} {value.year}"


def _open_owner_sidebar(page: Page) -> None:
    """Mobile: the owner sidebar is an off-canvas slide-over; open it first."""
    toggle = page.locator("#sidebar-toggle")
    if toggle.count() and toggle.is_visible():
        toggle.click()
        expect(page.locator("#ezb-sidebar")).to_have_class(
            re.compile(r"is-open"), timeout=25_000
        )


def _open_category_bulk_editor(page: Page) -> None:
    """Expand the collapsible "Edit Category Pricing & Rules" accordion."""
    details = page.locator(
        'details:has([data-category-bulk][data-category="Badminton"])'
    )
    if details.get_attribute("open") is None:
        details.locator("summary").click()


def _reveal_owner_card(page: Page, facility_id: int, timeout_ms: int = 25_000) -> Any:
    """Open every ancestor accordion so an owner unit card is interactable."""
    card = page.locator(f'[data-facility-card="{facility_id}"]')
    accordions = card.locator("xpath=ancestor::details")
    for index in range(accordions.count() - 1, -1, -1):
        accordion = accordions.nth(index)
        if not accordion.evaluate("(el) => el.open"):
            accordion.locator("summary").first.click()
    expect(card).to_be_visible(timeout=timeout_ms)
    return card


def _wait_for_owner_card_button(page: Page, facility_id: int, selector: str) -> Any:
    """Retry revealing a card until its expected action button is visible."""
    deadline = time_module.monotonic() + 25.0
    while time_module.monotonic() < deadline:
        try:
            # Use a short inner timeout so a list re-render can be retried instead
            # of consuming the whole deadline on one collapsed accordion.
            card = _reveal_owner_card(page, facility_id, timeout_ms=2_000)
            button = card.locator(selector).first
            if button.count():
                button.wait_for(state="visible", timeout=1_000)
                return button
        except Exception:
            pass
        page.wait_for_timeout(250)
    raise AssertionError(
        f"Owner card {facility_id} never exposed visible button {selector}"
    )



@pytest.fixture(scope="module")
def live_server() -> Generator[str, None, None]:
    """Run the app with lifespan on an ephemeral port against the test DB."""
    Base.metadata.drop_all(bind=test_engine)
    Base.metadata.create_all(bind=test_engine)
    fastapi_app.dependency_overrides.clear()
    # Every E2E test registers fresh OTP users from 127.0.0.1; raise the
    # per-IP window for this in-process test server so the suite is stable.
    original_ip_limit = auth_service.OTP_IP_LIMIT
    auth_service.OTP_IP_LIMIT = 10_000

    port = _free_port()
    config = uvicorn.Config(
        fastapi_app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        lifespan="on",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="e2e-uvicorn", daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time_module.monotonic() + 30.0
    while time_module.monotonic() < deadline:
        if not thread.is_alive():
            raise RuntimeError("E2E uvicorn server exited before becoming ready")
        try:
            with httpx.Client(base_url=base_url, timeout=2.0) as client:
                if client.get("/health").status_code == 200:
                    break
        except httpx.HTTPError:
            pass
        time_module.sleep(0.1)
    else:
        raise TimeoutError("E2E uvicorn server did not become ready within 30s")

    yield base_url

    auth_service.OTP_IP_LIMIT = original_ip_limit
    server.should_exit = True
    thread.join(timeout=15)


@pytest.fixture(scope="module")
def browser_engine() -> Generator[Browser, None, None]:
    """Launch one headless Chromium instance for the module."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture()
def seeded_venue(
    live_server: str,
) -> Generator[dict[str, Any], None, None]:
    """Register an owner and create one paid venue with two categories + slots."""
    token, _ = _register(live_server, "owner")
    me = _request(live_server, "GET", "/auth/me", token=token)
    venue = _create_paid_venue(live_server, token, f"E2E Venue {uuid4().hex[:6]}")
    badminton = _bulk_units(
        live_server, token, venue["id"], "Badminton", "Court", 2, 30_000, True
    )
    table_tennis = _bulk_units(
        live_server, token, venue["id"], "Table Tennis", "Table", 1, 20_000, True
    )
    today = _ist_today()
    for facility in badminton + table_tennis:
        _generate_slots(
            live_server, token, facility["id"], today, today + timedelta(days=7)
        )
    yield {
        "base_url": live_server,
        "token": token,
        "user_id": int(me["id"]),
        "venue": venue,
        "badminton": badminton,
        "table_tennis": table_tennis,
    }


def test_desktop_owner_lifecycle(
    live_server: str, browser_engine: Browser
) -> None:
    """Desktop 1280x800: full owner UI lifecycle with zero browser errors."""
    token, _ = _register(live_server, "owner")
    me = _request(live_server, "GET", "/auth/me", token=token)
    venue = _create_paid_venue(live_server, token, f"E2E Owner {uuid4().hex[:6]}")

    context, page = _new_page(browser_engine, DESKTOP_VIEWPORT, token=token)
    errors = _attach_error_collectors(page)
    page.on("dialog", lambda dialog: dialog.accept())
    try:
        page.goto(f"{live_server}/owner", wait_until="domcontentloaded")
        expect(page.locator("#venues-list")).to_contain_text(
            venue["name"], timeout=25_000
        )

        # --- bulk add free units through the owner UI ---
        page.locator('[data-tab="venues"]').click()
        if not page.locator("#bulk-panel").evaluate("(el) => el.open"):
            page.locator("#bulk-panel summary").click()
        page.locator("#bulk-venue").select_option(str(venue["id"]))
        page.locator("#bulk-category").select_option("Badminton")
        page.locator("#bulk-paid").uncheck()
        page.locator("#bulk-count").fill("2")
        page.locator("#bulk-duration").fill("60")
        page.locator('#bulk-form button[type="submit"]').click()
        expect(page.locator("#venues-list")).to_contain_text(
            "Court 1", timeout=25_000
        )
        expect(page.locator("#venues-list")).to_contain_text("Court 2", timeout=25_000)

        units = _owner_facilities(live_server, token, venue["id"])
        assert len(units) == 2
        assert all(unit["price_per_slot_paise"] == 0 for unit in units)
        assert all(unit["category"] == "Badminton" for unit in units)

        # --- bulk edit category pricing: Free -> ₹300 ---
        _open_category_bulk_editor(page)
        bulk_form = page.locator('[data-category-bulk][data-category="Badminton"]')
        expect(bulk_form).to_be_visible(timeout=25_000)
        bulk_form.locator('[name="price"]').fill("300")
        # Paid/Free is an explicit choice; "Keep current" is the default.
        bulk_form.locator('[name="is_paid_booking"]').select_option("paid")
        bulk_form.locator('button[type="submit"]').click()
        expect(page.get_by_text("Updated 2 units", exact=False)).to_be_visible(
            timeout=25_000
        )
        units = _owner_facilities(live_server, token, venue["id"])
        assert all(unit["price_per_slot_paise"] == 30_000 for unit in units)
        expect(page.locator("#venues-list")).to_contain_text("₹300", timeout=25_000)

        # --- reverse the bulk price change: Paid ₹300 -> Free ₹0 ---
        _open_category_bulk_editor(page)
        bulk_form = page.locator('[data-category-bulk][data-category="Badminton"]')
        bulk_form.locator('[name="price"]').fill("0")
        bulk_form.locator('[name="is_paid_booking"]').select_option("free")
        bulk_form.locator('button[type="submit"]').click()
        expect(page.get_by_text("Updated 2 units", exact=False)).to_be_visible(
            timeout=25_000
        )
        units = _owner_facilities(live_server, token, venue["id"])
        assert all(
            unit["price_per_slot_paise"] == 0 and unit["is_paid_booking"] is False
            for unit in units
        )
        expect(page.locator("#venues-list")).to_contain_text("Free", timeout=25_000)
        # Restore the paid price for the remaining lifecycle checks.
        _open_category_bulk_editor(page)
        bulk_form = page.locator('[data-category-bulk][data-category="Badminton"]')
        bulk_form.locator('[name="price"]').fill("300")
        bulk_form.locator('[name="is_paid_booking"]').select_option("paid")
        bulk_form.locator('button[type="submit"]').click()
        expect(page.locator("#venues-list")).to_contain_text("₹300", timeout=25_000)

        # --- category player-join toggle: games -> appointments -> games ---
        assert all(unit["allow_player_joins"] is True for unit in units)
        expect(page.locator("#venues-list")).to_contain_text("Open Games")
        _open_category_bulk_editor(page)
        bulk_form = page.locator('[data-category-bulk][data-category="Badminton"]')
        bulk_form.locator('[name="allow_player_joins"]').uncheck()
        bulk_form.locator('button[type="submit"]').click()
        expect(page.locator("#venues-list")).to_contain_text(
            "Appointments", timeout=25_000
        )
        units = _owner_facilities(live_server, token, venue["id"])
        assert all(unit["allow_player_joins"] is False for unit in units)

        _open_category_bulk_editor(page)
        bulk_form = page.locator('[data-category-bulk][data-category="Badminton"]')
        bulk_form.locator('[name="allow_player_joins"]').check()
        bulk_form.locator('button[type="submit"]').click()
        expect(page.locator("#venues-list")).to_contain_text(
            "Open Games", timeout=25_000
        )
        units = _owner_facilities(live_server, token, venue["id"])
        assert all(unit["allow_player_joins"] is True for unit in units)

        # --- inline unit editor also persists the player-join flag ---
        card = page.locator(f'[data-facility-card="{units[0]["id"]}"]')
        card.locator("[data-toggle-facility-edit]").click()
        inline = card.locator("[data-facility-edit-form]")
        expect(inline).to_be_visible(timeout=25_000)
        inline.locator('[name="allow_player_joins"]').uncheck()
        inline.locator('button[type="submit"]').click()
        expect(page.get_by_text("Unit updated.", exact=False)).to_be_visible(
            timeout=25_000
        )
        updated = next(
            unit
            for unit in _owner_facilities(live_server, token, venue["id"])
            if unit["id"] == units[0]["id"]
        )
        assert updated["allow_player_joins"] is False

        # --- archive a booked unit, then reactivate it from the UI ---
        target = units[0]
        _seed_past_booking(venue["id"], target["id"], int(me["id"]))
        page.reload(wait_until="domcontentloaded")
        expect(page.locator("#venues-list")).to_contain_text(
            "Court 1", timeout=25_000
        )
        page.locator('[data-tab="venues"]').click()
        card = page.locator(f'[data-facility-card="{target["id"]}"]')
        expect(card).to_be_visible(timeout=25_000)
        card.locator("[data-delete-fac]").click()
        reactivate = page.locator(
            f'button.btn-reactivate-facility[data-reactivate-fac="{target["id"]}"]'
        )
        expect(reactivate).to_be_visible(timeout=25_000)
        expect(page.get_by_text("Unit archived", exact=False)).to_be_visible(
            timeout=25_000
        )
        archived = next(
            unit
            for unit in _owner_facilities(live_server, token, venue["id"])
            if unit["id"] == target["id"]
        )
        assert archived["is_active"] is False

        reactivate.click()
        expect(card.locator("[data-delete-fac]")).to_be_visible(timeout=25_000)
        expect(page.get_by_text("Unit reactivated.", exact=False)).to_be_visible(
            timeout=25_000
        )
        revived = next(
            unit
            for unit in _owner_facilities(live_server, token, venue["id"])
            if unit["id"] == target["id"]
        )
        assert revived["is_active"] is True

        # --- generate slots and verify the 30-day strip + history render ---
        page.locator('[data-tab="slots"]').click()
        expect(page.locator("#slot-facility")).to_be_visible(timeout=25_000)
        page.locator("#slot-facility").select_option(str(target["id"]))
        if page.locator("#bulk-tools-panel").evaluate("(el) => el.classList.contains('hidden')"):
            page.locator("#bulk-tools-toggle").click()
        expect(page.locator("#bulk-gen-form")).to_be_visible(timeout=25_000)
        today = _ist_today()
        page.locator('#bulk-gen-form [name="start_date"]').fill(today.isoformat())
        page.locator('#bulk-gen-form [name="end_date"]').fill(
            (today + timedelta(days=29)).isoformat()
        )
        page.locator('#bulk-gen-form button[type="submit"]').click()
        expect(page.locator("#schedule-date-strip [data-strip-date]")).to_have_count(
            30, timeout=25_000
        )
        expect(page.locator("#schedule-history-body")).to_contain_text(
            "SLOTS_GENERATED", timeout=25_000
        )
        assert int(page.locator("#schedule-history-count").inner_text()) >= 1

        _assert_clean(errors, "desktop /owner")
    finally:
        context.close()


def test_book_desktop_customer_lifecycle(
    seeded_venue: dict[str, Any], browser_engine: Browser
) -> None:
    """Desktop 1280x800: mandatory category -> time group -> multi-unit cart."""
    base_url = str(seeded_venue["base_url"])
    venue = seeded_venue["venue"]
    context, page = _new_page(browser_engine, DESKTOP_VIEWPORT)
    errors = _attach_error_collectors(page)
    try:
        page.goto(
            f"{base_url}/book/{venue['venue_code']}", wait_until="domcontentloaded"
        )
        expect(page.locator("#category-tabs")).to_contain_text(
            "Badminton", timeout=25_000
        )
        expect(page.locator("#category-hint")).to_contain_text(
            "Choose a category", timeout=25_000
        )
        expect(page.locator("#slot-grid")).to_contain_text("Choose a category")

        _pick_category(page, "Badminton")
        _pick_tomorrow(page)
        tomorrow = _ist_today() + timedelta(days=1)
        expect(page.locator("#selected-date-badge")).to_have_text(
            _human_date(tomorrow), timeout=25_000
        )
        expect(page.locator("#court-trigger")).to_contain_text(
            "-- Select Court / Turf --", timeout=25_000
        )
        _open_unit_picker(page)
        options = page.locator("#court-options")
        expect(options).to_contain_text("Court 1", timeout=25_000)
        expect(options).to_contain_text("Court 2", timeout=25_000)
        expect(options.locator("[data-facility-check]:not([disabled])")).to_have_count(
            2, timeout=25_000
        )
        _check_unit(page, "Court 1")
        _check_unit(page, "Court 2")
        page.locator("#court-add").click()
        toast = page.locator("#cart-toast")
        expect(toast).to_be_visible(timeout=25_000)
        expect(page.locator("#cart-toast-message")).to_contain_text(
            "Added Court 1 (", timeout=25_000
        )
        expect(page.locator("#cart-toast-message")).to_contain_text(
            "to cart +1 more", timeout=25_000
        )
        expect(page.locator("#cart-toast-view")).to_have_text("View Cart →")
        expect(page.locator("#cart-badge")).to_be_visible(timeout=25_000)
        expect(page.locator("#cart-badge")).to_contain_text("Cart • 2 • ₹600.00")
        expect(page.locator("#cart-total")).to_have_text("₹600.00", timeout=25_000)
        expect(page.locator("#cart-items")).to_contain_text("Court 1")
        expect(page.locator("#cart-items")).to_contain_text("Court 2")

        page.locator("#cart-toast-view").click()
        expect(page.locator("#cart-drawer")).to_be_visible(timeout=25_000)
        page.locator("#cart-close").click()

        _assert_clean(errors, "desktop /book/{slug}")
    finally:
        context.close()


def test_mobile_owner_has_no_errors_or_overflow(
    seeded_venue: dict[str, Any], browser_engine: Browser
) -> None:
    """Mobile 375x812: /owner renders without JS errors or horizontal scroll."""
    base_url = str(seeded_venue["base_url"])
    token = str(seeded_venue["token"])
    context, page = _new_page(browser_engine, MOBILE_VIEWPORT, token=token)
    errors = _attach_error_collectors(page)
    try:
        page.goto(f"{base_url}/owner", wait_until="domcontentloaded")
        expect(page.locator("#venues-list")).to_contain_text(
            seeded_venue["venue"]["name"], timeout=25_000
        )
        _assert_no_horizontal_overflow(page, "mobile /owner (default)")

        _open_owner_sidebar(page)
        page.locator('[data-tab="venues"]').click()
        expect(page.locator("#venues-list")).to_contain_text(
            "Court 1", timeout=25_000
        )
        _assert_no_horizontal_overflow(page, "mobile /owner (venues tab)")

        _open_owner_sidebar(page)
        page.locator('[data-tab="slots"]').click()
        expect(page.locator("#slot-facility")).to_be_visible(timeout=25_000)
        _assert_no_horizontal_overflow(page, "mobile /owner (slots tab)")

        _assert_clean(errors, "mobile /owner")
    finally:
        context.close()


def test_book_mobile_customer_lifecycle_no_overflow(
    seeded_venue: dict[str, Any], browser_engine: Browser
) -> None:
    """Mobile 375x812: category-first cart flow with no JS errors or overflow."""
    base_url = str(seeded_venue["base_url"])
    venue = seeded_venue["venue"]
    context, page = _new_page(browser_engine, MOBILE_VIEWPORT)
    errors = _attach_error_collectors(page)
    try:
        page.goto(
            f"{base_url}/book/{venue['venue_code']}", wait_until="domcontentloaded"
        )
        expect(page.locator("#category-tabs")).to_contain_text(
            "Badminton", timeout=25_000
        )
        _assert_no_horizontal_overflow(page, "mobile /book/{slug} (initial)")

        _pick_category(page, "Badminton")
        _pick_tomorrow(page)
        expect(page.locator("#selected-date-badge")).to_contain_text(
            _human_date(_ist_today() + timedelta(days=1)),
            timeout=25_000,
        )
        _open_unit_picker(page)
        options = page.locator("#court-options")
        expect(options).to_contain_text("Court 1", timeout=25_000)
        expect(options.locator("[data-facility-check]:not([disabled])")).to_have_count(
            2, timeout=25_000
        )
        _check_unit(page, "Court 1")
        _assert_no_horizontal_overflow(page, "mobile /book/{slug} (picker open)")

        page.locator("#court-add").click()
        expect(page.locator("#cart-toast")).to_be_visible(timeout=25_000)
        expect(page.locator("#cart-total")).to_have_text("₹300.00", timeout=25_000)

        # Adding on mobile opens the cart drawer directly; the floating
        # #cart-badge stays hidden at this width, so assert the drawer instead.
        expect(page.locator("#cart-drawer")).to_be_visible(timeout=25_000)
        expect(page.locator("#cart-items")).to_contain_text("Court 1", timeout=25_000)
        _assert_no_horizontal_overflow(page, "mobile /book/{slug} (cart open)")

        _assert_clean(errors, "mobile /book/{slug}")
    finally:
        context.close()


@pytest.mark.parametrize(
    ("viewport", "label"),
    [(DESKTOP_VIEWPORT, "desktop"), (MOBILE_VIEWPORT, "mobile")],
)
def test_book_selected_date_badge_and_future_date_strip(
    seeded_venue: dict[str, Any], browser_engine: Browser, viewport: dict[str, int], label: str
) -> None:
    """The date badge is always visible and the 6-pill strip follows the picker."""
    base_url = str(seeded_venue["base_url"])
    venue = seeded_venue["venue"]
    context, page = _new_page(browser_engine, viewport)
    errors = _attach_error_collectors(page)
    try:
        page.goto(
            f"{base_url}/book/{venue['venue_code']}", wait_until="domcontentloaded"
        )
        expect(page.locator("#selected-date-badge")).to_have_text(
            _human_date(_ist_today()), timeout=25_000
        )
        assert page.locator("#facility-select").count() == 0
        assert page.locator("#quick-dates [data-date]").count() == 6

        picked = _ist_today() + timedelta(days=3)
        picked_iso = picked.isoformat()
        page.locator("#slot-date").evaluate(
            "(el, value) => { el.value = value; el.dispatchEvent(new Event('change', {bubbles: true})); }",
            picked_iso,
        )
        expect(page.locator("#selected-date-badge")).to_have_text(
            _human_date(picked), timeout=25_000
        )
        first_pill = page.locator("#quick-dates [data-date]").first
        expect(first_pill).to_have_attribute("data-date", picked_iso, timeout=25_000)
        expect(first_pill).to_have_class(re.compile(r"bg-indigo-600"), timeout=25_000)
        expect(first_pill).to_have_attribute("aria-pressed", "true")

        # Selecting a future date via the input keeps the badge and active pill in sync.
        future_iso = "2026-12-11"
        page.locator("#slot-date").evaluate(
            "(el, value) => { el.value = value; el.dispatchEvent(new Event('change', {bubbles: true})); }",
            future_iso,
        )
        expect(page.locator("#selected-date-badge")).to_have_text(
            _human_date(date(2026, 12, 11)), timeout=25_000
        )
        expect(page.locator("#quick-dates [data-date]").first).to_have_attribute(
            "data-date", future_iso, timeout=25_000
        )
        expect(page.locator("#quick-dates [data-date]").first).to_have_class(
            re.compile(r"bg-indigo-600"), timeout=25_000
        )
        if viewport == MOBILE_VIEWPORT:
            _assert_no_horizontal_overflow(page, f"{label} /book date strip")
        _assert_clean(errors, f"{label} /book date badge")
    finally:
        context.close()


@pytest.mark.parametrize(
    ("viewport", "label"),
    [(DESKTOP_VIEWPORT, "desktop"), (MOBILE_VIEWPORT, "mobile")],
)
def test_book_category_lock_and_single_category_cart(
    seeded_venue: dict[str, Any], browser_engine: Browser, viewport: dict[str, int], label: str
) -> None:
    """Locked categories hide other tabs; a switch clears the existing cart."""
    base_url = str(seeded_venue["base_url"])
    venue = seeded_venue["venue"]
    context, page = _new_page(browser_engine, viewport)
    errors = _attach_error_collectors(page)
    dialogs = _record_dialogs(page)
    try:
        # --- ?category= locks the selection and hides other categories ---
        page.goto(
            f"{base_url}/book/{venue['venue_code']}?category=Badminton",
            wait_until="domcontentloaded",
        )
        expect(page.locator("#category-tabs [data-category]")).to_have_count(1)
        expect(
            page.locator("#category-tabs [data-category]").first
        ).to_be_disabled(timeout=25_000)
        expect(page.locator("#category-tabs")).not_to_contain_text("Table Tennis")
        if viewport == MOBILE_VIEWPORT:
            _assert_no_horizontal_overflow(page, f"{label} /book locked category")

        # --- plain URL: switching with a non-empty cart must prompt and clear ---
        page.goto(
            f"{base_url}/book/{venue['venue_code']}", wait_until="domcontentloaded"
        )
        _pick_category(page, "Badminton")
        _pick_tomorrow(page)
        _open_unit_picker(page)
        _check_unit(page, "Court 1")
        _add_button(page, viewport).click()
        expect(page.locator("#cart-badge")).to_contain_text("Cart • 1 • ₹300.00")

        # On mobile #court-add opens the cart drawer over the category tabs;
        # close it before switching categories so the tabs stay clickable.
        if viewport == MOBILE_VIEWPORT:
            close_cart = page.locator('#cart-drawer button[aria-label="Close cart"]')
            if close_cart.is_visible():
                close_cart.click()
            expect(page.locator("#cart-drawer")).to_be_hidden(timeout=25_000)

        dialogs.clear()
        page.locator('#category-tabs [data-category="Table Tennis"]').click()
        assert len(dialogs) == 1, dialogs
        assert dialogs[0] == "Clear your Badminton cart to switch to Table Tennis?"
        expect(page.locator("#cart-badge")).to_be_hidden(timeout=25_000)
        expect(page.locator("#cart-total")).to_have_text("Free", timeout=25_000)
        tab = page.locator('#category-tabs [data-category="Table Tennis"]')
        expect(tab).to_have_class(re.compile(r"bg-emerald-600"), timeout=25_000)

        # The new category's cart stays single-category and priced in rupees.
        _pick_tomorrow(page)
        _open_unit_picker(page)
        expect(page.locator("#court-options")).to_contain_text("Table 1", timeout=25_000)
        expect(page.locator("#court-options")).to_contain_text("₹200.00", timeout=25_000)
        _check_unit(page, "Table 1")
        _add_button(page, viewport).click()
        expect(page.locator("#cart-badge")).to_contain_text("Cart • 1 • ₹200.00")
        expect(page.locator("#cart-items")).to_contain_text("Table 1")
        expect(page.locator("#cart-items")).not_to_contain_text("Court 1")

        if viewport == MOBILE_VIEWPORT:
            _assert_no_horizontal_overflow(page, f"{label} /book after switch")
        _assert_clean(errors, f"{label} /book category lock and switch")
    finally:
        context.close()


@pytest.mark.parametrize(
    ("viewport", "label"),
    [(DESKTOP_VIEWPORT, "desktop"), (MOBILE_VIEWPORT, "mobile")],
)
def test_book_availability_hides_and_restores_archived_unit(
    seeded_venue: dict[str, Any], browser_engine: Browser, viewport: dict[str, int], label: str
) -> None:
    """Archiving hides a unit publicly; reactivating brings it back."""
    base_url = str(seeded_venue["base_url"])
    token = str(seeded_venue["token"])
    venue = seeded_venue["venue"]
    target = seeded_venue["badminton"][0]
    _seed_past_booking(int(venue["id"]), int(target["id"]), int(seeded_venue["user_id"]))

    owner_context, owner_page = _new_page(browser_engine, viewport, token=token)
    owner_errors = _attach_error_collectors(owner_page)
    _record_dialogs(owner_page)
    # Stop the 15s live-sync poll from re-rendering (and collapsing) the
    # category accordion while the test drives archive/reactivate.
    owner_page.add_init_script(
        "(function(){ var real = window.setInterval; window.setInterval = function(fn, ms){"
        " return ms === 15000 ? 0 : real.apply(window, arguments); }; })();"
    )
    customer_context, customer_page = _new_page(browser_engine, viewport)
    customer_errors = _attach_error_collectors(customer_page)
    try:
        owner_page.goto(f"{base_url}/owner", wait_until="domcontentloaded")
        _open_owner_sidebar(owner_page)
        owner_page.locator('[data-tab="venues"]').click()
        owner_page.wait_for_load_state("networkidle")
        expect(owner_page.locator("#venues-list")).to_contain_text(
            venue["name"], timeout=25_000
        )
        card = _reveal_owner_card(owner_page, int(target["id"]))

        customer_page.goto(
            f"{base_url}/book/{venue['venue_code']}?category=Badminton",
            wait_until="domcontentloaded",
        )
        _pick_tomorrow(customer_page)
        _open_unit_picker(customer_page)
        expect(customer_page.locator("#court-options")).to_contain_text("Court 1")
        expect(customer_page.locator("#court-options")).to_contain_text("Court 2")

        card.locator("[data-delete-fac]").click()
        expect(owner_page.get_by_text("Unit archived", exact=False)).to_be_visible(
            timeout=25_000
        )
        owner_page.reload(wait_until="domcontentloaded")
        _open_owner_sidebar(owner_page)
        owner_page.locator('[data-tab="venues"]').click()
        # Let both the init load and the tab-triggered reload finish before
        # opening accordions; otherwise a re-render can collapse them again.
        owner_page.wait_for_load_state("networkidle")
        reactivate = _wait_for_owner_card_button(
            owner_page, int(target["id"]), "button.btn-reactivate-facility"
        )
        customer_page.reload(wait_until="domcontentloaded")
        _pick_tomorrow(customer_page)
        _open_unit_picker(customer_page)
        expect(customer_page.locator("#court-options")).not_to_contain_text("Court 1")
        expect(customer_page.locator("#court-options")).to_contain_text("Court 2")

        reactivate.click()
        expect(owner_page.get_by_text("Unit reactivated.", exact=False)).to_be_visible(
            timeout=25_000
        )
        owner_page.reload(wait_until="domcontentloaded")
        _open_owner_sidebar(owner_page)
        owner_page.locator('[data-tab="venues"]').click()
        # Let both the init load and the tab-triggered reload finish before
        # opening accordions; otherwise a re-render can collapse them again.
        owner_page.wait_for_load_state("networkidle")
        _wait_for_owner_card_button(owner_page, int(target["id"]), "[data-delete-fac]")
        customer_page.reload(wait_until="domcontentloaded")
        _pick_tomorrow(customer_page)
        _open_unit_picker(customer_page)
        expect(customer_page.locator("#court-options")).to_contain_text("Court 1")
        expect(customer_page.locator("#court-options")).to_contain_text("Court 2")

        if viewport == MOBILE_VIEWPORT:
            _assert_no_horizontal_overflow(owner_page, f"{label} /owner hide/show")
            _assert_no_horizontal_overflow(customer_page, f"{label} /book hide/show")
        _assert_clean(owner_errors, f"{label} /owner hide/show")
        _assert_clean(customer_errors, f"{label} /book hide/show")
    finally:
        customer_context.close()
        owner_context.close()


def _book_first_available(
    base_url: str, token: str, facility_id: int, day: date
) -> dict[str, Any]:
    """Reserve the first available slot through the public booking API."""
    slots = _request(
        base_url, "GET", f"/facilities/{facility_id}/slots?slot_date={day.isoformat()}"
    )
    available = [slot for slot in slots if slot.get("status") == "available"]
    assert available, slots
    booking = _request(
        base_url,
        "POST",
        "/bookings",
        token=token,
        payload={"slot_id": available[0]["id"], "payment_method": "PAY_AT_VENUE"},
    )
    return dict(booking)


@pytest.mark.parametrize(
    ("viewport", "label"),
    [(DESKTOP_VIEWPORT, "desktop"), (MOBILE_VIEWPORT, "mobile")],
)
def test_ticket_joinable_vs_private_appointment(
    seeded_venue: dict[str, Any], browser_engine: Browser, viewport: dict[str, int], label: str
) -> None:
    """Joinable passes expose Open Game controls; private passes never do."""
    base_url = str(seeded_venue["base_url"])
    token = str(seeded_venue["token"])
    venue = seeded_venue["venue"]
    booker_token, _ = _register(base_url, "user")
    joiner_token, joiner_phone = _register(base_url, "user")
    private_token, _ = _register(base_url, "user")
    tomorrow = _ist_today() + timedelta(days=1)

    _request(
        base_url,
        "PATCH",
        f"/venues/{venue['id']}/facilities/{seeded_venue['table_tennis'][0]['id']}",
        token=token,
        payload={"allow_player_joins": False},
    )
    sports_booking = _book_first_available(
        base_url, booker_token, int(seeded_venue["badminton"][0]["id"]), tomorrow
    )
    private_booking = _book_first_available(
        base_url, private_token, int(seeded_venue["table_tennis"][0]["id"]), tomorrow
    )
    _request(
        base_url,
        "POST",
        f"/bookings/{sports_booking['id']}/open-game",
        token=booker_token,
        payload={"is_open_game": True, "players_needed": 2, "skill_level": "Intermediate"},
    )

    joiner_context, joiner_page = _new_page(
        browser_engine,
        viewport,
        token=joiner_token,
        role="user",
        full_name="E2E Joiner",
    )
    joiner_errors = _attach_error_collectors(joiner_page)
    private_context, private_page = _new_page(
        browser_engine,
        viewport,
        token=private_token,
        role="user",
        full_name="E2E Private Booker",
    )
    private_errors = _attach_error_collectors(private_page)
    try:
        joiner_page.goto(
            f"{base_url}/ticket/{sports_booking['booking_code']}",
            wait_until="domcontentloaded",
        )
        expect(joiner_page.locator("#ticket-pass-title")).to_have_text(
            "Booking Confirmation", timeout=25_000
        )
        expect(joiner_page.locator("#ticket-share")).to_have_text(
            "Share on WhatsApp", timeout=25_000
        )
        invite = joiner_page.locator("#og-invite")
        expect(invite).to_be_visible(timeout=25_000)
        expect(invite.locator("#og-invite-join")).to_have_text("Join Game")
        invite.locator("#og-invite-join").click()
        expect(joiner_page.locator("#ticket-roster")).to_be_visible(timeout=25_000)
        expect(joiner_page.locator("#ticket-player-count")).to_have_text(
            "1 joined", timeout=25_000
        )
        expect(joiner_page.locator("#ticket-roster-list")).to_contain_text(joiner_phone)
        expect(joiner_page.locator("#og-leave")).to_be_visible(timeout=25_000)

        private_page.goto(
            f"{base_url}/ticket/{private_booking['booking_code']}?join=1",
            wait_until="domcontentloaded",
        )
        expect(private_page.locator("#ticket-pass-title")).to_have_text(
            "Booking Confirmation", timeout=25_000
        )
        expect(private_page.locator("#ticket-pass-kind")).to_have_text(
            "Booking Confirmation", timeout=25_000
        )
        expect(private_page.locator("#ticket-share")).to_have_text(
            "Share on WhatsApp", timeout=25_000
        )
        expect(private_page.locator("#ticket-open-game")).to_be_hidden()
        expect(private_page.locator("#og-invite")).to_be_hidden()
        expect(private_page.locator("#ticket-roster")).to_be_hidden()
        expect(private_page.locator("#og-join")).to_be_hidden()

        ticket = _request(
            base_url,
            "GET",
            f"/bookings/{private_booking['booking_code']}/ticket",
            token=private_token,
        )
        assert ticket["allow_player_joins"] is False
        assert ticket["participants"] == []

        if viewport == MOBILE_VIEWPORT:
            _assert_no_horizontal_overflow(joiner_page, f"{label} /ticket open game")
            _assert_no_horizontal_overflow(private_page, f"{label} /ticket appointment")
        _assert_clean(joiner_errors, f"{label} /ticket open game")
        _assert_clean(private_errors, f"{label} /ticket appointment")
    finally:
        private_context.close()
        joiner_context.close()


def _configure_direct_upi(base_url: str, owner_token: str, venue_id: int) -> None:
    """Enable the venue's direct-UPI checkout for the payment DOM flows."""
    _request(
        base_url,
        "PATCH",
        "/api/v1/venues/payment-settings",
        token=owner_token,
        payload={
            "venue_id": venue_id,
            "payment_mode": "BOTH",
            "upi_id": "e2eowner@upi",
            "upi_payee_name": "E2E UPI Venue",
        },
    )


@pytest.mark.parametrize(
    ("viewport", "label"),
    [(DESKTOP_VIEWPORT, "desktop"), (MOBILE_VIEWPORT, "mobile")],
)
def test_book_checkout_claim_and_owner_approval_dom(
    seeded_venue: dict[str, Any],
    browser_engine: Browser,
    viewport: dict[str, int],
    label: str,
) -> None:
    """Drive UPI claim -> owner approval through the real DOM at both viewports."""
    base_url = str(seeded_venue["base_url"])
    owner_token = str(seeded_venue["token"])
    venue = seeded_venue["venue"]
    _configure_direct_upi(base_url, owner_token, int(venue["id"]))
    customer_token, _ = _register(base_url, "user")

    customer_context, customer_page = _new_page(
        browser_engine, viewport, token=customer_token, role="user"
    )
    customer_errors = _attach_error_collectors(customer_page)
    try:
        customer_page.goto(
            f"{base_url}/book/{venue['venue_code']}", wait_until="domcontentloaded"
        )
        expect(customer_page.locator("#category-tabs")).to_contain_text(
            "Badminton", timeout=25_000
        )
        _pick_category(customer_page, "Badminton")
        _pick_tomorrow(customer_page)
        _open_unit_picker(customer_page)
        _check_unit(customer_page, "Court 1")
        _add_button(customer_page, viewport).click()
        # On desktop the inline picker only shows the toast; open the drawer via
        # the floating cart badge. On mobile #court-add already opens the drawer.
        if viewport == DESKTOP_VIEWPORT:
            customer_page.locator("#cart-badge").click()
        expect(customer_page.locator("#cart-drawer")).to_be_visible(timeout=25_000)
        customer_page.locator("#cart-customer-name").fill("E2E Checkout Customer")
        customer_page.locator("#cart-customer-phone").fill("9999999999")
        customer_page.locator('input[name="cart-payment-method"][value="ONLINE"]').check()
        customer_page.locator("#cart-checkout").click()

        checkout = customer_page.locator("#payment-checkout")
        expect(checkout).to_be_visible(timeout=25_000)
        expect(checkout).to_contain_text("Ref: EZB-BK", timeout=25_000)
        expect(customer_page.locator("#payment-qr img")).to_be_visible(timeout=25_000)
        expect(customer_page.locator("#copy-upi-btn")).to_be_visible()
        expect(customer_page.locator("#save-qr-btn")).to_be_visible()
        expect(customer_page.locator("#claim-upi-btn")).to_contain_text("I Have Paid ₹300.00")
        assert customer_page.locator('a[href^="upi://"]').count() == 0
        if viewport == MOBILE_VIEWPORT:
            _assert_no_horizontal_overflow(customer_page, f"{label} /book checkout")

        customer_page.locator("#upi-utr").fill("E2E123456789")
        customer_page.locator("#claim-upi-btn").click()
        expect(checkout).to_contain_text("Payment claim submitted", timeout=25_000)
        expect(checkout).to_contain_text("UTR: E2E123456789", timeout=25_000)
        if viewport == MOBILE_VIEWPORT:
            _assert_no_horizontal_overflow(customer_page, f"{label} /book claimed")

        _assert_clean(customer_errors, f"{label} /book checkout")
    finally:
        customer_context.close()

    mine = _request(base_url, "GET", "/bookings/me", token=customer_token)
    claimed_rows = [
        item for item in mine if str(item.get("status", "")).upper() == "PAYMENT_CLAIMED"
    ]
    assert claimed_rows, mine
    group_code = str(claimed_rows[0].get("cart_group_code") or claimed_rows[0]["booking_code"])

    owner_context, owner_page = _new_page(
        browser_engine, viewport, token=owner_token, role="owner"
    )
    owner_errors = _attach_error_collectors(owner_page)
    try:
        owner_page.goto(f"{base_url}/owner", wait_until="domcontentloaded")
        expect(owner_page.locator("#owner-bookings")).to_be_visible(timeout=25_000)
        owner_page.locator('[data-filter="upcoming"]').click()
        owner_page.locator("#more-filters-btn").click()
        owner_page.locator('[data-status-filter="payment_claimed"]').click()
        approve = owner_page.locator(
            f'[data-action="approve-payment"][data-code="{group_code}"]'
        ).first
        expect(approve).to_be_visible(timeout=25_000)
        row = approve.locator("xpath=../..")
        expect(row).to_contain_text("Ref: EZB-" + group_code)
        expect(row).to_contain_text("UTR: E2E123456789")
        approve.click()
        expect(
            owner_page.locator(f'[data-action="approve-payment"][data-code="{group_code}"]')
        ).to_have_count(0, timeout=25_000)
        if viewport == MOBILE_VIEWPORT:
            _assert_no_horizontal_overflow(owner_page, f"{label} /owner claim approval")
        _assert_clean(owner_errors, f"{label} /owner claim approval")
    finally:
        owner_context.close()

    approved = _request(base_url, "GET", "/bookings/me", token=customer_token)
    matching = [
        item
        for item in approved
        if str(item.get("cart_group_code") or item.get("booking_code")) == group_code
    ]
    assert matching and all(item["status"] == "confirmed" for item in matching)


@pytest.fixture()
def admin_token(live_server: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """Register a phone that OTP verify upgrades to the Super Admin role."""
    phone = _phone()
    monkeypatch.setattr(settings, "ADMIN_PHONE", phone)
    token, _ = _register(live_server, "owner", phone=phone)
    return token


def _open_admin_section(page: Page, section_id: str) -> None:
    """Activate the sidebar tab hosting an admin section, expanding it if collapsible."""
    tab = page.locator(f"[data-admin-section~='{section_id}']")
    if tab.count():
        tab.first.click()
    section = page.locator(f"#{section_id}")
    expect(section).to_be_visible()
    summary = section.locator("summary")
    if summary.count():
        if section.get_attribute("open") is None:
            summary.click()
        assert section.evaluate("(element) => element.open") is True


def _configure_gst_in_admin_ui(page: Page) -> None:
    """Drive the real GST configuration form (never API seeding)."""
    _open_admin_section(page, "pricing-section")
    form = page.locator("#pricing-form")
    form.locator("[name='gst_enabled']").check()
    form.locator("[name='supplier_legal_name']").fill("EzziBook QA Supplier LLP")
    form.locator("[name='supplier_trade_name']").fill("EzziBook QA Trade")
    form.locator("[name='supplier_gstin']").fill("29ABCDE1234F1Z5")
    form.locator("[name='supplier_state_code']").select_option("29")
    form.locator("[name='supplier_address']").fill("1 QA Street, Bengaluru")
    form.locator("[name='sac_code']").fill("998315")
    form.locator("[name='gst_rate_percent']").fill("18")
    form.locator("[name='invoice_prefix']").fill("EZB")
    form.locator("[name='assisted_setup_fee_rupees']").fill("750.50")
    form.locator("[name='gst_inclusive']").uncheck()
    form.locator("button[type='submit']").click()
    expect(form.locator("[name='supplier_legal_name']")).to_have_value(
        "EzziBook QA Supplier LLP", timeout=25_000
    )
    expect(form.locator("[name='assisted_setup_fee_rupees']")).to_have_value(
        re.compile(r"^750\.5"), timeout=25_000
    )


def _record_invoice_in_admin_ui(page: Page) -> None:
    _open_admin_section(page, "invoices-section")
    manual = page.locator("#manual-invoice-form")
    manual.locator("[name='recipient_legal_name']").fill("QA Buyer")
    manual.locator("[name='recipient_state_code']").select_option("29")
    manual.locator("[name='amount_rupees']").fill("300")
    manual.locator("[name='description']").fill("QA assisted setup")
    manual.locator("button[type='submit']").click()
    expect(page.locator("#invoice-rows")).to_contain_text("EZB/", timeout=25_000)
    expect(page.locator("#invoice-summary")).to_contain_text(
        re.compile(r"\d+ invoices"), timeout=25_000
    )


def test_desktop_admin_gst_and_invoice_lifecycle(
    live_server: str, browser_engine: Browser, admin_token: str
) -> None:
    """Desktop 1280x800: configure GST, issue, print and export via the DOM."""
    context, page = _new_page(
        browser_engine,
        DESKTOP_VIEWPORT,
        token=admin_token,
        full_name="E2E Admin",
        role="admin",
    )
    errors = _attach_error_collectors(page)
    try:
        page.goto(f"{live_server}/admin", wait_until="domcontentloaded")
        expect(page.locator("#admin-app")).to_be_visible(timeout=25_000)
        expect(page.locator("#login-guard")).to_be_hidden()
        _open_admin_section(page, "pricing-section")
        _open_admin_section(page, "invoices-section")
        expect(page.locator("#pricing-form")).to_be_visible()
        expect(page.locator("#invoices-panel")).to_be_visible()
        expect(page.locator("#invoice-summary")).to_contain_text(
            re.compile(r"\d+ invoices"), timeout=25_000
        )

        _configure_gst_in_admin_ui(page)
        _record_invoice_in_admin_ui(page)
        expect(page.locator("#invoice-rows")).to_contain_text("₹354.00", timeout=25_000)

        with page.expect_download(timeout=25_000) as download_info:
            page.locator("#invoice-export").click()
        assert download_info.value.suggested_filename.startswith("gstr1_")

        with page.expect_popup(timeout=25_000) as popup_info:
            page.locator("#invoice-rows [data-print-invoice]").first.click()
        popup = popup_info.value
        expect(popup.locator("body")).to_contain_text("TAX INVOICE", timeout=25_000)
        expect(popup.locator("body")).to_contain_text("EzziBook QA Supplier LLP")
        popup.close()

        _assert_no_horizontal_overflow(page, "desktop /admin")
        _assert_clean(errors, "desktop /admin")
    finally:
        context.close()


@pytest.mark.parametrize(
    ("viewport", "label"),
    [(DESKTOP_VIEWPORT, "desktop"), (MOBILE_VIEWPORT, "mobile")],
)
def test_logout_back_button_never_exposes_owner_dashboard(
    live_server: str, browser_engine: Browser, viewport: dict[str, int], label: str
) -> None:
    """Logout replaces /owner in history; pageshow blocks any bfcache restore."""
    with httpx.Client(base_url=live_server, timeout=10.0) as client:
        for path in ("/owner", "/admin", "/login", "/ticket/EBTEST"):
            response = client.get(path)
            assert response.status_code == 200
            assert response.headers["cache-control"] == (
                "no-store, no-cache, must-revalidate, max-age=0"
            )
            assert response.headers["pragma"] == "no-cache"

    token, _ = _register(live_server, "owner")
    venue = _create_paid_venue(live_server, token, f"E2E Logout {uuid4().hex[:6]}")
    context, page = _new_page(browser_engine, viewport)
    errors = _attach_error_collectors(page)
    auth_keys = [
        "ezzibook_token",
        "ezzibook_role",
        "ezzibook_phone",
        "ezzibook_full_name",
    ]

    def set_owner_session() -> None:
        page.evaluate(
            """([token, keys]) => {
              localStorage.setItem(keys[0], token);
              localStorage.setItem(keys[1], 'owner');
              localStorage.setItem(keys[2], '9999999999');
              localStorage.setItem(keys[3], 'E2E Owner');
            }""",
            [token, auth_keys],
        )

    def clear_owner_session() -> None:
        page.evaluate(
            """(keys) => keys.forEach((key) => localStorage.removeItem(key))""",
            auth_keys,
        )

    try:
        page.goto(live_server, wait_until="domcontentloaded")
        set_owner_session()
        page.goto(f"{live_server}/owner", wait_until="domcontentloaded")
        expect(page.locator("#venues-list")).to_contain_text(
            venue["name"], timeout=25_000
        )

        # Logout lives in the compact ••• menu; it must replace /owner in history.
        page.locator("#owner-menu-btn").click()
        page.locator("#logout-btn").click()
        expect(page).to_have_url(re.compile(r"/login$"), timeout=25_000)
        stored = page.evaluate(
            """(keys) => keys.map((key) => localStorage.getItem(key))""", auth_keys
        )
        assert all(value is None for value in stored), stored

        page.go_back(wait_until="domcontentloaded")
        assert not page.url.endswith("/owner"), page.url
        expect(page.locator("#venues-list")).to_have_count(0)
        expect(page.locator("#logout-btn")).to_be_hidden()
        expect(page.locator('[data-tab="venues"]')).to_have_count(0)

        # Back/Forward restore of /owner after the auth keys were removed: the
        # pageshow guard hides the DOM and replaces to /login with next=/owner.
        set_owner_session()
        page.goto(f"{live_server}/owner", wait_until="domcontentloaded")
        expect(page.locator("#venues-list")).to_contain_text(
            venue["name"], timeout=25_000
        )
        page.goto(f"{live_server}/terms", wait_until="domcontentloaded")
        clear_owner_session()
        page.go_back(wait_until="domcontentloaded")
        expect(page).to_have_url(re.compile(r"/login\?next=%2Fowner$"), timeout=25_000)
        expect(page.locator("#venues-list")).to_have_count(0)
        expect(page.locator("#logout-btn")).to_be_hidden()
        expect(page.locator('[data-tab="venues"]')).to_have_count(0)

        if viewport == MOBILE_VIEWPORT:
            _assert_no_horizontal_overflow(page, f"{label} logout back")
        _assert_clean(errors, f"{label} logout back")
    finally:
        context.close()


def test_mobile_admin_gst_invoice_no_errors_or_overflow(
    live_server: str, browser_engine: Browser, admin_token: str
) -> None:
    """Mobile 375x812: admin GST form and invoice row work without overflow."""
    context, page = _new_page(
        browser_engine,
        MOBILE_VIEWPORT,
        token=admin_token,
        full_name="E2E Admin",
        role="admin",
    )
    errors = _attach_error_collectors(page)
    try:
        page.goto(f"{live_server}/admin", wait_until="domcontentloaded")
        expect(page.locator("#admin-app")).to_be_visible(timeout=25_000)
        expect(page.locator("#invoice-summary")).to_contain_text(
            re.compile(r"\d+ invoices"), timeout=25_000
        )
        _assert_no_horizontal_overflow(page, "mobile /admin (initial)")

        _configure_gst_in_admin_ui(page)
        _record_invoice_in_admin_ui(page)
        _assert_no_horizontal_overflow(page, "mobile /admin (invoice issued)")
        _assert_clean(errors, "mobile /admin")
    finally:
        context.close()


@pytest.mark.parametrize(
    ("viewport", "label"),
    [(DESKTOP_VIEWPORT, "desktop"), (MOBILE_VIEWPORT, "mobile")],
)
def test_landing_live_discovery_and_industry_switcher(
    seeded_venue: dict[str, Any], browser_engine: Browser, viewport: dict[str, int], label: str
) -> None:
    """Real-browser front page: live cards, pricing and all four industries."""
    base_url = str(seeded_venue["base_url"])
    venue = seeded_venue["venue"]
    # Public discovery is verified-only: self-verify the venue with a Udyam
    # registration and a live gateway key so it appears under GET /venues.
    _request(
        base_url,
        "PATCH",
        "/api/v1/venues/payment-settings",
        token=str(seeded_venue["token"]),
        payload={
            "venue_id": venue["id"],
            "payment_mode": "BOTH",
            "business_reg_no": f"UDYAM-MH-26-{uuid4().int % 9000000 + 1000000}",
            "payment_gateway": "razorpay",
            "razorpay_key_id": "rzp_live_e2etest1234567",
            "razorpay_key_secret": "e2e-secret",
        },
    )
    context, page = _new_page(browser_engine, viewport)
    errors = _attach_error_collectors(page)
    try:
        page.goto(
            f"{base_url}/?q={quote(str(venue['name']))}", wait_until="domcontentloaded"
        )
        expect(page).to_have_title(
            "EzziBook — Book venues, courts & appointments in seconds",
            timeout=25_000,
        )
        expect(page.locator("h1")).to_contain_text(
            "Book venues, courts & appointments in seconds", timeout=25_000
        )

        card = page.locator(f'[data-venue-card="{venue["venue_code"]}"]')
        expect(card).to_be_visible(timeout=25_000)
        expect(card).to_contain_text(str(venue["name"]))
        expect(card).to_contain_text("Pune")
        expect(card).to_contain_text("Badminton")
        expect(card).to_contain_text("Table Tennis")
        book_link = card.locator("[data-book-venue]")
        expect(book_link).to_contain_text("Book Now")
        expect(book_link).to_have_attribute("href", f"/book/{venue['venue_code']}")
        page.locator("#venue-search").fill(str(venue["name"]))
        page.locator('#discovery-form button[type="submit"]').click()
        expect(card).to_be_visible(timeout=25_000)

        if viewport == MOBILE_VIEWPORT:
            _assert_no_horizontal_overflow(page, f"{label} / landing")
        _assert_clean(errors, f"{label} / landing")
    finally:
        context.close()


@pytest.mark.parametrize(
    ("viewport", "label"),
    [(DESKTOP_VIEWPORT, "desktop"), (MOBILE_VIEWPORT, "mobile")],
)
def test_owner_active_toggle_archives_and_reactivates_unit(
    seeded_venue: dict[str, Any], browser_engine: Browser, viewport: dict[str, int], label: str
) -> None:
    """The inline Active toggle archives a unit and Reactivate restores it."""
    base_url = str(seeded_venue["base_url"])
    token = str(seeded_venue["token"])
    venue = seeded_venue["venue"]
    target = seeded_venue["badminton"][0]
    context, page = _new_page(browser_engine, viewport, token=token)
    errors = _attach_error_collectors(page)
    page.add_init_script(
        "(function(){ var real = window.setInterval; window.setInterval = function(fn, ms){"
        " return ms === 15000 ? 0 : real.apply(window, arguments); }; })();"
    )
    try:
        page.goto(f"{base_url}/owner", wait_until="domcontentloaded")
        _open_owner_sidebar(page)
        page.locator('[data-tab="venues"]').click()
        page.wait_for_load_state("networkidle")
        expect(page.locator("#venues-list")).to_contain_text(
            str(venue["name"]), timeout=25_000
        )

        card = _reveal_owner_card(page, int(target["id"]))
        card.locator("[data-toggle-facility-edit]").click()
        inline = card.locator("[data-facility-edit-form]")
        expect(inline).to_be_visible(timeout=25_000)
        active_label = inline.locator('label:has(input[name="is_active"])')
        expect(active_label).to_contain_text("Active (accepting bookings)")

        inline.locator('input[name="is_active"]').uncheck()
        inline.locator('button[type="submit"]').click()
        expect(page.get_by_text("Unit updated.", exact=False)).to_be_visible(
            timeout=25_000
        )
        archived = next(
            unit
            for unit in _owner_facilities(base_url, token, int(venue["id"]))
            if int(unit["id"]) == int(target["id"])
        )
        assert archived["is_active"] is False

        reactivate = _wait_for_owner_card_button(
            page, int(target["id"]), "button.btn-reactivate-facility"
        )
        expect(reactivate).to_have_text("Reactivate")
        reactivate.click()
        expect(page.get_by_text("Unit reactivated.", exact=False)).to_be_visible(
            timeout=25_000
        )
        _wait_for_owner_card_button(page, int(target["id"]), "[data-delete-fac]")
        revived = next(
            unit
            for unit in _owner_facilities(base_url, token, int(venue["id"]))
            if int(unit["id"]) == int(target["id"])
        )
        assert revived["is_active"] is True

        if viewport == MOBILE_VIEWPORT:
            _assert_no_horizontal_overflow(page, f"{label} /owner active toggle")
        _assert_clean(errors, f"{label} /owner active toggle")
    finally:
        context.close()

@pytest.mark.parametrize(
    ("viewport", "label"),
    [(DESKTOP_VIEWPORT, "desktop"), (MOBILE_VIEWPORT, "mobile")],
)
def test_whatsapp_pass_token_zero_login_pages(
    seeded_venue: dict[str, Any],
    browser_engine: Browser,
    viewport: dict[str, int],
    label: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Signed pass links open the ENTRY PASS and /my-bookings with zero OTP."""
    base_url = str(seeded_venue["base_url"])
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", base_url)
    customer_token, customer_phone = _register(base_url, "user")
    tomorrow = _ist_today() + timedelta(days=1)
    booking = _book_first_available(
        base_url,
        customer_token,
        int(seeded_venue["badminton"][0]["id"]),
        tomorrow,
    )
    code = str(booking["booking_code"])
    pass_url = whatsapp_service.build_whatsapp_pass_url(code, customer_phone)
    bookings_url = whatsapp_service.build_whatsapp_bookings_url(customer_phone)

    context, page = _new_page(browser_engine, viewport)
    errors = _attach_error_collectors(page)
    try:
        # Token-only ticket view: no "Login to View Pass" fallback anywhere.
        page.goto(pass_url, wait_until="domcontentloaded")
        expect(page.locator("#ticket-pass")).to_be_visible(timeout=25_000)
        expect(page.locator("#ticket-code")).to_have_text(code)
        expect(page.locator("#ticket-login-prompt")).to_be_hidden()
        expect(page.get_by_text("Login to View Pass")).to_be_hidden()

        # Same reusable token lists every pass on /my-bookings.
        page.goto(bookings_url, wait_until="domcontentloaded")
        expect(page.locator("#mb-list")).to_contain_text(code, timeout=25_000)
        expect(page.locator("#mb-source")).to_be_visible()
        expect(page.locator("#mb-signin")).to_be_hidden()
        page.locator(f'a[href*="{code}"]').first.click()
        expect(page.locator("#ticket-pass")).to_be_visible(timeout=25_000)
        expect(page.locator("#ticket-code")).to_have_text(code)

        if viewport == MOBILE_VIEWPORT:
            _assert_no_horizontal_overflow(page, f"{label} /ticket wa_token")
            page.goto(bookings_url, wait_until="domcontentloaded")
            expect(page.locator("#mb-list")).to_contain_text(code, timeout=25_000)
            _assert_no_horizontal_overflow(page, f"{label} /my-bookings wa_token")
        _assert_clean(errors, f"{label} pass token pages")
    finally:
        context.close()
