from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, ForeignKey, Index, Integer, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.user import utc_now


class PlatformInvoice(Base):
    """A sequential, Rule 46 compliant tax invoice / bill of supply.

    All monetary amounts are integer paise. Supplier identity and tax rates are
    never copied into hardcoded rendering code: the print view and CSV export
    read the live ``PlatformPricingPlan`` configuration.
    """

    __tablename__ = "platform_invoices"
    __table_args__ = (
        Index("ix_platform_invoices_invoice_date", "invoice_date"),
        Index("ix_platform_invoices_financial_year", "financial_year"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    invoice_number: Mapped[str] = mapped_column(String(16), unique=True, index=True, nullable=False)
    financial_year: Mapped[str] = mapped_column(String(7), nullable=False)
    sequence_number: Mapped[int] = mapped_column(Integer, nullable=False)
    invoice_date: Mapped[date] = mapped_column(Date, nullable=False)
    invoice_type: Mapped[str] = mapped_column(
        String(20), default="TAX_INVOICE", server_default="TAX_INVOICE", nullable=False
    )
    purpose: Mapped[str] = mapped_column(String(50), nullable=False)
    venue_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("venues.id"), nullable=True)
    user_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    payment_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payment_transactions.id"), nullable=True
    )
    venue_name: Mapped[str | None] = mapped_column(String(150), nullable=True)
    # How the money reached EzziBook: gateway, manual UPI, cash, bank transfer.
    payment_mode: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # Bank UTR / gateway payment id printed on the tax invoice for reconciliation.
    transaction_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    recipient_legal_name: Mapped[str] = mapped_column(String(200), nullable=False)
    recipient_gstin: Mapped[str | None] = mapped_column(String(15), nullable=True)
    recipient_state_code: Mapped[str | None] = mapped_column(String(2), nullable=True)
    recipient_address: Mapped[str | None] = mapped_column(String(500), nullable=True)
    description: Mapped[str] = mapped_column(String(255), nullable=False)
    taxable_value_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    cgst_rate: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("0.00"), nullable=False)
    sgst_rate: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("0.00"), nullable=False)
    igst_rate: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("0.00"), nullable=False)
    cgst_amount_paise: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sgst_amount_paise: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    igst_amount_paise: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    # Issued-time supplier configuration snapshot for audit continuity. Rendering
    # still uses the live plan so Super Admin edits are reflected immediately.
    supplier_snapshot_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class PlatformInvoiceSequence(Base):
    """Per-financial-year counter guaranteeing consecutive invoice numbers."""

    __tablename__ = "platform_invoice_sequences"

    financial_year: Mapped[str] = mapped_column(String(7), primary_key=True)
    last_number: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
