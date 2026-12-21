"""Shared pricing and slot-interval rules for customer bookings.

Every customer-facing price (availability grid, cart hold, checkout and booking
creation) must come from :func:`resolve_interval_price`.  The default is a sum
of the underlying slot rows; a configured duration tier replaces that sum with
one fixed price for the whole requested duration.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.slot import Slot
from app.models.venue import Facility


@dataclass(frozen=True)
class ResolvedPrice:
    amount_paise: int
    end_time: time
    covered_slots: tuple[Slot, ...]
    slot_amounts: tuple[int, ...]
    tier_applied: bool


def parse_duration_prices(value: Any) -> dict[int, int] | None:
    """Normalize a duration-tier map (JSON text or dict) into paise by minutes."""
    if value is None:
        return None
    if isinstance(value, str):
        if not value.strip():
            return None
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("duration prices must be a JSON object") from exc
    else:
        decoded = value
    if not isinstance(decoded, dict):
        raise ValueError("duration prices must be an object")
    cleaned: dict[int, int] = {}
    for key, paise in decoded.items():
        try:
            minutes = int(key)
            amount = int(paise)
        except (TypeError, ValueError) as exc:
            raise ValueError("duration prices must use minute and paise integers") from exc
        if minutes < 15 or minutes > 1440:
            raise ValueError("duration prices must use minutes between 15 and 1440")
        if amount < 0:
            raise ValueError("duration prices cannot be negative")
        cleaned[minutes] = amount
    return cleaned or None


def format_duration_prices(prices: dict[int, int] | None) -> str | None:
    if not prices:
        return None
    return json.dumps(dict(sorted(prices.items())), separators=(",", ":"))


def duration_price_paise(facility: Facility, duration_minutes: int) -> int | None:
    prices = parse_duration_prices(getattr(facility, "duration_prices_json", None))
    if not prices:
        return None
    return prices.get(int(duration_minutes))


def effective_slot_price_paise(facility: Facility, slot: Slot, slot_date: date) -> int:
    """One stored slot's effective paise, including custom and weekend prices."""
    if not facility.is_paid_booking:
        return 0
    if slot.custom_price_paise is not None:
        return max(0, int(slot.custom_price_paise))
    if slot_date.weekday() >= 5 and facility.weekend_price is not None:
        return max(0, int(facility.weekend_price))
    return max(0, int(facility.price_per_slot_paise or 0))


def base_facility_price_paise(facility: Facility, slot_date: date) -> int:
    if not facility.is_paid_booking:
        return 0
    if slot_date.weekday() >= 5 and facility.weekend_price is not None:
        return max(0, int(facility.weekend_price))
    return max(0, int(facility.price_per_slot_paise or 0))


def _time_minutes(value: time) -> int:
    return int(value.hour) * 60 + int(value.minute) + (1 if int(value.second) > 0 else 0)


def interval_end_time(start_time: time, duration_minutes: int) -> time:
    total = _time_minutes(start_time) + max(1, int(duration_minutes))
    if total >= 1440:
        return time(23, 59, 59)
    return time(total // 60, total % 60)


def covered_slots_from_rows(
    rows: list[Slot], start_time: time, duration_minutes: int
) -> tuple[Slot, ...]:
    """Pick the stored rows that overlap the requested interval."""
    end_time = interval_end_time(start_time, duration_minutes)
    covered = [
        row
        for row in rows
        if row.start_time < end_time and row.end_time > start_time
    ]
    covered.sort(key=lambda row: (row.start_time, row.id))
    return tuple(covered)


def has_contiguous_coverage(
    start_time: time, duration_minutes: int, rows: tuple[Slot, ...]
) -> bool:
    if not rows:
        return False
    cursor = _time_minutes(start_time)
    target = cursor + max(1, int(duration_minutes))
    for index, row in enumerate(rows):
        row_start = _time_minutes(row.start_time)
        row_end = _time_minutes(row.end_time)
        if row_end <= row_start:
            row_end += 1440
        if index == 0:
            # The first stored row may begin before the requested start; it
            # only has to cover it (e.g. a 17:30 start inside 17:00-18:00).
            if not (row_start <= cursor < row_end):
                return False
        elif row_start != cursor:
            return False
        cursor = row_end
        if cursor >= target:
            return True
    return cursor >= target


def select_covered_slots(
    db: Session,
    facility_id: int,
    slot_date: date,
    start_time: time,
    duration_minutes: int,
    *,
    for_update: bool = False,
) -> tuple[Slot, ...]:
    end_time = interval_end_time(start_time, duration_minutes)
    stmt = (
        select(Slot)
        .where(
            Slot.facility_id == facility_id,
            Slot.slot_date == slot_date,
            # Any row overlapping [start_time, end_time), not only rows whose
            # start falls inside it: a 17:30 start is covered by 17:00-18:00.
            Slot.start_time < end_time,
            Slot.end_time > start_time,
        )
        .order_by(Slot.start_time, Slot.id)
    )
    if for_update:
        stmt = stmt.with_for_update()
    return tuple(db.execute(stmt).scalars().all())


def _slot_length_minutes(slot: Slot) -> int:
    start = _time_minutes(slot.start_time)
    end = _time_minutes(slot.end_time)
    if end <= start:
        end += 1440
    return max(1, end - start)


def _prorated_slot_amount(slot: Slot, amount_paise: int, start: int, end: int) -> int:
    """Charge only the share of a slot that the requested interval covers.

    Prorated amounts are rounded to whole rupees (nearest rupee) so cart,
    confirmation, owner desk, and passes show clean integer amounts.
    """
    slot_start = _time_minutes(slot.start_time)
    slot_end = slot_start + _slot_length_minutes(slot)
    overlap = max(0, min(end, slot_end) - max(start, slot_start))
    length = _slot_length_minutes(slot)
    raw_paise = max(0, int(amount_paise)) * overlap / max(1, length)
    return int(round(raw_paise / 100.0)) * 100


def resolve_interval_price(
    facility: Facility,
    slot_date: date,
    start_time: time,
    duration_minutes: int,
    slots: tuple[Slot, ...],
) -> ResolvedPrice:
    """Resolve one booking interval with the exact production pricing rules."""
    if not has_contiguous_coverage(start_time, duration_minutes, slots):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Selected duration is not available as consecutive slots",
        )
    end_time = interval_end_time(start_time, duration_minutes)
    tier_price = duration_price_paise(facility, duration_minutes)
    tier_applied = tier_price is not None
    if tier_applied:
        total_paise = int(round(max(0, int(tier_price or 0)) / 100.0)) * 100
        base = total_paise // len(slots)
        remainder = total_paise % len(slots)
        slot_amounts_list = [
            base + (1 if index < remainder else 0) for index in range(len(slots))
        ]
        # Keep per-slot shares on whole-rupee boundaries when possible.
        slot_amounts_list = [int(round(v / 100.0)) * 100 for v in slot_amounts_list]
        drift = total_paise - sum(slot_amounts_list)
        if slot_amounts_list:
            slot_amounts_list[-1] += drift
    else:
        start = _time_minutes(start_time)
        end = start + max(1, int(duration_minutes))
        slot_amounts_list = [
            _prorated_slot_amount(
                slot,
                effective_slot_price_paise(facility, slot, slot_date),
                start,
                end,
            )
            for slot in slots
        ]
    if not facility.is_paid_booking:
        slot_amounts_list = [0 for _ in slot_amounts_list]
    return ResolvedPrice(
        amount_paise=sum(slot_amounts_list),
        end_time=end_time,
        covered_slots=slots,
        slot_amounts=tuple(slot_amounts_list),
        tier_applied=tier_applied,
    )


def slot_is_open(slot: Slot, now: datetime | None = None) -> bool:
    """A slot is open when available or when an old timed reservation expired."""
    status = str(slot.status or "").strip().lower()
    if status == "available":
        return True
    if slot.reserved_until is None:
        return False
    current = now or datetime.now(timezone.utc)
    reserved_until = slot.reserved_until
    if reserved_until.tzinfo is None:
        reserved_until = reserved_until.replace(tzinfo=timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return reserved_until <= current
