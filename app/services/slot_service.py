import math
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from fastapi import HTTPException, status
from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.slot import Slot
from app.models.user import User
from app.models.venue import Facility, Venue
from app.schemas.slot import (
    BlockRangeRequest,
    BulkActionOut,
    BulkPriceUpdateRequest,
    ManualSlotCreate,
    SlotGenerateOut,
    SlotGenerateRequest,
    SlotOut,
    SlotStatusUpdate,
    VenueSearchOut,
)
from app.services import staff_service
from app.services.booking_service import release_expired_reservations
from app.services.pricing_service import format_rupees
from app.services.venue_service import record_schedule_log, schedule_actor_name

EARTH_RADIUS_KM = 6371.0
IST_TIMEZONE = ZoneInfo("Asia/Kolkata")
WEEKDAY_ABBR: tuple[str, ...] = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def slot_is_passed(
    slot_date: date,
    start_time: time,
    now: datetime | None = None,
) -> bool:
    """Return True when a slot starts now or earlier on today's IST date."""
    current = now or datetime.now(IST_TIMEZONE)
    if current.tzinfo is None:
        current = current.replace(tzinfo=IST_TIMEZONE)
    return slot_date == current.date() and start_time <= current.time()


def _validate_date_range(start_date: date, end_date: date) -> None:
    """Reject reversed date ranges before any slot mutation is attempted."""
    if end_date < start_date:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="end_date must be on or after start_date",
        )


def _require_owner(owner: User) -> None:
    if owner.role != "owner":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only owners can manage slots",
        )


def _get_managed_facility(
    db: Session,
    owner: User,
    facility_id: int,
    *,
    lock: bool = True,
) -> tuple[Facility, Venue]:
    """Fetch a facility in the caller's counter scope, optionally locking its row."""
    stmt = (
        select(Facility, Venue)
        .join(Venue, Facility.venue_id == Venue.id)
        .where(Facility.id == facility_id, staff_service.venue_access_clause(db, owner))
    )
    if lock:
        stmt = stmt.with_for_update(of=Facility)
    row = db.execute(stmt).first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Facility not found",
        )
    facility, venue = row
    return facility, venue


def _slot_to_out(slot: Slot, fallback_price_paise: int) -> SlotOut:
    effective_price = (
        slot.custom_price_paise if slot.custom_price_paise is not None else fallback_price_paise
    )
    return SlotOut(
        id=slot.id,
        facility_id=slot.facility_id,
        slot_date=slot.slot_date,
        start_time=slot.start_time,
        end_time=slot.end_time,
        status=slot.status,
        effective_price_paise=effective_price,
        block_reason=slot.block_reason,
        is_passed=slot_is_passed(slot.slot_date, slot.start_time),
    )


def _haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    phi1: float = math.radians(lat1)
    phi2: float = math.radians(lat2)
    delta_phi: float = math.radians(lat2 - lat1)
    delta_lambda: float = math.radians(lng2 - lng1)
    a: float = (
        math.sin(delta_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
    )
    a = min(1.0, max(0.0, a))
    return 2 * EARTH_RADIUS_KM * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _weekend_price_paise(facility: Facility, payload: SlotGenerateRequest) -> int | None:
    if payload.weekend_price is not None:
        return int(payload.weekend_price)
    if facility.weekend_price is not None:
        return int(facility.weekend_price)
    return None


def _slot_in_closed_window(slot: Slot, payload: SlotGenerateRequest) -> bool:
    """True when an unbooked slot falls in a weekly off-day or break window."""
    if slot.slot_date.weekday() in payload.skip_weekdays:
        return True
    if payload.break_start is None or payload.break_end is None:
        return False
    return slot.start_time < payload.break_end and slot.end_time > payload.break_start


def _schedule_targets(
    db: Session,
    facility: Facility,
    apply_to_category: bool,
    *,
    lock: bool = False,
) -> list[Facility]:
    """One unit by default, or every active unit in the same category on request.

    Category writes lock every affected unit in ascending id order. Two owners
    generating from different units of the same category must acquire the locks
    in the same order, otherwise they deadlock (or race into duplicate slots and
    turn a routine Generate Slots click into a 500).
    """
    if not apply_to_category:
        return [facility]
    category_key = " ".join(str(facility.category or "").split()).casefold()
    target_ids = {
        int(value)
        for value in db.execute(
            select(Facility.id)
            .where(
                Facility.venue_id == facility.venue_id,
                Facility.is_active.is_(True),
                func.lower(func.trim(Facility.category)) == category_key,
            )
            .order_by(Facility.id)
        ).scalars().all()
    }
    # The selected unit is always part of the batch, even when archived.
    target_ids.add(int(facility.id))
    stmt = (
        select(Facility)
        .where(Facility.id.in_(sorted(target_ids)))
        .order_by(Facility.id)
    )
    if lock:
        stmt = stmt.with_for_update(of=Facility)
    return list(db.execute(stmt).scalars().all())


def _generation_summary(facility: Facility, payload: SlotGenerateRequest) -> str:
    parts = [
        f"{payload.open_time.strftime('%H:%M')}–{payload.close_time.strftime('%H:%M')}"
    ]
    weekdays = sorted(
        {day for day in payload.skip_weekdays if 0 <= day < len(WEEKDAY_ABBR)}
    )
    if weekdays:
        parts.append("Off: " + ",".join(WEEKDAY_ABBR[day] for day in weekdays))
    weekend_price_paise = _weekend_price_paise(facility, payload)
    if weekend_price_paise is not None:
        parts.append(f"Weekend {format_rupees(weekend_price_paise)}")
    return " • ".join(parts)


def generate_slots(
    db: Session,
    owner: User,
    facility_id: int,
    payload: SlotGenerateRequest,
    apply_to_category: bool = False,
) -> SlotGenerateOut:
    _validate_date_range(payload.start_date, payload.end_date)
    # For category-wide writes the primary row is locked together with every
    # other unit (in id order) by _schedule_targets; locking it here first would
    # allow two concurrent batches to acquire the same locks in reverse order.
    facility, venue = _get_managed_facility(
        db=db,
        owner=owner,
        facility_id=facility_id,
        lock=not apply_to_category,
    )
    if not venue.is_paid_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Venue registration payment is not active",
        )

    targets = _schedule_targets(db, facility, apply_to_category, lock=apply_to_category)
    actor_name = schedule_actor_name(owner)
    all_slots: list[SlotOut] = []
    deleted_count = 0
    skipped_count = 0
    for target in targets:
        created, deleted, skipped, slots = _generate_slots_for_facility(db, target, payload)
        all_slots.extend(slots)
        deleted_count += deleted
        skipped_count += skipped
        record_schedule_log(
            db,
            venue_id=venue.id,
            facility_id=target.id,
            actor_name=actor_name,
            action_type="SLOTS_GENERATED",
            date_from=payload.start_date,
            date_to=payload.end_date,
            summary=_generation_summary(target, payload),
        )
    try:
        db.commit()
    except IntegrityError as exc:
        # Defensive fallback: slot inserts use ON CONFLICT DO NOTHING, so a
        # constraint error here means another writer changed data mid-batch.
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Slots changed while generating; no duplicate was created. Please retry.",
        ) from exc
    return SlotGenerateOut(
        created_count=len(all_slots),
        deleted_count=deleted_count,
        created=len(all_slots),
        skipped=skipped_count,
        slots=all_slots,
    )


def _generate_slots_for_facility(
    db: Session,
    facility: Facility,
    payload: SlotGenerateRequest,
) -> tuple[int, int, int, list[SlotOut]]:
    """Generate slots for one unit; caller owns the transaction and audit log.

    Returns ``(created, deleted, skipped, slots)``. Already-booked/existing
    positions are counted as skipped rather than inserted again, and the insert
    itself is conflict-safe so concurrent writers can never turn this into a
    duplicate-key 500.
    """
    duration_minutes = facility.slot_duration_minutes
    if duration_minutes <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Facility slot duration must be positive",
        )

    existing_rows = db.execute(
        select(Slot).where(
            Slot.facility_id == facility.id,
            Slot.slot_date >= payload.start_date,
            Slot.slot_date <= payload.end_date,
        ).with_for_update()
    ).scalars().all()
    existing: set[tuple[date, time]] = set()
    stale_available: list[Slot] = []
    for slot in existing_rows:
        if slot.status == "available" and _slot_in_closed_window(slot, payload):
            stale_available.append(slot)
            continue
        existing.add((slot.slot_date, slot.start_time))

    weekend_price_paise = _weekend_price_paise(facility, payload)
    skip_weekdays = set(payload.skip_weekdays)

    candidates: list[tuple[date, time, time, int | None]] = []
    current_date: date = payload.start_date
    while current_date <= payload.end_date:
        if current_date.weekday() not in skip_weekdays:
            is_weekend = current_date.weekday() >= 5
            custom_price = weekend_price_paise if is_weekend else None

            slot_start_dt = datetime.combine(current_date, payload.open_time)
            day_end = datetime.combine(current_date, payload.close_time)
            break_start_dt = (
                datetime.combine(current_date, payload.break_start)
                if payload.break_start is not None
                else None
            )
            break_end_dt = (
                datetime.combine(current_date, payload.break_end)
                if payload.break_end is not None
                else None
            )

            while True:
                slot_end_dt = slot_start_dt + timedelta(minutes=duration_minutes)
                if slot_end_dt > day_end:
                    break

                overlaps_break = (
                    break_start_dt is not None
                    and break_end_dt is not None
                    and slot_start_dt < break_end_dt
                    and slot_end_dt > break_start_dt
                )
                if not overlaps_break:
                    candidates.append(
                        (
                            current_date,
                            slot_start_dt.time(),
                            slot_end_dt.time(),
                            custom_price,
                        )
                    )
                slot_start_dt = slot_end_dt
        current_date += timedelta(days=1)

    new_candidates = [
        candidate
        for candidate in candidates
        if (candidate[0], candidate[1]) not in existing
    ]
    skipped_existing = len(candidates) - len(new_candidates)

    for slot in stale_available:
        db.delete(slot)
    if stale_available:
        db.flush()

    previous_max_id = int(db.execute(select(func.max(Slot.id))).scalar() or 0)
    if new_candidates:
        values = [
            {
                "facility_id": facility.id,
                "slot_date": slot_date,
                "start_time": start_time,
                "end_time": end_time,
                "status": "available",
                "custom_price_paise": custom_price,
            }
            for slot_date, start_time, end_time, custom_price in new_candidates
        ]
        # ON CONFLICT DO NOTHING keeps a concurrent insert from becoming a 500.
        # rowcount is driver-dependent for this statement, so the authoritative
        # inserted count comes from the id-based read below.
        db.execute(
            pg_insert(Slot)
            .values(values)
            .on_conflict_do_nothing(
                index_elements=["facility_id", "slot_date", "start_time"]
            )
        )

    created_rows = db.execute(
        select(Slot).where(
            Slot.facility_id == facility.id,
            Slot.id > previous_max_id,
            Slot.slot_date >= payload.start_date,
            Slot.slot_date <= payload.end_date,
        )
    ).scalars().all()
    created_slots = [
        _slot_to_out(slot, facility.price_per_slot_paise) for slot in created_rows
    ]
    skipped = skipped_existing + (len(new_candidates) - len(created_slots))
    return len(created_slots), len(stale_available), skipped, created_slots


def create_manual_slot(
    db: Session,
    owner: User,
    facility_id: int,
    payload: ManualSlotCreate,
) -> SlotOut:
    facility, venue = _get_managed_facility(db=db, owner=owner, facility_id=facility_id)
    if not venue.is_paid_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Venue registration payment is not active",
        )
    if payload.end_time <= payload.start_time:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="end_time must be later than start_time",
        )

    slot = Slot(
        facility_id=facility.id,
        slot_date=payload.slot_date,
        start_time=payload.start_time,
        end_time=payload.end_time,
        status=payload.status,
        custom_price_paise=payload.custom_price_paise,
        block_reason=payload.block_reason,
    )
    db.add(slot)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A slot already exists for this facility, date and start time",
        ) from exc
    db.refresh(slot)
    return _slot_to_out(slot, facility.price_per_slot_paise)


def update_slot_status(
    db: Session,
    owner: User,
    slot_id: int,
    payload: SlotStatusUpdate,
) -> SlotOut:
    staff_service.require_counter_access(db, owner)
    row = db.execute(
        select(Slot, Facility)
        .join(Facility, Slot.facility_id == Facility.id)
        .join(Venue, Facility.venue_id == Venue.id)
        .where(Slot.id == slot_id, staff_service.venue_access_clause(db, owner))
        .with_for_update(of=Slot)
    ).first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Slot not found",
        )

    slot, facility = row
    if slot.status == "booked":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Booked slots cannot be blocked or unblocked",
        )

    slot.status = payload.status
    slot.block_reason = payload.block_reason if payload.status == "blocked" else None
    db.add(slot)
    db.commit()
    db.refresh(slot)
    return _slot_to_out(slot, facility.price_per_slot_paise)


def search_venues(
    db: Session,
    city: str | None,
    lat: float | None,
    lng: float | None,
    radius_km: float = 10.0,
) -> list[VenueSearchOut]:
    if (lat is None) != (lng is None):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="lat and lng must be provided together",
        )

    city_query = city.strip() if city is not None else ""
    has_geo = lat is not None and lng is not None
    stmt = select(Venue).where(Venue.is_paid_active.is_(True))
    if city_query and not has_geo:
        # City-only search must work for venues with null latitude/longitude.
        stmt = stmt.where(Venue.city.ilike(f"%{city_query}%"))
    elif has_geo and not city_query:
        stmt = stmt.where(
            Venue.latitude.is_not(None), Venue.longitude.is_not(None)
        )
    elif city_query and has_geo:
        # City and GPS are alternatives, not cumulative filters.
        stmt = stmt.where(
            or_(
                Venue.city.ilike(f"%{city_query}%"),
                and_(Venue.latitude.is_not(None), Venue.longitude.is_not(None)),
            )
        )
    venues: list[Venue] = list(db.execute(stmt).scalars().all())

    matches: list[tuple[VenueSearchOut, float]] = []
    for venue in venues:
        distance_km: float | None = None
        within_radius = False
        city_matched = bool(city_query) and city_query.lower() in (venue.city or "").lower()
        if has_geo and venue.latitude is not None and venue.longitude is not None:
            distance_km = _haversine_km(lat, lng, venue.latitude, venue.longitude)
            within_radius = distance_km <= radius_km
        if (city_query or has_geo) and not (city_matched or within_radius):
            continue
        result = VenueSearchOut(
            id=venue.id,
            name=venue.name,
            venue_code=venue.venue_code,
            address=venue.address,
            city=venue.city,
            latitude=venue.latitude,
            longitude=venue.longitude,
            distance_km=distance_km,
        )
        matches.append((result, distance_km if distance_km is not None else math.inf))

    matches.sort(key=lambda item: (item[1], item[0].id))
    return [result for result, _ in matches]


def list_facility_slots(
    db: Session,
    facility_id: int,
    slot_date: date | None = None,
    only_available: bool = False,
) -> list[SlotOut]:
    release_expired_reservations(db)
    facility = db.get(Facility, facility_id)
    if facility is None:
        return []

    stmt = select(Slot).where(Slot.facility_id == facility_id)
    if slot_date is not None:
        stmt = stmt.where(Slot.slot_date == slot_date)
    if only_available:
        stmt = stmt.where(Slot.status == "available")
    slots = db.execute(stmt.order_by(Slot.slot_date, Slot.start_time)).scalars().all()
    return [_slot_to_out(slot, facility.price_per_slot_paise) for slot in slots]


def bulk_update_slot_prices(
    db: Session,
    owner: User,
    facility_id: int,
    payload: BulkPriceUpdateRequest,
    apply_to_category: bool = False,
) -> BulkActionOut:
    _validate_date_range(payload.start_date, payload.end_date)
    facility, venue = _get_managed_facility(
        db=db,
        owner=owner,
        facility_id=facility_id,
        lock=not apply_to_category,
    )
    targets = _schedule_targets(db, facility, apply_to_category, lock=apply_to_category)
    actor_name = schedule_actor_name(owner)
    summary = format_rupees(payload.price_paise)
    if payload.start_time is not None and payload.end_time is not None:
        summary += (
            f" • {payload.start_time.strftime('%H:%M')}–{payload.end_time.strftime('%H:%M')}"
        )

    total = 0
    for target in targets:
        stmt = select(Slot).where(
            Slot.facility_id == target.id,
            Slot.slot_date >= payload.start_date,
            Slot.slot_date <= payload.end_date,
            Slot.status == "available",
        )
        if payload.start_time is not None and payload.end_time is not None:
            stmt = stmt.where(
                Slot.start_time >= payload.start_time, Slot.start_time < payload.end_time
            )
        slots = db.execute(stmt.with_for_update()).scalars().all()
        for slot in slots:
            slot.custom_price_paise = payload.price_paise
            db.add(slot)
        total += len(slots)
        record_schedule_log(
            db,
            venue_id=venue.id,
            facility_id=target.id,
            actor_name=actor_name,
            action_type="PRICE_UPDATED",
            date_from=payload.start_date,
            date_to=payload.end_date,
            summary=summary,
        )
    db.commit()
    return BulkActionOut(updated_count=total)


def block_slots_range(
    db: Session,
    owner: User,
    facility_id: int,
    payload: BlockRangeRequest,
    apply_to_category: bool = False,
) -> BulkActionOut:
    _validate_date_range(payload.start_date, payload.end_date)
    facility, venue = _get_managed_facility(
        db=db,
        owner=owner,
        facility_id=facility_id,
        lock=not apply_to_category,
    )
    targets = _schedule_targets(db, facility, apply_to_category, lock=apply_to_category)
    actor_name = schedule_actor_name(owner)

    total = 0
    for target in targets:
        slots = db.execute(
            select(Slot)
            .where(
                Slot.facility_id == target.id,
                Slot.slot_date >= payload.start_date,
                Slot.slot_date <= payload.end_date,
                Slot.status == "available",
            )
            .with_for_update()
        ).scalars().all()
        for slot in slots:
            slot.status = "blocked"
            slot.block_reason = payload.reason
            db.add(slot)
        total += len(slots)
        record_schedule_log(
            db,
            venue_id=venue.id,
            facility_id=target.id,
            actor_name=actor_name,
            action_type="HOLIDAY_BLOCKED",
            date_from=payload.start_date,
            date_to=payload.end_date,
            summary=f"Blocked: {payload.reason}"[:255],
        )
    db.commit()
    return BulkActionOut(updated_count=total)
