from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.schemas.venue import PublicVenueDiscoveryOut
from app.services import venue_service

# Anonymous storefront endpoints. Business logic and all SQL stay in the service.
router = APIRouter(prefix="/api/v1", tags=["public"])


@router.get("/public/venues", response_model=list[PublicVenueDiscoveryOut])
def discover_public_venues(
    q: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=12, ge=1, le=24),
    db: Session = Depends(get_db),
) -> list[PublicVenueDiscoveryOut]:
    """List active, unsuspended venues for the front page's live booking cards."""
    return venue_service.list_public_venues(db=db, q=q, limit=limit)
