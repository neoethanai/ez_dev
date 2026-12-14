import re
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

_GSTIN_FORMAT = re.compile(r"^[0-9]{2}[0-9A-Z]{13}$")
_STATE_CODE_FORMAT = re.compile(r"^[0-9]{2}$")
_INVOICE_PREFIX_FORMAT = re.compile(r"^[A-Z0-9]{1,5}$")


class PricingGstFieldsMixin(BaseModel):
    """Super-Admin controlled Rule 46 supplier configuration."""

    gst_enabled: bool = False
    # Editable in /admin; blank preserves the settings.PLATFORM_UPI_ID fallback.
    platform_upi_id: str | None = Field(default=None, max_length=120)
    supplier_legal_name: str | None = Field(default=None, max_length=200)
    supplier_trade_name: str | None = Field(default=None, max_length=200)
    supplier_gstin: str | None = Field(default=None, max_length=15)
    supplier_address: str | None = Field(default=None, max_length=500)
    supplier_state_code: str | None = Field(default=None, max_length=2)
    sac_code: str = Field(default="998315", max_length=20)
    gst_rate_percent: Decimal = Field(default=Decimal("18.00"), ge=0, le=100)
    gst_inclusive: bool = False
    invoice_prefix: str = Field(default="EZB", max_length=5)
    assisted_setup_fee_inr: Decimal = Field(default=Decimal("1000.00"), ge=0)

    @field_validator("platform_upi_id", "supplier_gstin", "supplier_trade_name", mode="before")
    @classmethod
    def _normalise_optional_text(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value

    @field_validator("supplier_gstin")
    @classmethod
    def _validate_gstin(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalised = value.upper()
        if _GSTIN_FORMAT.fullmatch(normalised) is None:
            raise ValueError("supplier_gstin must be 15 uppercase alphanumeric characters")
        return normalised

    @field_validator("supplier_state_code", mode="before")
    @classmethod
    def _normalise_state_code(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value

    @field_validator("supplier_state_code")
    @classmethod
    def _validate_state_code(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if _STATE_CODE_FORMAT.fullmatch(value) is None:
            raise ValueError("supplier_state_code must be a 2-digit Indian GST state code")
        return value

    @field_validator("invoice_prefix", mode="before")
    @classmethod
    def _normalise_prefix(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("invoice_prefix")
    @classmethod
    def _validate_prefix(cls, value: str) -> str:
        if _INVOICE_PREFIX_FORMAT.fullmatch(value) is None:
            raise ValueError("invoice_prefix must be 1-5 uppercase alphanumeric characters")
        return value

    @model_validator(mode="after")
    def _derive_supplier_state_code(self) -> "PricingGstFieldsMixin":
        # A GSTIN's first two digits are the supplier's state code; only use
        # them when Super Admin has not explicitly chosen a state code.
        if not self.supplier_state_code and self.supplier_gstin:
            self.supplier_state_code = self.supplier_gstin[:2]
        if not self.supplier_state_code:
            self.supplier_state_code = "24"
        return self


class PricingPlanOut(PricingGstFieldsMixin):
    id: int
    first_venue_paise: int
    first_venue_included_facilities: int
    additional_venue_paise: int
    additional_venue_included_facilities: int
    extra_facility_paise: int
    # Transparent modular monthly rates (integer paise).
    first_venue_price: int = 129_900
    additional_venue_price: int = 109_900
    additional_category_price: int = 69_900
    effective_from: datetime
    notice_message: str | None = None
    platform_upi_id: str | None = None
    is_active: bool

    @field_validator("supplier_state_code", mode="before")
    @classmethod
    def _default_state_code(cls, value: object) -> object:
        return value or "24"


class PricingPlanCreate(PricingGstFieldsMixin):
    effective_mode: Literal["immediate", "scheduled"]
    effective_from: datetime | None = None
    notice_message: str | None = Field(default=None, max_length=300)
    first_venue_paise: int = Field(default=150000, gt=0)
    first_venue_included_facilities: int = Field(default=3, ge=0)
    additional_venue_paise: int = Field(default=100000, gt=0)
    additional_venue_included_facilities: int = Field(default=2, ge=0)
    extra_facility_paise: int = Field(default=50000, gt=0)
    # Modular pay-per-venue / pay-per-category monthly rates (integer paise).
    first_venue_price: int = Field(default=129_900, ge=0)
    additional_venue_price: int = Field(default=109_900, ge=0)
    additional_category_price: int = Field(default=69_900, ge=0)

    @model_validator(mode="after")
    def _sync_legacy_and_modular_rates(self) -> "PricingPlanCreate":
        """Keep legacy paise fields and modular rates in lockstep.

        The admin UI edits the modular monthly rates while older clients still
        send the legacy fields. Whichever side is supplied explicitly wins and
        the other mirrors it, so a plan can never quote one price and charge
        another.
        """
        supplied = self.model_fields_set
        pairs = (
            ("first_venue_paise", "first_venue_price"),
            ("additional_venue_paise", "additional_venue_price"),
            ("extra_facility_paise", "additional_category_price"),
        )
        for legacy, modular in pairs:
            if legacy in supplied and modular not in supplied:
                setattr(self, modular, getattr(self, legacy))
            elif modular in supplied and legacy not in supplied:
                setattr(self, legacy, getattr(self, modular))
        return self


class PublicPricingOut(BaseModel):
    """Anonymous-safe view of the live platform price and published notice."""

    extra_facility_paise: int
    # Explicit alias used by the owner UI and integrations for the category unlock fee.
    extra_facility_fee_paise: int
    first_venue_paise: int
    additional_venue_paise: int
    effective_from: datetime
    notice_message: str | None = None
    # wa.me destination digits used by owner support CTAs; never a secret.
    whatsapp_support_number: str | None = None
    # Manual quota-unlock fallback contact details (never a secret or owner VPA).
    platform_upi_id: str | None = None
    support_whatsapp: str | None = None
    # Live GST settings drive the owner-side tax breakdown without hardcoding rates.
    gst_enabled: bool = False
    gst_rate_percent: Decimal = Decimal("0.00")
    gst_inclusive: bool = False
    assisted_setup_fee_inr: Decimal = Decimal("1000.00")
    assisted_setup_fee_paise: int = 100000


class PricingOverviewOut(BaseModel):
    current_plan: PricingPlanOut
    upcoming_plan: PricingPlanOut | None = None


class PricingMutationOut(PricingOverviewOut):
    plan: PricingPlanOut
    notified_owners: int
    message: str


class VenueQuotaOut(BaseModel):
    id: int
    name: str
    venue_code: str
    is_paid_active: bool
    facility_count: int
    included_facilities_quota: int
    paid_extra_facilities: int
    total_allowed: int
    remaining_slots: int


class OwnerPricingInfoOut(PricingOverviewOut):
    notice_banner: str | None = None
    paid_venue_count: int
    pending_venue_count: int
    venues: list[VenueQuotaOut]
    # Live modular billing breakdown shown in the owner Billing & GST card.
    max_venues: int = 3
    active_venue_count: int = 0
    extra_category_count: int = 0
    monthly_total_paise: int = 0
