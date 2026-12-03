from datetime import datetime

from sqlalchemy import DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.user import utc_now


class WhatsAppLinkUse(Base):
    """One-time consumption record for a signed WhatsApp booking link.

    The signed token itself carries a random ``jti`` nonce. Once a booking is
    completed with that token, its nonce is stored here so a forwarded or
    replayed link can never create another booking. The customer's own browser
    session (a separate JWT) stays valid for their ENTRY PASS.
    """

    __tablename__ = "whatsapp_link_uses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    nonce: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    phone: Mapped[str] = mapped_column(String(20), index=True, nullable=False)
    venue_code: Mapped[str] = mapped_column(String(20), index=True, nullable=False)
    booking_code: Mapped[str | None] = mapped_column(String(24), nullable=True)
    consumed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
