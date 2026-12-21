from datetime import date, datetime, time

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Index, Integer, String, Time, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.user import utc_now


class Booking(Base):
    __tablename__ = "bookings"
    __table_args__ = (
        Index("ix_bookings_user_slot_date_time", "user_id", "slot_date", "start_time"),
        Index("ix_bookings_venue_slot_date_status", "venue_id", "slot_date", "status"),
        Index("ix_bookings_open_game_slot_date", "is_open_game", "slot_date"),
        # A slot may be re-booked after its previous booking was cancelled, so
        # uniqueness only applies while a booking still holds the slot. Both
        # dialects need the predicate: PostgreSQL via ``postgresql_where`` and
        # SQLite via ``sqlite_where`` (a full unique index breaks re-holds).
        Index(
            "uq_bookings_active_slot",
            "slot_id",
            unique=True,
            postgresql_where=text(
                "upper(status) NOT IN ('CANCELLED', 'NO_SHOW', 'EXPIRED')"
            ),
            sqlite_where=text(
                "upper(status) NOT IN ('CANCELLED', 'NO_SHOW', 'EXPIRED')"
            ),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    booking_code: Mapped[str] = mapped_column(String(20), unique=True, index=True, nullable=False)
    # Shared code for a multi-unit, multi-slot cart paid with one ENTRY PASS.
    cart_group_code: Mapped[str | None] = mapped_column(String(24), index=True, nullable=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    slot_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("slots.id"), index=True, nullable=False
    )
    # Requested interval length; covers this row plus its grouped follow-on slots.
    duration_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    facility_id: Mapped[int] = mapped_column(Integer, ForeignKey("facilities.id"), index=True, nullable=False)
    venue_id: Mapped[int] = mapped_column(Integer, ForeignKey("venues.id"), index=True, nullable=False)
    slot_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    start_time: Mapped[time | None] = mapped_column(Time, nullable=True)
    customer_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    customer_phone: Mapped[str | None] = mapped_column(String(20), nullable=True)
    booking_source: Mapped[str] = mapped_column(
        String(20), default="WEB", server_default="WEB", nullable=False
    )
    amount_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), index=True, default="pending_payment", nullable=False)
    payment_method: Mapped[str] = mapped_column(
        String(20), default="ONLINE", server_default="ONLINE", nullable=False
    )
    payment_status: Mapped[str] = mapped_column(
        String(20), default="PAID", server_default="PAID", nullable=False
    )
    payment_transaction_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payment_transactions.id"), nullable=True
    )
    # Day-1 direct UPI: optional customer reference and the time they claimed payment.
    upi_utr: Mapped[str | None] = mapped_column(String(12), nullable=True)
    payment_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    confirmation_sent_via: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # Whether the WhatsApp ENTRY PASS has already been sent for this booking (or
    # its shared cart group), so a confirmed booking never double-sends.
    wa_pass_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Whether the owner confirmation WhatsApp alert has been sent for this
    # booking (or its shared cart group), so a confirmed booking never double-sends.
    owner_alert_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Whether the automated pre-booking WhatsApp reminder has been sent, so each
    # confirmed booking receives at most one reminder.
    reminder_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_open_game: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False, index=True
    )
    players_needed: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    skill_level: Mapped[str | None] = mapped_column(String(20), nullable=True)
    checked_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancellation_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    cancelled_by: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # Refund tracking / reconciliation (idempotent via ensure_schema ADD COLUMN IF NOT EXISTS).
    customer_refund_upi: Mapped[str | None] = mapped_column(String(100), nullable=True)
    refund_reference: Mapped[str | None] = mapped_column(String(100), nullable=True)
    refunded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    refund_escalated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    refund_escalation_note: Mapped[str | None] = mapped_column(String(300), nullable=True)
    # Owner-staff scheduled follow-up date (YYYY-MM-DD); cleared when the
    # follow-up is dismissed. Due when <= today (IST).
    followup_date: Mapped[str | None] = mapped_column(String(10), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class BookingParticipant(Base):
    """A player who joined (or left) a booker's open game."""

    __tablename__ = "booking_participants"
    __table_args__ = (
        Index("ix_booking_participants_booking_status", "booking_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    booking_id: Mapped[int] = mapped_column(Integer, ForeignKey("bookings.id"), index=True, nullable=False)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    player_name: Mapped[str] = mapped_column(String(100), nullable=False)
    player_phone: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(
        # CANCELLED_BY_HOST is longer than the old 10-char limit.
        String(20), default="JOINED", server_default="JOINED", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class RefundDispute(Base):
    """A refund owed to a customer, plus any dispute raised about it."""

    __tablename__ = "refund_disputes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    booking_id: Mapped[int] = mapped_column(Integer, ForeignKey("bookings.id"), index=True, nullable=False)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    venue_id: Mapped[int] = mapped_column(Integer, ForeignKey("venues.id"), index=True, nullable=False)
    amount_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), default="PENDING", server_default="PENDING", nullable=False, index=True
    )
    reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    resolution_note: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
