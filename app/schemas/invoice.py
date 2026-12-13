import re
from datetime import date
from decimal import Decimal

from pydantic import BaseModel, Field, computed_field, field_validator, model_validator

_GSTIN_FORMAT = re.compile(r"^[0-9]{2}[0-9A-Z]{13}$")
_STATE_CODE_FORMAT = re.compile(r"^[0-9]{2}$")


class InvoiceCreate(BaseModel):
    """Record a verified platform payment and issue the next GST invoice."""

    purpose: str = Field(default="ASSISTED_SETUP", max_length=50)
    venue_id: int | None = None
    recipient_legal_name: str = Field(min_length=1, max_length=200)
    recipient_gstin: str | None = Field(default=None, max_length=15)
    recipient_state_code: str | None = Field(default=None, max_length=2)
    recipient_address: str | None = Field(default=None, max_length=500)
    description: str | None = Field(default=None, max_length=255)
    # Integer paise is the API convention; amount_inr is accepted as a
    # convenience and converted once, never stored as a float.
    amount_paise: int | None = Field(default=None, ge=0)
    amount_inr: Decimal | None = Field(default=None, ge=0)
    invoice_date: date | None = None
    verified_payment_id: int | None = None
    payment_mode: str | None = Field(default=None, max_length=20)
    transaction_id: str | None = Field(default=None, max_length=100)

    @field_validator("purpose", mode="before")
    @classmethod
    def _normalise_purpose(cls, value: object) -> object:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("recipient_gstin", "recipient_state_code", "payment_mode", "transaction_id", mode="before")
    @classmethod
    def _normalise_recipient_fields(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value

    @field_validator("recipient_gstin")
    @classmethod
    def _validate_gstin(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalised = value.upper()
        if _GSTIN_FORMAT.fullmatch(normalised) is None:
            raise ValueError("recipient_gstin must be 15 uppercase alphanumeric characters")
        return normalised

    @field_validator("recipient_state_code")
    @classmethod
    def _validate_state_code(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if _STATE_CODE_FORMAT.fullmatch(value) is None:
            raise ValueError("recipient_state_code must be a 2-digit Indian GST state code")
        return value

    @model_validator(mode="after")
    def _resolve_recipient_and_amount(self) -> "InvoiceCreate":
        if self.amount_paise is not None and self.amount_inr is not None:
            raise ValueError("Provide either amount_paise or amount_inr, not both")
        if not self.recipient_state_code and self.recipient_gstin:
            self.recipient_state_code = self.recipient_gstin[:2]
        return self


class InvoiceOut(BaseModel):
    id: int
    invoice_number: str
    financial_year: str
    invoice_date: date
    invoice_type: str
    purpose: str
    venue_id: int | None = None
    venue_name: str | None = None
    recipient_legal_name: str
    recipient_gstin: str | None = None
    recipient_state_code: str | None = None
    description: str
    taxable_value_paise: int
    cgst_rate: Decimal
    sgst_rate: Decimal
    igst_rate: Decimal
    cgst_amount_paise: int
    sgst_amount_paise: int
    igst_amount_paise: int
    total_paise: int
    payment_mode: str | None = None
    transaction_id: str | None = None

    @computed_field
    @property
    def place_of_supply_state_code(self) -> str | None:
        """Rule 46 place of supply: the recipient state code used for the tax split."""
        return self.recipient_state_code

    @property
    def tax_amount_paise(self) -> int:
        return self.cgst_amount_paise + self.sgst_amount_paise + self.igst_amount_paise


class InvoiceSummary(BaseModel):
    invoice_count: int
    taxable_value_paise: int
    cgst_amount_paise: int
    sgst_amount_paise: int
    igst_amount_paise: int
    tax_amount_paise: int
    total_paise: int


class InvoiceListOut(BaseModel):
    month: str
    invoices: list[InvoiceOut]
    summary: InvoiceSummary
