from datetime import date, datetime, time

from fastapi.testclient import TestClient

from app.models.booking import Booking
from app.models.slot import Slot
from app.models.user import User
from app.models.venue import Facility, Venue
from app.services import booking_service
from tests.conftest import TestingSessionLocal


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _register(client: TestClient, phone: str, role: str) -> str:
    otp = client.post("/auth/otp/request", json={"phone": phone, "role": role})
    assert otp.status_code == 200
    verify = client.post("/auth/otp/verify", json={"phone": phone, "code": otp.json()["otp"]})
    assert verify.status_code == 200
    return verify.json()["access_token"]


def _create_active_venue(client: TestClient, token: str) -> dict:
    venue = client.post("/venues", json={"name": "Desk Venue", "address": "A", "city": "Pune"}, headers=_auth(token)).json()
    reg = client.post(f"/venues/{venue['id']}/pay-registration", headers=_auth(token)).json()
    ok = client.post(f"/payments/mock-confirm/{reg['gateway_order_id']}")
    assert ok.status_code == 200
    return venue


def _user_by_token_phone(db, phone: str):
    # phone may be stored normalized; fall back to latest user.
    user = db.query(User).filter(User.phone.endswith(phone[-10:])).order_by(User.id.desc()).first()
    assert user is not None
    return user


def test_owner_desk_groups_cart_and_collects_once(client: TestClient):
    owner_token = _register(client, "9000000101", "owner")
    _register(client, "9000000102", "user")
    venue = _create_active_venue(client, owner_token)
    fid = client.post(f"/venues/{venue['id']}/facilities", json={"name":"Court 1","sport_or_category":"Badminton","is_paid_booking":True,"price_per_slot_paise":100000,"slot_duration_minutes":60}, headers=_auth(owner_token)).json()["id"]

    today = datetime.now(booking_service.IST_TIMEZONE).date()
    s1 = client.post(f"/facilities/{fid}/slots", json={"slot_date": today.isoformat(), "start_time":"07:30", "end_time":"08:30"}, headers=_auth(owner_token)).json()["id"]
    s2 = client.post(f"/facilities/{fid}/slots", json={"slot_date": today.isoformat(), "start_time":"08:30", "end_time":"09:30"}, headers=_auth(owner_token)).json()["id"]

    db = TestingSessionLocal()
    try:
        user = _user_by_token_phone(db, "9000000102")
        v = db.query(Venue).filter(Venue.id == venue["id"]).first()
        f = db.query(Facility).filter(Facility.id == fid).first()
        slot1 = db.get(Slot, s1); slot2 = db.get(Slot, s2)
        slot1.status = "booked"; slot2.status = "booked"
        b1 = Booking(booking_code="BKG1A", cart_group_code="CART1", user_id=user.id, slot_id=s1, facility_id=f.id, venue_id=v.id, slot_date=today, start_time=time(7,30), duration_minutes=60, customer_name="Cust", customer_phone=user.phone, booking_source="WEB", amount_paise=133300, status="confirmed", payment_method="PAY_AT_VENUE", payment_status="PENDING")
        b2 = Booking(booking_code="BKG1B", cart_group_code="CART1", user_id=user.id, slot_id=s2, facility_id=f.id, venue_id=v.id, slot_date=today, start_time=time(8,30), duration_minutes=60, customer_name="Cust", customer_phone=user.phone, booking_source="WEB", amount_paise=133300, status="confirmed", payment_method="PAY_AT_VENUE", payment_status="PENDING")
        db.add_all([slot1, slot2, b1, b2]); db.commit()
        b1_id = b1.id
        b2_id = b2.id
    finally:
        db.close()

    res = client.get("/api/v1/owner/bookings", params={"date_filter":"today","status_filter":"all"}, headers=_auth(owner_token))
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["cart_group_code"] == "CART1"
    assert item["group_slot_count"] == 2
    assert sorted(item["group_booking_ids"]) == sorted([b1_id, b2_id])
    assert item["group_total_paise"] == 266600
    assert item["amount_paise"] == 266600
    assert item["start_time"].startswith("07:30")
    assert item["end_time"].startswith("09:30")
    assert body["today_pay_at_venue_due_paise"] == 266600

    ci = client.post(f"/api/v1/owner/bookings/{b1_id}/check-in", headers=_auth(owner_token))
    assert ci.status_code == 200
    out = ci.json()
    assert out["checked_in_at"] is not None
    assert out["payment_status"] == "PAID"
    db = TestingSessionLocal()
    try:
        rows = db.query(Booking).filter(Booking.cart_group_code == "CART1").order_by(Booking.id).all()
        assert len(rows) == 2
        assert all(r.checked_in_at is not None for r in rows)
        assert all(r.payment_status == "PAID" for r in rows)
        assert all(r.status == "confirmed" for r in rows)
    finally:
        db.close()


def test_upcoming_filter_excludes_passed_today_slot(client: TestClient):
    owner_token = _register(client, "9000000201", "owner")
    _register(client, "9000000202", "user")
    venue = _create_active_venue(client, owner_token)
    fid = client.post(f"/venues/{venue['id']}/facilities", json={"name":"Court 1","sport_or_category":"Badminton","is_paid_booking":False,"price_per_slot_paise":0,"slot_duration_minutes":60}, headers=_auth(owner_token)).json()["id"]
    today = datetime.now(booking_service.IST_TIMEZONE).date()
    db = TestingSessionLocal()
    try:
        user = _user_by_token_phone(db, "9000000202")
        v = db.query(Venue).filter(Venue.id == venue["id"]).first()
        fac = db.query(Facility).filter(Facility.id == fid).first()
        past_slot = Slot(facility_id=fid, slot_date=today, start_time=time(0,0), end_time=time(0,30), status="booked")
        future_slot = Slot(facility_id=fid, slot_date=today, start_time=time(23,30), end_time=time(23,59), status="booked")
        db.add_all([past_slot, future_slot]); db.flush()
        db.add_all([
            Booking(booking_code="BKP1", user_id=user.id, slot_id=past_slot.id, facility_id=fac.id, venue_id=v.id, slot_date=today, start_time=time(0,0), duration_minutes=30, customer_name="C", customer_phone=user.phone, booking_source="WEB", amount_paise=0, status="confirmed", payment_method="PAY_AT_VENUE", payment_status="PENDING"),
            Booking(booking_code="BKF1", user_id=user.id, slot_id=future_slot.id, facility_id=fac.id, venue_id=v.id, slot_date=today, start_time=time(23,30), duration_minutes=29, customer_name="C", customer_phone=user.phone, booking_source="WEB", amount_paise=0, status="confirmed", payment_method="PAY_AT_VENUE", payment_status="PENDING"),
        ])
        db.commit()
        past_id = past_slot.id
        future_id = future_slot.id
    finally:
        db.close()

    res = client.get("/api/v1/owner/bookings", params={"date_filter":"upcoming"}, headers=_auth(owner_token))
    assert res.status_code == 200
    ids = [i["slot_id"] for i in res.json()["items"]]
    assert future_id in ids
    assert past_id not in ids


def test_prorated_price_rounds_to_whole_rupees():
    from app.models.venue import Facility
    from app.services import booking_pricing_service

    facility = Facility(venue_id=1, name="C1", sport_or_category="Badminton", is_paid_booking=True, price_per_slot_paise=200000, slot_duration_minutes=60)
    slot = Slot(facility_id=1, slot_date=date(2026,12,16), start_time=time(9,0), end_time=time(10,0), status="available")
    # 40 mins of 2000 rupees/hour => 1333.333... => 1333 rupees
    r40 = booking_pricing_service.resolve_interval_price(facility, date(2026,12,16), time(9,0), 40, (slot,))
    assert r40.amount_paise == 133300
    # 20 mins => 666.666... => 667 rupees
    r20 = booking_pricing_service.resolve_interval_price(facility, date(2026,12,16), time(9,0), 20, (slot,))
    assert r20.amount_paise == 66700


def test_owner_desk_splits_multi_court_cart_but_groups_same_court_extension(client: TestClient):
    owner_token = _register(client, "9000000301", "owner")
    _register(client, "9000000302", "user")
    venue = _create_active_venue(client, owner_token)
    fid2 = client.post(
        f"/venues/{venue['id']}/facilities",
        json={"name": "Court 2", "sport_or_category": "Badminton", "is_paid_booking": True, "price_per_slot_paise": 133300, "slot_duration_minutes": 120},
        headers=_auth(owner_token),
    ).json()["id"]
    fid3 = client.post(
        f"/venues/{venue['id']}/facilities",
        json={"name": "Court 3", "sport_or_category": "Badminton", "is_paid_booking": True, "price_per_slot_paise": 133300, "slot_duration_minutes": 120},
        headers=_auth(owner_token),
    ).json()["id"]
    fid1 = client.post(
        f"/venues/{venue['id']}/facilities",
        json={"name": "Court 1", "sport_or_category": "Badminton", "is_paid_booking": True, "price_per_slot_paise": 100000, "slot_duration_minutes": 60},
        headers=_auth(owner_token),
    ).json()["id"]

    today = datetime.now(booking_service.IST_TIMEZONE).date()
    db = TestingSessionLocal()
    try:
        user = _user_by_token_phone(db, "9000000302")
        v = db.query(Venue).filter(Venue.id == venue["id"]).first()
        f1 = db.query(Facility).filter(Facility.id == fid1).first()
        f2 = db.query(Facility).filter(Facility.id == fid2).first()
        f3 = db.query(Facility).filter(Facility.id == fid3).first()

        # Multi-court single cart: Court 2 and Court 3, same cart_group_code, same time.
        s2 = Slot(facility_id=fid2, slot_date=today, start_time=time(9, 0), end_time=time(11, 0), status="booked")
        s3 = Slot(facility_id=fid3, slot_date=today, start_time=time(9, 0), end_time=time(11, 0), status="booked")
        # Single-court extended booking: Court 1, two contiguous slots, same cart_group_code.
        s1a = Slot(facility_id=fid1, slot_date=today, start_time=time(7, 30), end_time=time(8, 30), status="booked")
        s1b = Slot(facility_id=fid1, slot_date=today, start_time=time(8, 30), end_time=time(9, 30), status="booked")
        db.add_all([s2, s3, s1a, s1b])
        db.flush()

        b_c2 = Booking(
            booking_code="BKMC2", cart_group_code="CARTMC", user_id=user.id, slot_id=s2.id, facility_id=f2.id, venue_id=v.id,
            slot_date=today, start_time=time(9, 0), duration_minutes=120, customer_name="Cust", customer_phone=user.phone,
            booking_source="WEB", amount_paise=133300, status="confirmed", payment_method="PAY_AT_VENUE", payment_status="PENDING",
        )
        b_c3 = Booking(
            booking_code="BKMC3", cart_group_code="CARTMC", user_id=user.id, slot_id=s3.id, facility_id=f3.id, venue_id=v.id,
            slot_date=today, start_time=time(9, 0), duration_minutes=120, customer_name="Cust", customer_phone=user.phone,
            booking_source="WEB", amount_paise=133300, status="confirmed", payment_method="PAY_AT_VENUE", payment_status="PENDING",
        )
        b_1a = Booking(
            booking_code="BKEX1A", cart_group_code="CARTEX", user_id=user.id, slot_id=s1a.id, facility_id=f1.id, venue_id=v.id,
            slot_date=today, start_time=time(7, 30), duration_minutes=60, customer_name="Cust", customer_phone=user.phone,
            booking_source="WEB", amount_paise=100000, status="confirmed", payment_method="PAY_AT_VENUE", payment_status="PENDING",
        )
        b_1b = Booking(
            booking_code="BKEX1B", cart_group_code="CARTEX", user_id=user.id, slot_id=s1b.id, facility_id=f1.id, venue_id=v.id,
            slot_date=today, start_time=time(8, 30), duration_minutes=60, customer_name="Cust", customer_phone=user.phone,
            booking_source="WEB", amount_paise=100000, status="confirmed", payment_method="PAY_AT_VENUE", payment_status="PENDING",
        )
        db.add_all([b_c2, b_c3, b_1a, b_1b])
        db.commit()
        ids = {"c2": b_c2.id, "c3": b_c3.id, "c1a": b_1a.id, "c1b": b_1b.id}
    finally:
        db.close()

    res = client.get("/api/v1/owner/bookings", params={"date_filter": "today", "status_filter": "all"}, headers=_auth(owner_token))
    assert res.status_code == 200
    items = res.json()["items"]

    multi = [i for i in items if i.get("cart_group_code") == "CARTMC"]
    assert len(multi) == 2
    by_facility = {i["facility_name"]: i for i in multi}
    assert set(by_facility.keys()) == {"Court 2", "Court 3"}
    for name in ("Court 2", "Court 3"):
        item = by_facility[name]
        assert item["start_time"].startswith("09:00")
        assert item["end_time"].startswith("11:00")
        assert item["amount_paise"] == 133300
        assert item["group_total_paise"] == 133300
        assert item["group_slot_count"] == 1
    assert by_facility["Court 2"]["group_booking_ids"] == [ids["c2"]]
    assert by_facility["Court 3"]["group_booking_ids"] == [ids["c3"]]
    assert by_facility["Court 2"]["booking_code"] == "BKMC2"
    assert by_facility["Court 3"]["booking_code"] == "BKMC3"

    extended = [i for i in items if i.get("cart_group_code") == "CARTEX"]
    assert len(extended) == 1
    item = extended[0]
    assert item["facility_name"] == "Court 1"
    assert item["group_slot_count"] == 2
    assert sorted(item["group_booking_ids"]) == sorted([ids["c1a"], ids["c1b"]])
    assert item["start_time"].startswith("07:30")
    assert item["end_time"].startswith("09:30")
    assert item["amount_paise"] == 200000
    assert item["group_total_paise"] == 200000


def test_list_my_bookings_consolidates_multi_court_cart_and_uses_booked_duration_end_time():
    db = TestingSessionLocal()
    try:
        owner = User(phone="9000000401", full_name="Owner", role="owner")
        customer = User(phone="9000000402", full_name="Cust", role="user")
        db.add_all([owner, customer])
        db.flush()

        venue = Venue(owner_id=owner.id, name="Dur Venue", address="A", city="Pune", venue_code="DUR1", is_paid_active=True)
        db.add(venue)
        db.flush()
        court2 = Facility(venue_id=venue.id, name="Court 2", sport_or_category="Badminton", is_paid_booking=True, price_per_slot_paise=133300, slot_duration_minutes=120)
        court3 = Facility(venue_id=venue.id, name="Court 3", sport_or_category="Badminton", is_paid_booking=True, price_per_slot_paise=133300, slot_duration_minutes=120)
        db.add_all([court2, court3])
        db.flush()

        day = date(2026, 12, 21)
        # 90-min grid slots, but customer booked 120 mins starting 09:00 => ends 11:00 (not 12:00).
        c2_s1 = Slot(facility_id=court2.id, slot_date=day, start_time=time(9, 0), end_time=time(10, 30), status="booked")
        c2_s2 = Slot(facility_id=court2.id, slot_date=day, start_time=time(10, 30), end_time=time(12, 0), status="booked")
        c3_s1 = Slot(facility_id=court3.id, slot_date=day, start_time=time(9, 0), end_time=time(10, 30), status="booked")
        c3_s2 = Slot(facility_id=court3.id, slot_date=day, start_time=time(10, 30), end_time=time(12, 0), status="booked")
        db.add_all([c2_s1, c2_s2, c3_s1, c3_s2])
        db.flush()

        rows = [
            Booking(booking_code="BKC2A", cart_group_code="BKD0E2EE", user_id=customer.id, slot_id=c2_s1.id, facility_id=court2.id, venue_id=venue.id, slot_date=day, start_time=time(9, 0), duration_minutes=120, customer_name="Cust", customer_phone=customer.phone, booking_source="WEB", amount_paise=66650, status="confirmed", payment_method="ONLINE", payment_status="PAID"),
            Booking(booking_code="BKC2B", cart_group_code="BKD0E2EE", user_id=customer.id, slot_id=c2_s2.id, facility_id=court2.id, venue_id=venue.id, slot_date=day, start_time=time(10, 30), duration_minutes=120, customer_name="Cust", customer_phone=customer.phone, booking_source="WEB", amount_paise=66650, status="confirmed", payment_method="ONLINE", payment_status="PAID"),
            Booking(booking_code="BKC3A", cart_group_code="BKD0E2EE", user_id=customer.id, slot_id=c3_s1.id, facility_id=court3.id, venue_id=venue.id, slot_date=day, start_time=time(9, 0), duration_minutes=120, customer_name="Cust", customer_phone=customer.phone, booking_source="WEB", amount_paise=66650, status="confirmed", payment_method="ONLINE", payment_status="PAID"),
            Booking(booking_code="BKC3B", cart_group_code="BKD0E2EE", user_id=customer.id, slot_id=c3_s2.id, facility_id=court3.id, venue_id=venue.id, slot_date=day, start_time=time(10, 30), duration_minutes=120, customer_name="Cust", customer_phone=customer.phone, booking_source="WEB", amount_paise=66650, status="confirmed", payment_method="ONLINE", payment_status="PAID"),
        ]
        db.add_all(rows)
        db.commit()

        items = booking_service.list_my_bookings(db, customer, limit=20, offset=0)
        assert len(items) == 1
        item = items[0]
        assert item.cart_group_code == "BKD0E2EE"
        assert item.booking_code == "BKD0E2EE"
        assert item.facility_name == "Court 2, Court 3"
        assert item.start_time == time(9, 0)
        assert item.end_time == time(11, 0)  # 2h booking, not slot-grid end 12:00
        assert item.amount_paise == 266600
        assert item.ticket_url.endswith("/ticket/BKD0E2EE")

        ticket = booking_service.get_booking_ticket(db, "BKD0E2EE")
        assert ticket.combined is True
        assert ticket.cart_group_code == "BKD0E2EE"
        assert ticket.facility_name == "Court 2, Court 3"
        assert ticket.start_time == time(9, 0)
        assert ticket.end_time == time(11, 0)
        assert ticket.amount_paise == 266600
        assert ticket.total_paise == 266600
        assert [i.facility_name for i in ticket.items] == ["Court 2", "Court 3"]
        assert all(i.start_time == time(9, 0) and i.end_time == time(11, 0) for i in ticket.items)
    finally:
        db.close()
