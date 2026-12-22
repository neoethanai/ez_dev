import math
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from fastapi import HTTPException, status
from pydantic.fields import FieldInfo
from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.booking import Booking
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
from app.services import booking_pricing_service, staff_service
from app.services.booking_service import group_booked_window, release_expired_reservations
from app.services.pricing_service import format_rupees
from app.services.venue_service import record_schedule_log, schedule_actor_name

EARTH_RADIUS_KM = 6371.0
IST_TIMEZONE = ZoneInfo("Asia/Kolkata")
WEEKDAY_ABBR: tuple[str, ...] = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_INACTIVE_BOOKING_STATUSES: tuple[str, ...] = ("CANCELLED", "NO_SHOW", "EXPIRED")


def _ensure_slot_matrix_booking_fields() -> None:
    """Expose resolved booking bindings on the shared slot API payload.

    The owner matrix and daily list read the same slot endpoint used by the
    booking flow. Optional fields stay on the shared response model so no
    route signature or database schema has to change for the matrix resolver.
    """
    matrix_fields: dict[str, FieldInfo] = {
        "booking_id": FieldInfo(annotation=int | None, default=None),
        "booking_code": FieldInfo(annotation=str | None, default=None),
        "customer_name": FieldInfo(annotation=str | None, default=None),
        "payment_status": FieldInfo(annotation=str | None, default=None),
        "booking_status": FieldInfo(annotation=str | None, default=None),
        "booking_start_time": FieldInfo(annotation=time | None, default=None),
        "booking_end_time": FieldInfo(annotation=time | None, default=None),
        "booking_source": FieldInfo(annotation=str | None, default=None),
        "booking_payment_method": FieldInfo(annotation=str | None, default=None),
        "booking_amount_paise": FieldInfo(annotation=int | None, default=None),
        # Canonical group details so every cell covered by one extended booking
        # renders the same modal (unit, phone, full window, combined amount).
        "unit_name": FieldInfo(annotation=str | None, default=None),
        "booking_phone": FieldInfo(annotation=str | None, default=None),
        "booking_group_code": FieldInfo(annotation=str | None, default=None),
        "group_total_paise": FieldInfo(annotation=int | None, default=None),
        "group_booking_ids": FieldInfo(annotation=list[int] | None, default=None),
        "group_slot_count": FieldInfo(annotation=int | None, default=None),
    }
    for name, field in matrix_fields.items():
        if name not in SlotOut.model_fields:
            SlotOut.model_fields[name] = field
    SlotOut.model_rebuild(force=True)


_ensure_slot_matrix_booking_fields()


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


def _slot_to_out(slot: Slot, facility: Facility) -> SlotOut:
    effective_price = booking_pricing_service.effective_slot_price_paise(
        facility, slot, slot.slot_date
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


def _slot_minutes(value: time) -> int:
    return int(value.hour) * 60 + int(value.minute)


def _slot_duration_minutes(slot: Slot) -> int:
    start = datetime.combine(slot.slot_date, slot.start_time)
    end = datetime.combine(slot.slot_date, slot.end_time)
    if end <= start:
        end += timedelta(days=1)
    return int((end - start).total_seconds() // 60)


def _slot_matches_duration_grid(
    slot: Slot, *, duration_minutes: int, grid_origin: time
) -> bool:
    """True when slot length and start align to the facility duration grid."""
    if duration_minutes <= 0:
        return False
    if _slot_duration_minutes(slot) != duration_minutes:
        return False
    delta = _slot_minutes(slot.start_time) - _slot_minutes(grid_origin)
    return delta % duration_minutes == 0


def _slot_has_booking(db: Session, slot_ids: set[int]) -> set[int]:
    """Slot ids referenced by any booking row, including cancelled ones.

    bookings.slot_id has a non-nullable FK to slots.id, so a slot with any
    booking history can never be deleted — pruning it raises IntegrityError
    and turns a routine duration save into a 500.
    """
    if not slot_ids:
        return set()
    rows = db.execute(
        select(Booking.slot_id).where(Booking.slot_id.in_(slot_ids)).distinct()
    ).scalars().all()
    return {int(value) for value in rows}


def _slot_overlaps(
    slot_date: date,
    start_time: time,
    end_time: time,
    existing_rows: list[Slot],
) -> bool:
    """True when a candidate overlaps any existing slot on the same date."""
    for row in existing_rows:
        if row.slot_date != slot_date:
            continue
        if start_time < row.end_time and end_time > row.start_time:
            return True
    return False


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
    *,
    closed_windows: list[tuple[time, time]] | None = None,
    grid_origin: time | None = None,
) -> tuple[int, int, int, list[SlotOut]]:
    """Generate slots for one unit; caller owns the transaction and audit log.

    Returns ``(created, deleted, skipped, slots)``. Existing/overlapping rows are
    never duplicated. Only ``available`` rows with no booking history may be
    pruned when they no longer fit the requested window/rules or the facility's
    current duration grid (generic for any old->new duration transition).
    ``closed_windows`` lists intra-day gaps
    (for example a break) where no new slot may be created. ``grid_origin``
    overrides the alignment anchor (defaults to ``payload.open_time``).
    """
    duration_minutes = facility.slot_duration_minutes
    alignment_origin = grid_origin or payload.open_time
    if duration_minutes <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Facility slot duration must be positive",
        )

    existing_rows = db.execute(
        select(Slot)
        .where(
            Slot.facility_id == facility.id,
            Slot.slot_date >= payload.start_date,
            Slot.slot_date <= payload.end_date,
        )
        .with_for_update()
    ).scalars().all()

    booked_ids = _slot_has_booking(db, {int(slot.id) for slot in existing_rows})
    preserved_rows: list[Slot] = []
    prunable_available: list[Slot] = []
    for slot in existing_rows:
        slot_status = str(slot.status or "").strip().lower()
        has_booking = int(slot.id) in booked_ids
        if slot_status != "available" or has_booking:
            # Never delete/mutate booked, held, blocked, or booking-referenced rows.
            preserved_rows.append(slot)
            continue
        prunable_available.append(slot)

    def _outside_operating_window(slot: Slot) -> bool:
        return slot.start_time < payload.open_time or slot.end_time > payload.close_time

    stale_available: list[Slot] = []
    kept_available: list[Slot] = []
    for slot in prunable_available:
        if (
            _slot_in_closed_window(slot, payload)
            or _outside_operating_window(slot)
            or not _slot_matches_duration_grid(
                slot,
                duration_minutes=duration_minutes,
                grid_origin=alignment_origin,
            )
        ):
            stale_available.append(slot)
        else:
            kept_available.append(slot)

    # Never prune an available row that overlaps a preserved active interval.
    overlap_safe_stale: list[Slot] = []
    for slot in stale_available:
        if _slot_overlaps(slot.slot_date, slot.start_time, slot.end_time, preserved_rows):
            kept_available.append(slot)
        else:
            overlap_safe_stale.append(slot)

    existing_keys: set[tuple[date, time]] = {
        (slot.slot_date, slot.start_time) for slot in [*preserved_rows, *kept_available]
    }
    blocked_intervals: list[Slot] = [*preserved_rows, *kept_available]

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
            day_closed_windows = [
                (
                    datetime.combine(current_date, gap_start),
                    datetime.combine(current_date, gap_end),
                )
                for gap_start, gap_end in (closed_windows or ())
            ]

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
                overlaps_closed = any(
                    slot_start_dt < gap_end and slot_end_dt > gap_start
                    for gap_start, gap_end in day_closed_windows
                )
                if not overlaps_break and not overlaps_closed:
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

    new_candidates: list[tuple[date, time, time, int | None]] = []
    skipped_existing = 0
    for candidate in candidates:
        slot_date, start_time, end_time, _custom_price = candidate
        if (slot_date, start_time) in existing_keys or _slot_overlaps(
            slot_date, start_time, end_time, blocked_intervals
        ):
            skipped_existing += 1
            continue
        new_candidates.append(candidate)

    for slot in overlap_safe_stale:
        db.delete(slot)
    if overlap_safe_stale:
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
    created_slots = [_slot_to_out(slot, facility) for slot in created_rows]
    skipped = skipped_existing + (len(new_candidates) - len(created_slots))
    return len(created_slots), len(overlap_safe_stale), skipped, created_slots


def regrid_facility_slots(db: Session, facility: Facility) -> int:
    """Rebuild a unit's future schedule on its current duration grid.

    Called when the unit duration changes so the schedule API stops returning
    rows from the previous grid. Each day keeps its existing operating window
    and intra-day gaps (breaks); booked/held/blocked rows and free rows
    overlapping them are preserved. Returns the number of pruned rows. The
    caller owns the transaction.
    """
    today = datetime.now(IST_TIMEZONE).date()
    rows = db.execute(
        select(Slot)
        .where(Slot.facility_id == facility.id, Slot.slot_date >= today)
        .order_by(Slot.slot_date, Slot.start_time, Slot.id)
        .with_for_update()
    ).scalars().all()
    rows_by_day: dict[date, list[Slot]] = {}
    for row in rows:
        rows_by_day.setdefault(row.slot_date, []).append(row)

    deleted_count = 0
    for day, day_rows in sorted(rows_by_day.items()):
        ordered = sorted(day_rows, key=lambda row: (row.start_time, row.end_time))
        open_time = ordered[0].start_time
        close_time = max(row.end_time for row in ordered)
        if open_time >= close_time:
            continue
        gaps: list[tuple[time, time]] = []
        covered_until = ordered[0].end_time
        for row in ordered[1:]:
            if row.start_time > covered_until:
                gaps.append((covered_until, row.start_time))
            if row.end_time > covered_until:
                covered_until = row.end_time
        matching_starts = [
            row.start_time
            for row in ordered
            if _slot_duration_minutes(row) == facility.slot_duration_minutes
        ]
        grid_origin = min(matching_starts) if matching_starts else open_time
        try:
            payload = SlotGenerateRequest(
                start_date=day,
                end_date=day,
                open_time=open_time,
                close_time=close_time,
            )
            _, deleted, _, _ = _generate_slots_for_facility(
                db,
                facility,
                payload,
                closed_windows=gaps,
                grid_origin=grid_origin,
            )
        except (HTTPException, ValueError):
            # Skip a degenerate/corrupt day instead of failing the whole save.
            continue
        deleted_count += deleted
    return deleted_count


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
    return _slot_to_out(slot, facility)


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
    return _slot_to_out(slot, facility)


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


def _time_to_minutes(value: time) -> int:
    return int(value.hour) * 60 + int(value.minute) + (1 if int(value.second) > 0 else 0)


def _booking_interval(booking: Booking, slot: Slot) -> tuple[time, time]:
    """Return the full requested window, not the underlying slot-grid row."""
    start = booking.start_time or slot.start_time
    duration_minutes = int(getattr(booking, "duration_minutes", 0) or 0)
    end = (
        booking_pricing_service.interval_end_time(start, duration_minutes)
        if duration_minutes > 0
        else slot.end_time
    )
    return start, end


def _booking_covers_slot(booking: Booking, slot: Slot) -> bool:
    booking_date = booking.slot_date or slot.slot_date
    if booking_date != slot.slot_date:
        return False
    start, end = _booking_interval(booking, slot)
    start_minute = _time_to_minutes(start)
    end_minute = _time_to_minutes(end)
    if end_minute <= start_minute:
        end_minute += 24 * 60
    return start_minute < _time_to_minutes(slot.end_time) and end_minute > _time_to_minutes(
        slot.start_time
    )


def _active_booking_candidates(
    db: Session, facility_id: int, slot_date: date | None
) -> list[Booking]:
    """All live booking rows that could cover the requested day's slots."""
    stmt = select(Booking).where(
        Booking.facility_id == facility_id,
        func.upper(func.coalesce(Booking.status, "")).notin_(_INACTIVE_BOOKING_STATUSES),
    )
    if slot_date is not None:
        stmt = stmt.where(
            or_(Booking.slot_date == slot_date, Booking.slot_date.is_(None))
        )
    return list(db.execute(stmt).scalars().all())


def _resolve_slot_booking(slot: Slot, candidates: list[Booking]) -> Booking | None:
    """Find the booking row whose requested window covers this slot row."""
    direct = [
        booking
        for booking in candidates
        if booking.slot_id == slot.id
        and (booking.slot_date or slot.slot_date) == slot.slot_date
        and _booking_covers_slot(booking, slot)
    ]
    if direct:
        return max(direct, key=lambda booking: int(booking.id))
    covering = [booking for booking in candidates if _booking_covers_slot(booking, slot)]
    if not covering:
        return None
    # Latest covering start wins for secondary slots on legacy rows without a
    # booking of their own; id keeps the choice deterministic.
    return max(
        covering,
        key=lambda booking: (booking.start_time or time.min, int(booking.id)),
    )


def _booking_group_rows(booking: Booking, candidates: list[Booking]) -> list[Booking]:
    """Rows that form one extended booking (same cart group, unit and day)."""
    group_code = str(getattr(booking, "cart_group_code", "") or "").strip().upper()
    if not group_code:
        return [booking]
    group_rows = [
        row
        for row in candidates
        if str(getattr(row, "cart_group_code", "") or "").strip().upper() == group_code
        and row.facility_id == booking.facility_id
        and (row.slot_date or booking.slot_date) == booking.slot_date
    ]
    return group_rows or [booking]


def _group_representative(booking: Booking, candidates: list[Booking]) -> Booking:
    """Use the earliest row's pass code for every slot of one extended booking."""
    group_rows = _booking_group_rows(booking, candidates)
    return min(
        group_rows,
        key=lambda row: (row.start_time or time.min, int(row.id)),
    )


def _canonical_payment_status(group_rows: list[Booking], fallback: str | None) -> str | None:
    """One payment badge for the whole group, identical on every covered cell."""
    statuses = {
        str(row.payment_status or "").strip().upper() for row in group_rows
    }
    if all(
        str(row.payment_method or "").strip().upper() == "FREE"
        or str(row.payment_status or "").strip().upper() == "PAID"
        for row in group_rows
    ):
        return "PAID"
    if "" in statuses or "PENDING" in statuses:
        return "PENDING"
    return fallback or (group_rows[0].payment_status if group_rows else None)


def _attach_matrix_booking(
    slot: Slot,
    out: SlotOut,
    booking: Booking,
    candidates: list[Booking],
    facility: Facility,
) -> None:
    group_rows = _booking_group_rows(booking, candidates)
    representative = _group_representative(booking, candidates)
    start, end = group_booked_window(group_rows)
    if start is None or end is None:
        start, end = _booking_interval(representative, slot)
    group_total = sum(int(row.amount_paise or 0) for row in group_rows)
    group_ids = sorted({int(row.id) for row in group_rows})
    out.booking_id = int(booking.id)
    out.booking_code = str(representative.booking_code or booking.booking_code or "")
    out.customer_name = representative.customer_name or booking.customer_name
    out.payment_status = _canonical_payment_status(
        group_rows, representative.payment_status or booking.payment_status
    )
    out.booking_status = representative.status or booking.status
    out.booking_start_time = start
    out.booking_end_time = end
    out.booking_source = representative.booking_source or booking.booking_source
    out.booking_payment_method = representative.payment_method or booking.payment_method
    out.booking_amount_paise = group_total
    out.unit_name = facility.name
    out.booking_phone = representative.customer_phone or booking.customer_phone
    out.booking_group_code = (
        str(representative.cart_group_code or booking.cart_group_code or "").strip().upper()
        or None
    )
    out.group_total_paise = group_total
    out.group_booking_ids = group_ids
    out.group_slot_count = len(group_ids)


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
        # Status alone is not enough: never offer a row covered by an active
        # booking/hold interval.
        stmt = stmt.where(
            Slot.status == "available",
            ~exists(
                select(Booking.id).where(
                    Booking.slot_id == Slot.id,
                    func.upper(func.coalesce(Booking.status, "")).notin_(
                        _INACTIVE_BOOKING_STATUSES
                    ),
                )
            ),
        )
    slots = db.execute(stmt.order_by(Slot.slot_date, Slot.start_time)).scalars().all()
    candidates = (
        []
        if only_available
        else _active_booking_candidates(db, facility_id, slot_date)
    )
    results: list[SlotOut] = []
    for slot in slots:
        out = _slot_to_out(slot, facility)
        if not only_available:
            booking = _resolve_slot_booking(slot, candidates)
            if booking is not None:
                _attach_matrix_booking(slot, out, booking, candidates, facility)
        results.append(out)
    return results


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
