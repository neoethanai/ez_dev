from datetime import date, datetime, time, timedelta
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import settings
from app.models.booking import Booking
from app.models.slot import Slot
from app.models.user import User
from app.models.venue import Facility, Venue
from app.routers import owner as owner_router
from app.services import booking_service
from tests.conftest import TestingSessionLocal

SLOT_DATE = date(2026, 12, 14)  # Monday
WEEKEND_DATE = date(2026, 12, 19)  # Saturday
WALK_IN_PATH = "/api/v1/owner/facilities/{facility_id}/slots/{slot_id}/walk-in"
STATIC_DIR = Path(__file__).resolve().parents[1] / "app" / "static"
OWNER_HTML = STATIC_DIR / "owner.html"
BOOK_HTML = STATIC_DIR / "book.html"
TICKET_HTML = STATIC_DIR / "ticket.html"
APP_JS = STATIC_DIR / "app.js"


def _expected_wa_link(name: str, venue_code: str, digits: str) -> str:
    encoded = quote(f"Hi {name} ({venue_code})", safe="-_.!~*'()")
    return f"https://wa.me/{digits}?text={encoded}"


def _register(client: TestClient, phone: str, role: str) -> str:
    r = client.post('/auth/otp/request', json={'phone': phone, 'role': role})
    assert r.status_code == 200
    v = client.post('/auth/otp/verify', json={'phone': phone, 'code': r.json()['otp']})
    assert v.status_code == 200
    return v.json()['access_token']


def _create_active_venue(client: TestClient, token: str, name: str = 'Test Venue') -> dict:
    h = {'Authorization': f'Bearer {token}'}
    v = client.post('/venues', json={'name': name, 'address': 'Addr', 'city': 'Pune'}, headers=h)
    assert v.status_code == 201
    venue = v.json()
    pay = client.post(f"/venues/{venue['id']}/pay-registration", headers=h)
    assert pay.status_code == 201
    conf = client.post(f"/payments/mock-confirm/{pay.json()['gateway_order_id']}")
    assert conf.status_code == 200
    return venue


def _create_facility(client: TestClient, token: str, venue_id: int, **kwargs) -> dict:
    payload = {
        'name': 'Court 1', 'sport_or_category': 'Badminton', 'is_paid_booking': True,
        'price_per_slot_paise': 10000, 'slot_duration_minutes': 60, 'payment_mode': 'BOTH'
    }
    payload.update(kwargs)
    r = client.post(f'/venues/{venue_id}/facilities', json=payload, headers={'Authorization': f'Bearer {token}'})
    assert r.status_code == 201
    return r.json()


def _create_slot(client: TestClient, token: str, facility_id: int, slot_date=SLOT_DATE, start='09:00', end='10:00', price=None) -> dict:
    payload = {'slot_date': slot_date.isoformat(), 'start_time': start, 'end_time': end}
    if price is not None:
        payload['custom_price_paise'] = price
    r = client.post(f'/facilities/{facility_id}/slots', json=payload, headers={'Authorization': f'Bearer {token}'})
    assert r.status_code == 201
    return r.json()


def test_owner_whatsapp_standee_uses_wa_me_link(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(settings, "WHATSAPP_BUSINESS_NUMBER", "918087616505")
    owner = _register(client, '+919100000020', 'owner')
    venue = _create_active_venue(client, owner, 'Standee Venue')
    headers = {'Authorization': f'Bearer {owner}'}

    response = client.get(f"/api/v1/owner/venues/{venue['id']}/whatsapp-link", headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert data['whatsapp_number'] == '918087616505'
    assert data['whatsapp_link'] == _expected_wa_link(
        str(venue['name']), str(venue['venue_code']), '918087616505'
    )

    monkeypatch.setattr(settings, "WHATSAPP_BUSINESS_NUMBER", "")
    fallback = client.get(f"/api/v1/owner/venues/{venue['id']}/whatsapp-link", headers=headers)
    assert fallback.status_code == 200
    assert fallback.json()['whatsapp_link'] == _expected_wa_link(
        str(venue['name']), str(venue['venue_code']), '919100000020'
    )

    html = OWNER_HTML.read_text(encoding='utf-8')
    assert "encodeURIComponent('Hi ' + venue.name + ' (' + venue.venue_code + ')')" in html
    assert "'https://wa.me/' + digits + '?text='" in html
    assert "location.origin + '/book/'" not in html
    assert 'localhost:8000/book/' not in html
    assert 'data-qr-copy' in html
    assert 'data-qr-venue=' in html
    assert 'id="qr-venue"' not in html


def test_generate_slots_weekly_off_and_break(client: TestClient):
    owner = _register(client, '+919100000001', 'owner')
    venue = _create_active_venue(client, owner)
    fac = _create_facility(client, owner, venue['id'])
    r = client.post(f"/facilities/{fac['id']}/slots/generate", headers={'Authorization': f'Bearer {owner}'}, json={
        'start_date': '2026-12-14', 'end_date': '2026-12-15',  # Mon, Tue
        'open_time': '09:00', 'close_time': '13:00',
        'skip_weekdays': [1],  # skip Tuesday
        'break_start': '11:00', 'break_end': '12:00'
    })
    assert r.status_code == 201
    result = r.json()
    assert result['created_count'] == 3
    assert result['deleted_count'] == 0
    slots = result['slots']
    # Mon 09-10,10-11,12-13 = 3 slots; Tue skipped
    assert len(slots) == 3
    starts = [s['start_time'] for s in slots]
    assert '11:00:00' not in starts


def test_regenerate_removes_unbooked_break_and_weekly_off_slots(client: TestClient) -> None:
    owner = _register(client, '+919100000021', 'owner')
    venue = _create_active_venue(client, owner)
    fac = _create_facility(client, owner, venue['id'])
    headers = {'Authorization': f'Bearer {owner}'}

    kept = _create_slot(client, owner, fac['id'], slot_date=SLOT_DATE, start='09:00', end='10:00', price=12000)
    break_available = _create_slot(client, owner, fac['id'], slot_date=SLOT_DATE, start='10:00', end='11:00', price=13000)
    booked_in_break = _create_slot(client, owner, fac['id'], slot_date=SLOT_DATE, start='11:00', end='12:00')
    holiday_response = client.post(f"/facilities/{fac['id']}/slots", headers=headers, json={
        'slot_date': SLOT_DATE.isoformat(), 'start_time': '12:00', 'end_time': '13:00',
        'status': 'blocked', 'block_reason': 'Holiday',
    })
    assert holiday_response.status_code == 201
    weekly_off = _create_slot(client, owner, fac['id'], slot_date=date(2026, 12, 15), start='09:00', end='10:00')

    user = _register(client, '+919100000022', 'user')
    booking = client.post('/bookings', headers={'Authorization': f'Bearer {user}'}, json={
        'slot_id': booked_in_break['id'], 'payment_method': 'PAY_AT_VENUE',
    })
    assert booking.status_code == 201

    generated = client.post(f"/facilities/{fac['id']}/slots/generate", headers=headers, json={
        'start_date': '2026-12-14', 'end_date': '2026-12-15',
        'open_time': '09:00', 'close_time': '13:00',
        'skip_weekdays': [1],  # Tuesday is the new weekly off.
        'break_start': '10:00', 'break_end': '12:00',
    })
    assert generated.status_code == 201
    assert generated.json()['deleted_count'] == 2  # break slot + weekly-off slot

    with TestingSessionLocal() as db:
        assert db.get(Slot, break_available['id']) is None
        assert db.get(Slot, weekly_off['id']) is None
        assert db.execute(
            select(Slot).where(
                Slot.facility_id == fac['id'], Slot.slot_date == SLOT_DATE,
                Slot.start_time == time(10, 0),
            )
        ).scalars().first() is None
        assert db.get(Slot, booked_in_break['id']).status == 'booked'
        kept_slot = db.get(Slot, kept['id'])
        assert kept_slot.status == 'available'
        assert kept_slot.custom_price_paise == 12000
        holiday = db.get(Slot, holiday_response.json()['id'])
        assert holiday.status == 'blocked'
        assert holiday.block_reason == 'Holiday'


def test_generate_from_owner_html_payload_deletes_break_and_weekly_off_slots(
    client: TestClient,
) -> None:
    """The exact owner.html payload must purge stale AVAILABLE break/off-day slots."""
    owner = _register(client, '+919100000023', 'owner')
    venue = _create_active_venue(client, owner, 'Generate Payload Venue')
    fac = _create_facility(client, owner, venue['id'])
    headers = {'Authorization': f'Bearer {owner}'}

    tuesday = SLOT_DATE + timedelta(days=1)
    wednesday = SLOT_DATE + timedelta(days=2)
    kept = _create_slot(client, owner, fac['id'], slot_date=wednesday, start='09:00', end='10:00')
    monday_open = _create_slot(client, owner, fac['id'], slot_date=SLOT_DATE, start='09:00', end='10:00')
    break_1400 = _create_slot(client, owner, fac['id'], slot_date=SLOT_DATE, start='14:00', end='15:00')
    break_1800 = _create_slot(client, owner, fac['id'], slot_date=SLOT_DATE, start='18:00', end='19:00')
    off_day = _create_slot(client, owner, fac['id'], slot_date=tuesday, start='09:00', end='10:00')

    booked_break = _create_slot(client, owner, fac['id'], slot_date=SLOT_DATE, start='16:00', end='17:00')
    customer = _register(client, '+919100000024', 'user')
    booking = client.post('/bookings', headers={'Authorization': f'Bearer {customer}'}, json={
        'slot_id': booked_break['id'], 'payment_method': 'PAY_AT_VENUE',
    })
    assert booking.status_code == 201

    # This is the body assembled by owner.html's bulk-gen-form submit handler.
    generated = client.post(f"/facilities/{fac['id']}/slots/generate", headers=headers, json={
        'start_date': SLOT_DATE.isoformat(),
        'end_date': wednesday.isoformat(),
        'open_time': '09:00',
        'close_time': '20:00',
        'weekly_off_days': [0, 1],
        'break_start': '14:00',
        'break_end': '19:00',
    })
    assert generated.status_code == 201, generated.text
    assert generated.json()['created_count'] == 5
    assert generated.json()['deleted_count'] == 4

    with TestingSessionLocal() as db:
        assert db.get(Slot, break_1400['id']) is None
        assert db.get(Slot, break_1800['id']) is None
        assert db.get(Slot, off_day['id']) is None
        assert db.get(Slot, monday_open['id']) is None
        assert db.get(Slot, kept['id']) is not None
        assert db.get(Slot, booked_break['id']).status == 'booked'
        remaining_starts = {
            row.start_time
            for row in db.execute(
                select(Slot).where(
                    Slot.facility_id == fac['id'], Slot.slot_date == SLOT_DATE
                )
            ).scalars()
        }
        assert time(14, 0) not in remaining_starts
        assert time(18, 0) not in remaining_starts


def test_weekend_and_bulk_vacation_pricing_without_affecting_booked(client: TestClient):
    owner = _register(client, '+919100000002', 'owner')
    venue = _create_active_venue(client, owner)
    fac = _create_facility(client, owner, venue['id'], price_per_slot_paise=10000)
    # generate weekend with weekend_price
    r = client.post(f"/facilities/{fac['id']}/slots/generate", headers={'Authorization': f'Bearer {owner}'}, json={
        'start_date': WEEKEND_DATE.isoformat(), 'end_date': WEEKEND_DATE.isoformat(),
        'open_time': '09:00', 'close_time': '11:00', 'weekend_price': 15000
    })
    assert r.status_code == 201
    slots = r.json()['slots']
    assert all(s['effective_price_paise'] == 15000 for s in slots)

    # create a booked slot on Monday and try bulk price
    mon_slot = _create_slot(client, owner, fac['id'], slot_date=SLOT_DATE, start='09:00', end='10:00')
    user = _register(client, '+919100000003', 'user')
    b = client.post('/bookings', json={'slot_id': mon_slot['id'], 'payment_method': 'PAY_AT_VENUE'}, headers={'Authorization': f'Bearer {user}'})
    assert b.status_code == 201
    other_slot = _create_slot(client, owner, fac['id'], slot_date=SLOT_DATE, start='10:00', end='11:00')

    bulk = client.post(f"/api/v1/owner/facilities/{fac['id']}/slots/bulk-price", headers={'Authorization': f'Bearer {owner}'}, json={
        'start_date': SLOT_DATE.isoformat(), 'end_date': SLOT_DATE.isoformat(), 'price_paise': 20000
    })
    assert bulk.status_code == 200
    assert bulk.json()['updated_count'] == 1  # only available slot
    # booked slot unchanged
    with TestingSessionLocal() as db:
        s = db.get(Slot, mon_slot['id'])
        assert s.custom_price_paise is None


def test_holiday_block_range(client: TestClient):
    owner = _register(client, '+919100000004', 'owner')
    venue = _create_active_venue(client, owner)
    fac = _create_facility(client, owner, venue['id'])
    s1 = _create_slot(client, owner, fac['id'], slot_date=SLOT_DATE, start='09:00', end='10:00')
    s2 = _create_slot(client, owner, fac['id'], slot_date=SLOT_DATE, start='10:00', end='11:00')
    # book s2
    user = _register(client, '+919100000005', 'user')
    client.post('/bookings', json={'slot_id': s2['id'], 'payment_method': 'PAY_AT_VENUE'}, headers={'Authorization': f'Bearer {user}'})

    r = client.post(f"/api/v1/owner/facilities/{fac['id']}/slots/block-range", headers={'Authorization': f'Bearer {owner}'}, json={
        'start_date': SLOT_DATE.isoformat(), 'end_date': SLOT_DATE.isoformat(), 'reason': 'Holiday'
    })
    assert r.status_code == 200
    assert r.json()['updated_count'] == 1
    with TestingSessionLocal() as db:
        assert db.get(Slot, s1['id']).status == 'blocked'
        assert db.get(Slot, s2['id']).status == 'booked'


def test_walk_in_booking(client: TestClient):
    assert owner_router.WALK_IN_ROUTE == WALK_IN_PATH.removeprefix('/api/v1/owner')
    html = OWNER_HTML.read_text(encoding='utf-8')
    assert f"var WALK_IN_ENDPOINT = '{WALK_IN_PATH}';" in html

    owner = _register(client, '+919100000006', 'owner')
    venue = _create_active_venue(client, owner)
    fac = _create_facility(client, owner, venue['id'], price_per_slot_paise=5000)
    slot = _create_slot(client, owner, fac['id'])
    path = WALK_IN_PATH.replace('{facility_id}', str(fac['id'])).replace('{slot_id}', str(slot['id']))
    r = client.post(path, headers={'Authorization': f'Bearer {owner}'}, json={
        'customer_name': 'Walk In', 'customer_phone': '+919999999991', 'booking_source': 'WALK_IN', 'paid_at_venue': True
    })
    assert r.status_code in (200, 201)
    assert r.status_code == 201
    data = r.json()
    assert data['booking_code'].startswith('BK')
    assert data['status'] == 'confirmed'
    assert data['payment_status'] == 'PAID'
    assert data['booking_source'] == 'WALK_IN'
    with TestingSessionLocal() as db:
        assert db.get(Slot, slot['id']).status == 'booked'


def test_owner_mark_paid_and_check_in(client: TestClient):
    owner = _register(client, '+919100000007', 'owner')
    venue = _create_active_venue(client, owner)
    fac = _create_facility(client, owner, venue['id'], price_per_slot_paise=5000)
    slot = _create_slot(client, owner, fac['id'])
    user = _register(client, '+919100000008', 'user')
    b = client.post('/bookings', json={'slot_id': slot['id'], 'payment_method': 'PAY_AT_VENUE'}, headers={'Authorization': f'Bearer {user}'})
    assert b.status_code == 201
    booking_id = b.json()['id']
    assert b.json()['payment_status'] == 'PENDING'

    r = client.post(f'/api/v1/owner/bookings/{booking_id}/mark-paid', headers={'Authorization': f'Bearer {owner}'})
    assert r.status_code == 200
    assert r.json()['payment_status'] == 'PAID'

    # check-in (already paid, should still work and remain PAID)
    r2 = client.post(f'/api/v1/owner/bookings/{booking_id}/check-in', headers={'Authorization': f'Bearer {owner}'})
    assert r2.status_code == 200
    assert r2.json()['checked_in_at'] is not None
    assert r2.json()['payment_status'] == 'PAID'


def test_no_show_increments_count_and_blocks_pay_at_venue(client: TestClient):
    owner = _register(client, '+919100000009', 'owner')
    venue = _create_active_venue(client, owner)
    fac = _create_facility(client, owner, venue['id'], price_per_slot_paise=5000, payment_mode='BOTH')
    user_phone = '+919100000010'
    user_token = _register(client, user_phone, 'user')
    headers = {'Authorization': f'Bearer {user_token}'}

    # create 2 no-shows
    for i in range(2):
        slot = _create_slot(client, owner, fac['id'], start=f'{9+i:02d}:00', end=f'{10+i:02d}:00')
        b = client.post('/bookings', json={'slot_id': slot['id'], 'payment_method': 'PAY_AT_VENUE'}, headers=headers)
        assert b.status_code == 201
        r = client.post(f"/api/v1/owner/bookings/{b.json()['id']}/no-show", headers={'Authorization': f'Bearer {owner}'})
        assert r.status_code == 200
        assert r.json()['status'] == 'NO_SHOW'
        assert r.json()['payment_status'] == 'UNPAID_NO_SHOW'
        # slot freed for future
        with TestingSessionLocal() as db:
            assert db.get(Slot, slot['id']).status == 'available'
            u = db.execute(select(User).where(User.phone == user_phone)).scalars().first()
            assert u.no_show_count == i + 1

    # now PAY_AT_VENUE should be blocked
    slot3 = _create_slot(client, owner, fac['id'], start='11:00', end='12:00')
    b3 = client.post('/bookings', json={'slot_id': slot3['id'], 'payment_method': 'PAY_AT_VENUE'}, headers=headers)
    assert b3.status_code == 403
    assert 'Online prepayment is required' in b3.json()['detail']

    # ONLINE should still work
    b4 = client.post('/bookings', json={'slot_id': slot3['id'], 'payment_method': 'ONLINE'}, headers=headers)
    assert b4.status_code == 201
    assert b4.json()['payment_method'] == 'ONLINE'


def test_owner_cancel_requires_reason_and_sets_refund_due(client: TestClient):
    owner = _register(client, '+919100000011', 'owner')
    venue = _create_active_venue(client, owner)
    fac = _create_facility(client, owner, venue['id'], price_per_slot_paise=5000)
    slot = _create_slot(client, owner, fac['id'])
    user = _register(client, '+919100000012', 'user')

    b = client.post('/bookings', json={'slot_id': slot['id']}, headers={'Authorization': f'Bearer {user}'})
    assert b.status_code == 201
    # confirm online payment
    client.post(f"/payments/mock-confirm/{b.json()['gateway_order_id']}")
    booking_id = b.json()['id']

    # missing reason
    r = client.post(f'/api/v1/owner/bookings/{booking_id}/cancel', headers={'Authorization': f'Bearer {owner}'}, json={'reason': ''})
    assert r.status_code == 400

    r2 = client.post(f'/api/v1/owner/bookings/{booking_id}/cancel', headers={'Authorization': f'Bearer {owner}'}, json={'reason': 'Venue maintenance'})
    assert r2.status_code == 200
    data = r2.json()
    assert data['status'] == 'CANCELLED'
    assert data['cancelled_by'] == 'OWNER'
    assert data['cancellation_reason'] == 'Venue maintenance'
    assert data['payment_status'] == 'REFUND_DUE'
    with TestingSessionLocal() as db:
        assert db.get(Slot, slot['id']).status == 'available'
        v = db.get(Venue, venue['id'])
        assert v.owner_cancellation_count == 1


def test_customer_today_booking_shows_in_owner_bookings(client: TestClient):
    """BK14025-style regression: a customer's PAY_AT_VENUE booking for today must be visible."""
    owner = _register(client, '+919100000013', 'owner')
    venue = _create_active_venue(client, owner, 'Today Venue')
    fac = _create_facility(client, owner, venue['id'], price_per_slot_paise=7500)
    today_ist = datetime.now(ZoneInfo('Asia/Kolkata')).date()
    slot = _create_slot(client, owner, fac['id'], slot_date=today_ist, start='09:00', end='10:00')

    customer_phone = '+919100000014'
    customer_token = _register(client, customer_phone, 'user')
    customer_headers = {'Authorization': f'Bearer {customer_token}'}
    created = client.post('/bookings', json={
        'slot_id': slot['id'], 'payment_method': 'PAY_AT_VENUE'
    }, headers=customer_headers)
    assert created.status_code == 201
    booking = created.json()
    assert booking['payment_method'] == 'PAY_AT_VENUE'
    assert booking['payment_status'] == 'PENDING'
    assert booking['slot_date'] == today_ist.isoformat()

    with TestingSessionLocal() as db:
        row = db.get(Booking, booking['id'])
        assert row.slot_date == today_ist
        assert row.start_time is not None
        assert row.customer_name == customer_phone
        assert row.customer_phone == customer_phone

    response = client.get('/api/v1/owner/bookings', params={'date_filter': 'today'}, headers={
        'Authorization': f'Bearer {owner}'
    })
    assert response.status_code == 200
    data = response.json()
    assert booking['booking_code'] in [item['booking_code'] for item in data['items']]
    owner_item = next(item for item in data['items'] if item['booking_code'] == booking['booking_code'])
    assert owner_item['slot_date'] == today_ist.isoformat()
    assert owner_item['customer_phone'] == customer_phone
    assert data['summary']['venue_pending_total'] == booking['amount_paise']


@pytest.mark.parametrize(
    ("facility_mode", "payment_method", "expected_status"),
    [
        ("PAY_AT_VENUE", "PAY_AT_VENUE", "confirmed"),
        ("BOTH", "ONLINE", "pending_payment"),
    ],
)
def test_book_html_payload_booking_visible_in_owner_today_and_all(
    client: TestClient,
    facility_mode: str,
    payment_method: str,
    expected_status: str,
) -> None:
    """BK60403-style regression: the exact book.html cart payload must be listable."""
    book_html = BOOK_HTML.read_text(encoding="utf-8")
    assert (
        "body: JSON.stringify({\n"
        "              venue_slug: venueCode,\n"
        "              customer_name: name,\n"
        "              customer_phone: phone,\n"
        "              items: cartItems.map(function (item) {\n"
        "                return {\n"
        "                  facility_id: item.facility_id,\n"
        "                  booking_date: item.booking_date,\n"
        "                  start_time: item.start_time,\n"
        "                  duration_minutes: item.duration_minutes,\n"
        "                };\n"
        "              }),\n"
        "              booking_source: source,\n"
        "              payment_method: selectedCartPaymentMethod(),\n"
        "              wa_token: waToken || undefined,\n"
        "            })" in book_html
    )

    app_js = APP_JS.read_text(encoding="utf-8")
    assert "return paymentStatus === 'PAID' ? 'PAID' : 'PAY AT VENUE';" in app_js
    assert "return 'UNPAID (ONLINE)';" in app_js
    assert "EZB.paymentLabel(" in BOOK_HTML.read_text(encoding="utf-8")
    assert "EZB.paymentLabel(" in TICKET_HTML.read_text(encoding="utf-8")

    owner = _register(client, "+919100000017", "owner")
    venue = _create_active_venue(client, owner, "Book Page Venue")
    facility = _create_facility(
        client,
        owner,
        venue["id"],
        price_per_slot_paise=5000,
        payment_mode=facility_mode,
    )
    today_ist = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    _create_slot(
        client, owner, facility["id"], slot_date=today_ist, start="11:00", end="12:00"
    )

    customer_token = _register(client, "+919100000018", "user")
    # This is the exact body book.html sends from its cart checkout button.
    payload = {
        "venue_slug": venue["venue_code"],
        "customer_name": "Book Page Customer",
        "customer_phone": "+919100000018",
        "items": [
            {
                "facility_id": facility["id"],
                "booking_date": today_ist.isoformat(),
                "start_time": "11:00",
                "duration_minutes": 60,
            }
        ],
        "booking_source": "web",
    }
    created = client.post(
        "/api/v1/public/bookings/cart",
        json=payload,
        headers={"Authorization": f"Bearer {customer_token}"},
    )
    assert created.status_code == 201
    result = created.json()
    assert result["payment_method"] == payment_method
    assert result["payment_status"] == "PENDING"
    booking = result["bookings"][0]
    assert booking["status"] == expected_status
    assert booking["payment_method"] == payment_method
    assert booking["payment_status"] == "PENDING"

    ticket = client.get(f"/bookings/{result['cart_group_code']}/ticket")
    assert ticket.status_code == 200
    assert ticket.json()["payment_method"] == payment_method
    assert ticket.json()["payment_status"] == "PENDING"

    for date_filter in ("today", "all"):
        response = client.get(
            "/api/v1/owner/bookings",
            params={"date_filter": date_filter},
            headers={"Authorization": f"Bearer {owner}"},
        )
        assert response.status_code == 200
        data = response.json()
        codes = [item["booking_code"] for item in data["items"]]
        assert booking["booking_code"] in codes
        owner_item = next(
            item for item in data["items"] if item["booking_code"] == booking["booking_code"]
        )
        assert owner_item["status"] == expected_status
        assert owner_item["payment_method"] == payment_method
        assert owner_item["payment_status"] == "PENDING"
        assert owner_item["slot_date"] == today_ist.isoformat()


def test_booking_field_backfill_repairs_legacy_rows(client: TestClient):
    owner = _register(client, '+919100000015', 'owner')
    venue = _create_active_venue(client, owner, 'Legacy Venue')
    fac = _create_facility(client, owner, venue['id'])
    slot = _create_slot(client, owner, fac['id'])
    customer_phone = '+919100000016'
    customer_token = _register(client, customer_phone, 'user')
    created = client.post('/bookings', json={
        'slot_id': slot['id'], 'payment_method': 'PAY_AT_VENUE'
    }, headers={'Authorization': f'Bearer {customer_token}'})
    assert created.status_code == 201
    booking_id = created.json()['id']

    with TestingSessionLocal() as db:
        row = db.get(Booking, booking_id)
        row.slot_date = None
        row.start_time = None
        row.customer_name = None
        row.customer_phone = None
        db.add(row)
        db.commit()

        assert booking_service.backfill_booking_slot_fields(db) == 1
        db.refresh(row)
        assert row.slot_date == SLOT_DATE
        assert row.start_time is not None
        assert row.customer_name == customer_phone
        assert row.customer_phone == customer_phone
        assert booking_service.backfill_booking_slot_fields(db) == 0
