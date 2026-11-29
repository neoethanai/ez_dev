from datetime import date

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import get_current_user
from app.models.user import User
from app.schemas.slot import (
    ManualSlotCreate,
    SlotGenerateOut,
    SlotGenerateRequest,
    SlotOut,
    SlotStatusUpdate,
    VenueSearchOut,
)
from app.services import slot_service

router = APIRouter(tags=["slots"])


@router.post(
    "/facilities/{facility_id}/slots/generate",
    response_model=SlotGenerateOut,
    status_code=status.HTTP_201_CREATED,
)
def generate_slots(
    facility_id: int,
    payload: SlotGenerateRequest,
    apply_to_category: bool = False,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SlotGenerateOut:
    return slot_service.generate_slots(
        db=db,
        owner=current_user,
        facility_id=facility_id,
        payload=payload,
        apply_to_category=apply_to_category or payload.apply_to_category,
    )


@router.post(
    "/facilities/{facility_id}/slots",
    response_model=SlotOut,
    status_code=status.HTTP_201_CREATED,
)
def create_manual_slot(
    facility_id: int,
    payload: ManualSlotCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SlotOut:
    return slot_service.create_manual_slot(
        db=db,
        owner=current_user,
        facility_id=facility_id,
        payload=payload,
    )


@router.patch("/slots/{slot_id}/status", response_model=SlotOut)
def update_slot_status(
    slot_id: int,
    payload: SlotStatusUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SlotOut:
    return slot_service.update_slot_status(
        db=db,
        owner=current_user,
        slot_id=slot_id,
        payload=payload,
    )


@router.get("/venues/search", response_model=list[VenueSearchOut])
def search_venues(
    city: str | None = None,
    lat: float | None = Query(default=None, ge=-90, le=90),
    lng: float | None = Query(default=None, ge=-180, le=180),
    radius_km: float = Query(default=10.0, gt=0),
    db: Session = Depends(get_db),
) -> list[VenueSearchOut]:
    return slot_service.search_venues(
        db=db,
        city=city,
        lat=lat,
        lng=lng,
        radius_km=radius_km,
    )


@router.get("/facilities/{facility_id}/slots", response_model=list[SlotOut])
def list_facility_slots(
    facility_id: int,
    slot_date: date | None = None,
    only_available: bool = False,
    db: Session = Depends(get_db),
) -> list[SlotOut]:
    return slot_service.list_facility_slots(
        db=db,
        facility_id=facility_id,
        slot_date=slot_date,
        only_available=only_available,
    )
