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


@pytest.fixture(scope="module")
def live_server() -> Generator[str, None, None]:
    """Run the app with lifespan on an ephemeral port against the test DB."""
    Base.metadata.drop_all(bind=test_engine)
    Base.metadata.create_all(bind=test_engine)
    fastapi_app.dependency_overrides.clear()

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
        bulk_form = page.locator('[data-category-bulk][data-category="Badminton"]')
        expect(bulk_form).to_be_visible(timeout=25_000)
        bulk_form.locator('[name="price"]').fill("300")
        # The UI auto-checks "Paid" on the price change event; set it
        # deterministically in case that listener has not fired yet.
        bulk_form.locator('[name="is_paid_booking"]').evaluate(
            "(el) => { el.checked = true; el.dispatchEvent(new Event('change', {bubbles: true})); }"
        )
        bulk_form.locator('button[type="submit"]').click()
        expect(page.get_by_text("Updated 2 units", exact=False)).to_be_visible(
            timeout=25_000
        )
        units = _owner_facilities(live_server, token, venue["id"])
        assert all(unit["price_per_slot_paise"] == 30_000 for unit in units)
        expect(page.locator("#venues-list")).to_contain_text("₹300", timeout=25_000)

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


def test_desktop_customer_lifecycle(
    seeded_venue: dict[str, Any], browser_engine: Browser
) -> None:
    """Desktop 1280x800: category -> date -> slot -> cart with zero errors."""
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

        category_tab = page.locator('#category-tabs [data-category="Badminton"]')
        category_tab.click()
        expect(category_tab).to_have_class(
            re.compile(r"bg-indigo-600"), timeout=25_000
        )
        # Tomorrow avoids slots already passed in Asia/Kolkata.
        page.locator("#quick-dates button[data-date]").nth(1).click()
        page.locator("#slot-grid button[data-slot]:not([disabled])").first.wait_for(
            state="visible", timeout=25_000
        )
        page.locator("#slot-grid button[data-slot]:not([disabled])").first.click()
        expect(page.locator("#book-btn")).to_be_enabled(timeout=25_000)

        page.locator("#book-btn").click()
        expect(page.locator("#cart-total")).to_have_text("₹300.00", timeout=25_000)
        expect(page.locator("#cart-items")).to_contain_text("Court 1", timeout=25_000)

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

        page.locator('[data-tab="venues"]').click()
        expect(page.locator("#venues-list")).to_contain_text(
            "Court 1", timeout=25_000
        )
        _assert_no_horizontal_overflow(page, "mobile /owner (venues tab)")

        page.locator('[data-tab="slots"]').click()
        expect(page.locator("#slot-facility")).to_be_visible(timeout=25_000)
        _assert_no_horizontal_overflow(page, "mobile /owner (slots tab)")

        _assert_clean(errors, "mobile /owner")
    finally:
        context.close()


def test_mobile_customer_lifecycle_no_overflow(
    seeded_venue: dict[str, Any], browser_engine: Browser
) -> None:
    """Mobile 375x812: full sticky-cart flow with no JS errors or overflow."""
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

        page.locator('#category-tabs [data-category="Badminton"]').click()
        # Tomorrow avoids slots already passed in Asia/Kolkata.
        page.locator("#quick-dates button[data-date]").nth(1).click()
        slot = page.locator("#slot-grid button[data-slot]:not([disabled])").first
        slot.wait_for(state="visible", timeout=25_000)
        slot.click()
        expect(page.locator("#book-btn-mobile")).to_be_enabled(timeout=25_000)
        expect(page.locator("#mobile-selection-bar")).to_be_visible(timeout=25_000)

        page.locator("#book-btn-mobile").click()
        expect(page.locator("#cart-total")).to_have_text("₹300.00", timeout=25_000)

        page.locator("#cart-toggle").click()
        expect(page.locator("#cart-drawer")).to_be_visible(timeout=25_000)
        expect(page.locator("#cart-items")).to_contain_text("Court 1", timeout=25_000)
        expect(page.locator("#cart-total")).to_have_text("₹300.00", timeout=25_000)
        _assert_no_horizontal_overflow(page, "mobile /book/{slug} (cart open)")

        _assert_clean(errors, "mobile /book/{slug}")
    finally:
        context.close()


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
def test_checkout_claim_and_owner_approval_dom(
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
        customer_page.locator('#category-tabs [data-category="Badminton"]').click()
        customer_page.locator("#quick-dates button[data-date]").nth(1).click()
        slot = customer_page.locator("#slot-grid button[data-slot]:not([disabled])").first
        slot.wait_for(state="visible", timeout=25_000)
        slot.click()
        customer_page.locator("#book-btn").click()
        cart_button = "#cart-open" if viewport == DESKTOP_VIEWPORT else "#cart-toggle"
        customer_page.locator(cart_button).click()
        expect(customer_page.locator("#cart-drawer")).to_be_visible(timeout=25_000)
        customer_page.locator("#cart-customer-name").fill("E2E Checkout Customer")
        customer_page.locator("#cart-customer-phone").fill("9999999999")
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


def _configure_gst_in_admin_ui(page: Page) -> None:
    """Drive the real GST configuration form (never API seeding)."""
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
