from fastapi import HTTPException, status
from sqlalchemy import ColumnElement, or_, select
from sqlalchemy.orm import Session

from app.models.user import User
from app.models.venue import Facility, Venue, VenueStaff

STAFF_ROLE_MANAGER = "manager"
STAFF_ROLE_DESK = "desk"


def staff_subrole(db: Session, user: User) -> str | None:
    """Resolve a staff user's sub-role across active assignments (manager wins).

    Owners and admins have no staff sub-role; their account role already grants
    full access. A staff account may hold multiple VenueStaff rows; ``manager``
    takes precedence over ``desk`` so a promotion is honoured everywhere.
    """
    if user.role != "staff":
        return None
    rows = db.execute(
        select(VenueStaff.staff_role).where(
            VenueStaff.user_id == user.id,
            VenueStaff.is_active.is_(True),
        )
    ).scalars().all()
    roles = {str(role).lower() for role in rows if role}
    if STAFF_ROLE_MANAGER in roles:
        return STAFF_ROLE_MANAGER
    if STAFF_ROLE_DESK in roles:
        return STAFF_ROLE_DESK
    return None


def require_manage_access(db: Session, user: User) -> None:
    """Owners, admins and managers may manage pricing/slots and cancel/refund.

    Desk staff (reception-only) are blocked from these actions but may still
    check guests in, record walk-ins and block slots.
    """
    if user.role in {"owner", "admin"}:
        return
    if user.role == "staff" and staff_subrole(db, user) == STAFF_ROLE_MANAGER:
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Only the venue owner or a facility manager can perform this action",
    )


def managed_venue_ids(db: Session, user: User) -> list[int]:
    """Venue ids the caller may manage: owned venues, or an assigned manager's set."""
    if user.role in {"owner", "admin"}:
        return sorted(
            {int(venue_id) for venue_id in db.execute(select(Venue.id).where(Venue.owner_id == user.id)).scalars().all()}
        )
    if user.role == "staff" and staff_subrole(db, user) == STAFF_ROLE_MANAGER:
        return active_staff_venue_ids(db, user)
    return []


def require_managed_venue(db: Session, user: User, venue_id: int) -> Venue:
    """Resolve a venue the caller may manage (owner/admin, or an assigned manager)."""
    venue = db.get(Venue, venue_id)
    if venue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found")
    if user.role == "admin":
        return venue
    if user.role == "owner":
        if venue.owner_id == user.id:
            return venue
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found")
    if user.role == "staff" and staff_subrole(db, user) == STAFF_ROLE_MANAGER:
        if venue_id in active_staff_venue_ids(db, user):
            return venue
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Only the venue owner or a facility manager can manage this venue",
    )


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
