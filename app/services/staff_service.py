from fastapi import HTTPException, status
from sqlalchemy import ColumnElement, or_, select
from sqlalchemy.orm import Session

from app.models.user import User
from app.models.venue import Facility, Venue, VenueStaff


def require_owner(user: User) -> None:
    """Restrict owner-only settings (venue edits, billing, staff management)."""
    if user.role != "owner":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only venue owners can manage venue settings",
        )


def active_staff_venue_ids(db: Session, user: User) -> list[int]:
    """Return venue ids this user is actively assigned to as counter staff."""
    rows = db.execute(
        select(VenueStaff.venue_id)
        .join(Venue, VenueStaff.venue_id == Venue.id)
        .where(
            VenueStaff.user_id == user.id,
            VenueStaff.is_active.is_(True),
        )
    ).scalars().all()
    return sorted({int(venue_id) for venue_id in rows})


def require_counter_access(db: Session, user: User) -> list[int] | None:
    """Authorize a counter user.

    ``None`` means the caller is an owner/admin; ``venue_access_clause`` then
    scopes them to owned venues plus any active VenueStaff assignments. An
    explicit list means the caller may only use their assigned venues.
    """
    staff_venue_ids = active_staff_venue_ids(db, user)
    if user.role in {"owner", "admin"}:
        return None
    if staff_venue_ids:
        return staff_venue_ids
    if user.role == "staff":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No active venue assignment for this staff account",
        )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Only owners and assigned venue staff can use the counter",
    )


def venue_access_clause(db: Session, user: User) -> ColumnElement[bool]:
    """SQL predicate: owned venues plus active staff assignments."""
    venue_ids = require_counter_access(db, user)
    if venue_ids is None:
        venue_ids = active_staff_venue_ids(db, user)
    owned = Venue.owner_id == user.id
    return or_(owned, Venue.id.in_(venue_ids)) if venue_ids else owned


def require_venue_access(db: Session, user: User, venue_id: int) -> None:
    if venue_id in active_staff_venue_ids(db, user):
        return
    venue_ids = require_counter_access(db, user)
    if venue_ids is None:
        venue = db.get(Venue, venue_id)
        if venue is not None and venue.owner_id == user.id:
            return
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found")


def require_facility_access(db: Session, user: User, facility_id: int) -> Facility:
    facility = db.execute(
        select(Facility)
        .join(Venue, Facility.venue_id == Venue.id)
        .where(Facility.id == facility_id, venue_access_clause(db, user))
    ).scalars().first()
    if facility is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Facility not found")
    return facility
