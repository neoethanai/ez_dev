from __future__ import annotations

from datetime import date, time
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
