import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, select
from sqlalchemy.orm import Session

import app.core.database as database
import app.models  # noqa: F401
from app.core.config import uploads_root
from app.models.slot import Slot
from app.models.user import User
from app.models.venue import Facility, Venue
from app.routers.admin import router as admin_router
from app.routers.auth import router as auth_router
from app.routers.bookings import router as bookings_router
from app.routers.invoices import router as invoices_router
from app.routers.owner import router as owner_router
from app.routers.public import router as public_router
from app.routers.slots import router as slots_router
from app.routers.venues import api_v1_router as venues_api_v1_router
from app.routers.venues import router as venues_router
from app.routers.webhooks import router as webhooks_router
from app.schemas.slot import SlotGenerateRequest
from app.services import (
    admin_service,
    auth_service,
    booking_service,
    pricing_service,
    reminder_service,
    slot_service,
    subscription_service,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
UPLOADS_DIR = uploads_root()
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

# Portals and tickets must never be served from a disk/bfcache snapshot after logout.
NO_STORE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
}


def no_store_html(path: Path) -> FileResponse:
    """Serve a private HTML document with no-store response headers."""
    return FileResponse(path, media_type="text/html", headers=dict(NO_STORE_HEADERS))


logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
_LAST_AUTO_EXTEND: datetime | None = None


def _auto_extend_venue_slots(db: Session) -> None:
    """Top up future slots for active facilities using their latest template."""
    today = datetime.now(IST).date()
    venues = db.execute(
        select(Venue).where(Venue.auto_extend_days > 0, Venue.is_paid_active.is_(True))
    ).scalars().all()
    for venue in venues:
        horizon = today + timedelta(days=venue.auto_extend_days)
        owner = db.get(User, venue.owner_id)
        if owner is None:
            continue
        facilities = db.execute(
            select(Facility).where(
                Facility.venue_id == venue.id, Facility.is_active.is_(True)
            )
        ).scalars().all()
        for facility in facilities:
            latest_date = db.execute(
                select(func.max(Slot.slot_date)).where(
                    Slot.facility_id == facility.id,
                    func.lower(Slot.status) == "available",
                )
            ).scalar()
            if latest_date is None:
                continue
            coverage_end = db.execute(
                select(func.max(Slot.slot_date)).where(Slot.facility_id == facility.id)
            ).scalar()
            if coverage_end is not None and coverage_end >= horizon:
                continue
            open_time, close_time = db.execute(
                select(func.min(Slot.start_time), func.max(Slot.end_time)).where(
                    Slot.facility_id == facility.id,
                    Slot.slot_date == latest_date,
                    func.lower(Slot.status) != "blocked",
                )
            ).one()
            if open_time is None or close_time is None:
                continue
            start_date = max(today, (coverage_end or today) + timedelta(days=1))
            if start_date > horizon:
                continue
            try:
                slot_service.generate_slots(
                    db,
                    owner,
                    facility.id,
                    SlotGenerateRequest(
                        start_date=start_date,
                        end_date=horizon,
                        open_time=open_time,
                        close_time=close_time,
                    ),
                )
            except Exception:
                logger.exception("Auto-extend failed for facility %s", facility.id)
                db.rollback()


def _run_auto_extend_cycle() -> None:
    """Run the slot top-up at most once per hour."""
    global _LAST_AUTO_EXTEND
    now = datetime.now(IST)
    if _LAST_AUTO_EXTEND is not None and now - _LAST_AUTO_EXTEND < timedelta(hours=1):
        return
    with database.SessionLocal() as db:
        _auto_extend_venue_slots(db)
    _LAST_AUTO_EXTEND = now


def _run_reminder_cycle() -> None:
    """Run one reminder sweep inside its own DB session."""
    with database.SessionLocal() as db:
        reminder_service.process_upcoming_reminders(db)
        # T-10d / T-3d / T-1d Utility renewal reminders, once per billing cycle.
        subscription_service.process_subscription_reminders(db)
        # AutoPay on-demand renewal debits at expiry, with a 3-day grace retry.
        subscription_service.process_subscription_autopay_renewals(db)


async def _reminder_loop() -> None:
    """Safely sweep upcoming bookings for reminders every 5 minutes."""
    while True:
        await asyncio.sleep(300)
        try:
            await asyncio.to_thread(_run_reminder_cycle)
        except Exception:
            logger.exception("Reminder worker cycle failed")
        try:
            await asyncio.to_thread(_run_auto_extend_cycle)
        except Exception:
            logger.exception("Slot auto-extend worker cycle failed")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
    # Never drop tables on restart: --reload must preserve owners, venues and bookings.
    database.ensure_schema(bind=database.engine)
    with database.SessionLocal() as db:
        # Restore denormalized booking fields so legacy bookings show up in the owner dashboard.
        booking_service.backfill_booking_slot_fields(db)
        # Clean up legacy phone rows before seeding so an old admin phone is reused.
        auth_service.normalize_existing_user_phones(db)
        pricing_service.seed_default_pricing_plan(db)
        admin_service.seed_admin_user(db)
    reminder_task = asyncio.create_task(_reminder_loop())
    try:
        yield
    finally:
        reminder_task.cancel()
        try:
            await reminder_task
        except asyncio.CancelledError:
            pass


app = FastAPI(lifespan=lifespan)

app.include_router(admin_router)
app.include_router(invoices_router)
app.include_router(auth_router)
# Compatibility aliases: older clients call /api/v1/auth/* for profile edits and signup.
app.include_router(auth_router, prefix="/api/v1", include_in_schema=False)
app.include_router(bookings_router)
# Compatibility alias: customers also call /api/v1/bookings/*.
app.include_router(bookings_router, prefix="/api/v1", include_in_schema=False)
app.include_router(owner_router)
# Public discovery is registered before the venue routers so /public/venues is
# never considered a slug under /public/venues/{venue_slug}/...
app.include_router(public_router)
# Register the search route before any /venues/{venue_id} routes so "search" is not parsed as an id.
app.include_router(slots_router)
app.include_router(venues_router)
app.include_router(venues_api_v1_router)
app.include_router(webhooks_router)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
# Photos are optimized WebP files on disk; PostgreSQL stores only short relative URLs.
app.mount("/uploads", StaticFiles(directory=UPLOADS_DIR), name="uploads")


@app.get("/", response_class=HTMLResponse)
def landing_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html", media_type="text/html")


@app.get("/owner", response_class=HTMLResponse)
def owner_dashboard_page() -> FileResponse:
    return no_store_html(STATIC_DIR / "owner.html")


@app.get("/admin", response_class=HTMLResponse)
def admin_dashboard_page() -> FileResponse:
    return no_store_html(STATIC_DIR / "admin.html")


@app.get("/login", response_class=HTMLResponse)
def login_page() -> FileResponse:
    return no_store_html(STATIC_DIR / "login.html")


@app.get("/terms", response_class=HTMLResponse)
def terms_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "terms.html", media_type="text/html")


@app.get("/book/{venue_code}", response_class=HTMLResponse)
def booking_page(venue_code: str) -> FileResponse:
    return FileResponse(STATIC_DIR / "book.html", media_type="text/html")


@app.get("/ticket/{booking_code}", response_class=HTMLResponse)
def ticket_page(booking_code: str) -> FileResponse:
    return no_store_html(STATIC_DIR / "ticket.html")


@app.get("/my-bookings", response_class=HTMLResponse)
def my_bookings_page() -> FileResponse:
    """All upcoming and past passes; a signed wa_token removes the OTP step."""
    return no_store_html(STATIC_DIR / "my-bookings.html")


@app.get("/health")
def health_check() -> dict[str, str]:
    return {"status": "ok"}
