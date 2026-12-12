from tests.test_golden_path import _register, _create_venue, _add_facility, _generate_tomorrow_slots, _auth

def test_multi_court_cart_hold_release_restore_and_checkout(client):
    owner_token = _register(client, "+919900001111", "owner")
    venue = _create_venue(client, owner_token)
    venue_id = venue["id"]
    venue_code = venue["venue_code"]

    cart_items = []
    for name in ["Court 1", "Court 2", "Court 3"]:
        fac = _add_facility(
            client,
            owner_token,
            venue_id,
            name=name,
            category="Badminton",
            is_paid=True,
            price_paise=30000,
        )
        tomorrow, slots = _generate_tomorrow_slots(client, owner_token, fac["id"])
        target = next(s for s in slots if s["start_time"].startswith("06:00"))
        cart_items.append({
            "facility_id": fac["id"],
            "slot_id": target["id"],
            "booking_date": tomorrow,
            "start_time": target["start_time"],
        })

    cust_phone = "+918087616404"
    cust_token = _register(client, cust_phone, "user")
    cust_hdr = _auth(cust_token)

    # 1. Hold all 3 courts in cart
    h = client.post(
        "/api/v1/public/bookings/hold",
        json={"venue_slug": venue_code, "customer_phone": cust_phone, "items": cart_items},
        headers=cust_hdr,
    )
    assert h.status_code in (200, 201), f"Hold failed: {h.status_code} {h.text}"

    # 2. Restore active holds (simulates opening from WhatsApp / new tab within 5 mins)
    active = client.get(f"/api/v1/public/bookings/active-holds?venue_slug={venue_code}", headers=cust_hdr)
    assert active.status_code == 200, active.text
    assert len(active.json()["holds"]) == 3

    # 3. Release Court 1 & re-add it immediately
    rel = client.post(
        "/api/v1/public/bookings/hold/release",
        json={"venue_slug": venue_code, "slot_ids": [cart_items[0]["slot_id"]]},
        headers=cust_hdr,
    )
    assert rel.status_code == 200, rel.text

    h_readd = client.post(
        "/api/v1/public/bookings/hold",
        json={"venue_slug": venue_code, "customer_phone": cust_phone, "items": [cart_items[0]]},
        headers=cust_hdr,
    )
    assert h_readd.status_code in (200, 201), f"Re-hold after release failed: {h_readd.status_code} {h_readd.text}"

    # 4. Checkout all 3 held courts together
    book_res = client.post(
        "/api/v1/public/bookings/cart",
        json={
            "venue_slug": venue_code,
            "customer_name": "Neo",
            "customer_phone": cust_phone,
            "payment_mode": "ONLINE",
            "items": cart_items,
        },
        headers=cust_hdr,
    )
    assert book_res.status_code in (200, 201), f"Checkout failed: {book_res.status_code} {book_res.text}"

    # 5. Cancel & release, then re-hold and re-checkout all 3 courts
    for b in book_res.json().get("bookings", []):
        c = client.post(
            f"/bookings/{b['booking_code']}/cancel",
            json={"customer_phone": cust_phone, "reason": "Edit selection"},
            headers=cust_hdr,
        )
        assert c.status_code in (200, 201), f"Cancel failed: {c.status_code} {c.text}"

    h2 = client.post(
        "/api/v1/public/bookings/hold",
        json={"venue_slug": venue_code, "customer_phone": cust_phone, "items": cart_items},
        headers=cust_hdr,
    )
    assert h2.status_code in (200, 201), f"Re-hold after cancel failed: {h2.status_code} {h2.text}"

    book_res2 = client.post(
        "/api/v1/public/bookings/cart",
        json={
            "venue_slug": venue_code,
            "customer_name": "Neo",
            "customer_phone": cust_phone,
            "payment_mode": "ONLINE",
            "items": cart_items,
        },
        headers=cust_hdr,
    )
    assert book_res2.status_code in (200, 201), f"Re-checkout failed: {book_res2.status_code} {book_res2.text}"


def test_stale_full_unique_slot_index_is_repaired(client):
    """A legacy full-unique uq_bookings_active_slot must never cause a 500.

    Live PostgreSQL installs upgraded from the old schema kept a unique index on
    bookings.slot_id *without* the active-row predicate, so re-holding any slot
    that already had a cancelled row raised UniqueViolation (HTTP 500). This
    recreates that index, asserts the API answers 409 instead, then repairs it
    through ``ensure_schema``'s index check and asserts the flow works again.
    """
    from sqlalchemy import text

    from app.core.database import _ensure_active_booking_slot_index
    from tests.conftest import test_engine

    owner_token = _register(client, "+919900002222", "owner")
    venue = _create_venue(client, owner_token)
    venue_id = venue["id"]
    venue_code = venue["venue_code"]
    facility = _add_facility(
        client,
        owner_token,
        venue_id,
        name="Table 1",
        category="Table Tennis",
        is_paid=True,
        price_paise=25000,
    )
    tomorrow, slots = _generate_tomorrow_slots(client, owner_token, facility["id"])
    target = next(s for s in slots if s["start_time"].startswith("06:00"))
    item = {
        "facility_id": facility["id"],
        "slot_id": target["id"],
        "booking_date": tomorrow,
        "start_time": target["start_time"],
    }
    cust_phone = "+918087616999"
    cust_token = _register(client, cust_phone, "user")
    cust_hdr = _auth(cust_token)
    payload = {"venue_slug": venue_code, "customer_phone": cust_phone, "items": [item]}

    first = client.post("/api/v1/public/bookings/hold", json=payload, headers=cust_hdr)
    assert first.status_code == 200, first.text
    released = client.post(
        "/api/v1/public/bookings/hold/release",
        json={"venue_slug": venue_code, "slot_ids": [item["slot_id"]]},
        headers=cust_hdr,
    )
    assert released.status_code == 200, released.text

    # Simulate the stale schema: unique on slot_id with no partial predicate.
    with test_engine.begin() as connection:
        connection.execute(text("DROP INDEX IF EXISTS uq_bookings_active_slot"))
        connection.execute(
            text("CREATE UNIQUE INDEX uq_bookings_active_slot ON bookings (slot_id)")
        )

    blocked = client.post("/api/v1/public/bookings/hold", json=payload, headers=cust_hdr)
    assert blocked.status_code == 409, blocked.text

    _ensure_active_booking_slot_index(test_engine)
    if test_engine.dialect.name == "postgresql":
        with test_engine.connect() as connection:
            predicate = connection.execute(
                text(
                    "SELECT pg_get_expr(i.indpred, i.indrelid) FROM pg_index AS i "
                    "WHERE i.indexrelid = to_regclass('uq_bookings_active_slot')"
                )
            ).scalar()
        assert predicate is not None, "uq_bookings_active_slot must stay partial"

    repaired = client.post("/api/v1/public/bookings/hold", json=payload, headers=cust_hdr)
    assert repaired.status_code == 200, repaired.text

    checkout = client.post(
        "/api/v1/public/bookings/cart",
        json={
            "venue_slug": venue_code,
            "customer_name": "Neo",
            "customer_phone": cust_phone,
            "items": [item],
            "payment_method": "ONLINE",
        },
        headers=cust_hdr,
    )
    assert checkout.status_code in (200, 201), checkout.text


def test_utc_normalisation_handles_naive_and_aware_timestamps():
    """SQLite returns naive timestamps; PostgreSQL returns aware ones."""
    from datetime import datetime, timezone

    from app.services.booking_service import _as_utc

    naive = datetime(2026, 1, 1, 10, 0)
    aware = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
    assert _as_utc(naive) == aware
    assert _as_utc(aware) == aware
    assert _as_utc(None) is None
    ist = datetime(2026, 1, 1, 15, 30, tzinfo=timezone.utc)
    assert _as_utc(ist) == ist

