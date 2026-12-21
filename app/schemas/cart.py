from __future__ import annotations

from datetime import date, datetime, time
from datetime import date as date_type

from pydantic import BaseModel, Field

from app.schemas.booking import BookingOut
from app.schemas.payment import PublicPaymentOptionsOut


class AvailabilitySlotOut(BaseModel):
    slot_id: int
    start_time: time
    end_time: time
    available: bool
    price_paise: int
    status: str = "available"


class AvailabilityFacilityOut(BaseModel):
    id: int
    name: str
    category: str | None = None
    slot_duration_minutes: int = 60
    booking_mode: str = "BOTH"
    duration_prices_json: str | None = None
    allow_duration_extend: bool = True
    extension_step_minutes: int | None = None
    slots: list[AvailabilitySlotOut]


class AvailabilityCategoryOut(BaseModel):
    name: str
    facilities: list[AvailabilityFacilityOut]


class AvailabilityGridOut(BaseModel):
    venue_code: str
    venue_name: str
    slot_date: date
    categories: list[AvailabilityCategoryOut]


class NextAvailableDateOut(BaseModel):
    venue_code: str
    category: str | None = None
    date: date_type | None = None


class CartItemIn(BaseModel):
    facility_id: int
    booking_date: date
    start_time: time
    duration_minutes: int = Field(default=60, ge=15, le=1440)


class CartHoldCreate(BaseModel):
    venue_slug: str = Field(min_length=1, max_length=20)
    customer_phone: str | None = Field(default=None, max_length=20)
    items: list[CartItemIn] = Field(min_length=1, max_length=50)


class CartHoldRelease(BaseModel):
    # One extended hold can own dozens of covered rows (24h at 15-min slots is
    # 96 ids), so the release cap must not be smaller than a cart's own holds.
    slot_ids: list[int] = Field(default_factory=list, max_length=5000)
    venue_slug: str | None = Field(default=None, max_length=20)


class CartHoldItemOut(BaseModel):
    hold_code: str
    slot_id: int
    slot_ids: list[int] = Field(default_factory=list)
    facility_id: int
    facility_name: str
    category: str | None = None
    booking_date: date
    start_time: time
    end_time: time
    duration_minutes: int = 60
    price_paise: int = 0
    expires_at: datetime


class CartHoldListOut(BaseModel):
    holds: list[CartHoldItemOut]
    expires_in_seconds: int = 300


class CartBookingCreate(BaseModel):
    venue_slug: str = Field(min_length=1, max_length=20)
    customer_name: str = Field(min_length=1, max_length=100)
    customer_phone: str = Field(min_length=1, max_length=20)
    items: list[CartItemIn] = Field(min_length=1, max_length=50)
    booking_source: str = "web"
    payment_method: str | None = None
    # Signed WhatsApp link token; burned on the first successful booking.
    wa_token: str | None = Field(default=None, max_length=4096)


class CartBookingOut(PublicPaymentOptionsOut):
    cart_group_code: str
    bookings: list[BookingOut]
    total_paise: int
    gateway_order_id: str | None = None
    payment_method: str
    payment_status: str
    ticket_url: str


class TicketItemOut(BaseModel):
    booking_code: str
    facility_id: int
    facility_name: str
    slot_date: date
    start_time: time
    end_time: time
    amount_paise: int
