from datetime import date, time
from decimal import Decimal
from typing import Literal

from pydantic import AliasChoices, BaseModel, Field, model_validator

MAX_GENERATION_DAYS = 90


class SlotGenerateRequest(BaseModel):
    start_date: date
    end_date: date
    open_time: time
    close_time: time
    # owner.html submits `weekly_off_days`; older clients still send `skip_weekdays`.
    skip_weekdays: list[int] = Field(
        default_factory=list,
        validation_alias=AliasChoices("skip_weekdays", "weekly_off_days"),
    )
    break_start: time | None = None
    break_end: time | None = None
    weekend_price: Decimal | None = Field(default=None, ge=0)
    # Apply the same change to every active unit sharing this facility's category.
    apply_to_category: bool = False

    @model_validator(mode="after")
    def validate_range(self) -> "SlotGenerateRequest":
        span_days = (self.end_date - self.start_date).days
        if span_days < 0:
            raise ValueError("end_date must be on or after start_date")
        if span_days > MAX_GENERATION_DAYS:
            raise ValueError(f"A generation batch cannot span more than {MAX_GENERATION_DAYS} days")
        if self.open_time >= self.close_time:
            raise ValueError("open_time must be earlier than close_time")
        if (self.break_start is None) != (self.break_end is None):
            raise ValueError("break_start and break_end must be provided together")
        if self.break_start is not None and self.break_end is not None:
            if self.break_start >= self.break_end:
                raise ValueError("break_start must be earlier than break_end")
            if self.break_start < self.open_time or self.break_end > self.close_time:
                raise ValueError("break window must be within open_time and close_time")
        if any(day < 0 or day > 6 for day in self.skip_weekdays):
            raise ValueError("skip_weekdays values must be between 0 (Mon) and 6 (Sun)")
        return self


class ManualSlotCreate(BaseModel):
    slot_date: date
    start_time: time
    end_time: time
    status: Literal["available", "blocked"] = "available"
    custom_price_paise: int | None = Field(default=None, ge=0)
    block_reason: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def validate_time_range(self) -> "ManualSlotCreate":
        if self.end_time <= self.start_time:
            raise ValueError("end_time must be later than start_time")
        return self


class SlotStatusUpdate(BaseModel):
    status: Literal["available", "blocked"]
    block_reason: str | None = Field(default=None, max_length=200)


class SlotOut(BaseModel):
    id: int
    facility_id: int
    slot_date: date
    start_time: time
    end_time: time
    status: str
    effective_price_paise: int
    block_reason: str | None
    is_passed: bool = False


class SlotGenerateOut(BaseModel):
    created_count: int
    deleted_count: int
    # Explicit summary keys used by the owner UI: newly inserted vs. skipped
    # (already existing/booked) slot positions. Kept alongside the legacy keys.
    created: int = 0
    skipped: int = 0
    slots: list[SlotOut]


class VenueSearchOut(BaseModel):
    id: int
    name: str
    venue_code: str
    address: str
    city: str
    latitude: float | None
    longitude: float | None
    distance_km: float | None


class BulkPriceUpdateRequest(BaseModel):
    start_date: date
    end_date: date
    start_time: time | None = None
    end_time: time | None = None
    price_paise: int = Field(ge=0)
    apply_to_category: bool = False

    @model_validator(mode="after")
    def validate_range(self) -> "BulkPriceUpdateRequest":
        if self.end_date < self.start_date:
            raise ValueError("end_date must be on or after start_date")
        if (self.start_time is None) != (self.end_time is None):
            raise ValueError("start_time and end_time must be provided together")
        if self.start_time is not None and self.end_time is not None and self.start_time >= self.end_time:
            raise ValueError("start_time must be earlier than end_time")
        return self


class BlockRangeRequest(BaseModel):
    start_date: date
    end_date: date
    reason: str = Field(min_length=1, max_length=200)
    apply_to_category: bool = False

    @model_validator(mode="after")
    def validate_range(self) -> "BlockRangeRequest":
        if self.end_date < self.start_date:
            raise ValueError("end_date must be on or after start_date")
        return self


class BulkActionOut(BaseModel):
    updated_count: int
