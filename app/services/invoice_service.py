import csv
import html
import io
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.models.platform_invoice import PlatformInvoice, PlatformInvoiceSequence
from app.models.user import User
from app.models.venue import PaymentTransaction, PlatformPricingPlan, Venue
from app.schemas.invoice import InvoiceCreate, InvoiceListOut, InvoiceOut, InvoiceSummary
from app.services import pricing_service

IST = ZoneInfo("Asia/Kolkata")
_MONTH_PATTERN = re.compile(r"^[0-9]{4}-(0[1-9]|1[0-2])$")
_STATE_CODE_PATTERN = re.compile(r"^[0-9]{2}$")

# GST state code lookup by state name / city keyword. Used only to infer the
# place of supply of an unregistered recipient from the venue location, never
# to override an explicit GSTIN or a Super-Admin supplied state code.
_STATE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "01": ("jammu", "kashmir", "srinagar"),
    "02": ("himachal pradesh", "himachal", "shimla", "dharamshala"),
    "03": ("punjab", "ludhiana", "amritsar", "jalandhar", "patiala"),
    "04": ("chandigarh",),
    "05": ("uttarakhand", "dehradun", "haridwar", "nainital"),
    "06": ("delhi",),
    "07": ("rajasthan", "jaipur", "jodhpur", "udaipur", "kota", "ajmer"),
    "08": ("uttar pradesh", "lucknow", "noida", "kanpur", "varanasi", "agra", "ghaziabad", "prayagraj"),
    "09": ("bihar", "patna", "gaya", "bhagalpur"),
    "10": ("jharkhand", "ranchi", "jamshedpur", "dhanbad"),
    "11": ("west bengal", "kolkata", "howrah", "siliguri", "durgapur"),
    "12": ("sikkim", "gangtok"),
    "13": ("arunachal pradesh", "itanagar"),
    "14": ("nagaland", "kohima"),
    "15": ("manipur", "imphal"),
    "16": ("mizoram", "aizawl"),
    "17": ("tripura", "agartala"),
    "18": ("meghalaya", "shillong"),
    "19": ("assam", "guwahati", "dibrugarh"),
    "20": ("goa", "panaji", "panjim", "margao"),
    "21": ("odisha", "orissa", "bhubaneswar", "cuttack", "rourkela"),
    "23": ("madhya pradesh", "bhopal", "indore", "gwalior", "jabalpur"),
    "24": ("gujarat", "ahmedabad", "gandhinagar", "gandhi nagar", "surat", "vadodara", "rajkot", "bhavnagar", "jamnagar"),
    "27": ("maharashtra", "mumbai", "navi mumbai", "pune", "pimpri", "chinchwad", "nagpur", "nashik", "thane", "kolhapur", "solapur", "aurangabad"),
    "29": ("karnataka", "bengaluru", "bangalore", "mysuru", "mysore", "mangaluru", "hubli", "belagavi"),
    "30": ("tamil nadu", "tamilnadu", "chennai", "coimbatore", "madurai", "tiruchirappalli", "salem"),
    "31": ("kerala", "kochi", "cochin", "thiruvananthapuram", "trivandrum", "kozhikode", "thrissur"),
    "32": ("chhattisgarh", "raipur", "bhilai"),
    "33": ("puducherry", "pondicherry"),
    "36": ("telangana", "hyderabad", "secunderabad", "warangal"),
    "37": ("andhra pradesh", "visakhapatnam", "vijayawada", "guntur", "tirupati", "nellore"),
}


def _payment_mode_for(payment: PaymentTransaction) -> str:
    """Label a stored payment by how the money actually arrived."""
    if (payment.manual_utr or "").strip():
        return "Manual UPI"
    if (payment.gateway_payment_id or "").strip():
        return "Online Gateway"
    return "Gateway Order"


def _payment_reference(payment: PaymentTransaction) -> str:
    """Prefer a bank UTR, then the gateway payment id, then the order id."""
    return (
        (payment.manual_utr or "").strip()
        or (payment.gateway_payment_id or "").strip()
        or (payment.gateway_order_id or "").strip()
    )


@dataclass(frozen=True)
class TaxBreakdown:
    """Money amounts are integer paise; rates are percentages."""

    taxable_value_paise: int
    cgst_rate: Decimal
    sgst_rate: Decimal
    igst_rate: Decimal
    cgst_amount_paise: int
    sgst_amount_paise: int
    igst_amount_paise: int
    total_paise: int
    invoice_type: str


def _require_admin(admin: User) -> None:
    if admin.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Super Admins can access GST invoices",
        )


def ist_today() -> date:
    """Return today's calendar date in Asia/Kolkata."""
    return datetime.now(IST).date()


def financial_year_for(invoice_date: date) -> str:
    """Indian FY label: Apr 2026 - Mar 2027 becomes ``26-27``."""
    year = invoice_date.year if invoice_date.month >= 4 else invoice_date.year - 1
    return f"{year % 100:02d}-{(year + 1) % 100:02d}"


def _paise(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _rupee_amount(paise: int) -> str:
    return f"{(Decimal(paise) / 100):.2f}"


def _percent(value: Decimal) -> str:
    return f"{value:.2f}"


def _state_code(value: str | None, fallback: str) -> str:
    cleaned = (value or "").strip().upper()
    return cleaned if _STATE_CODE_PATTERN.fullmatch(cleaned) else fallback


def _infer_place_of_supply_state(venue: Venue | None, fallback: str) -> str:
    """Infer the place of supply from the venue city/address.

    An unregistered recipient has no GSTIN to read a state code from, so the
    venue location decides the supply. Pune/Mumbai -> ``27`` (Maharashtra),
    Ahmedabad/Gandhinagar -> ``24`` (Gujarat), and so on. Unknown locations
    fall back to the supplier state, which keeps the supply intra-state
    (CGST + SGST) instead of inventing a fake inter-state code like ``00``.
    """
    if venue is None:
        return fallback
    # City is the strongest signal, then the street address, then the venue name.
    for field in (venue.city, venue.address, venue.name):
        haystack = str(field or "").strip().casefold()
        if not haystack:
            continue
        for code, keywords in _STATE_KEYWORDS.items():
            if any(keyword in haystack for keyword in keywords):
                return code
    return fallback


def calculate_tax(
    plan: PlatformPricingPlan,
    amount_paise: int,
    recipient_state_code: str | None,
    gst_inclusive: bool | None = None,
) -> TaxBreakdown:
    """Split GST dynamically from live plan config and the place of supply.

    ``amount_paise`` is the charged amount: the taxable base when GST is
    exclusive, or the gross total when GST is inclusive. No supplier state or
    rate is hardcoded here; both always come from ``plan``.
    """
    rate = Decimal(plan.gst_rate_percent or Decimal("0.00")).quantize(Decimal("0.01"))
    taxable = max(0, int(amount_paise))
    if not bool(plan.gst_enabled) or rate <= 0:
        return TaxBreakdown(
            taxable_value_paise=taxable,
            cgst_rate=Decimal("0.00"),
            sgst_rate=Decimal("0.00"),
            igst_rate=Decimal("0.00"),
            cgst_amount_paise=0,
            sgst_amount_paise=0,
            igst_amount_paise=0,
            total_paise=taxable,
            invoice_type="BILL_OF_SUPPLY",
        )

    inclusive = bool(plan.gst_inclusive) if gst_inclusive is None else bool(gst_inclusive)
    if inclusive:
        taxable = _paise(Decimal(taxable) * 100 / (Decimal("100") + rate))
        tax_paise = max(0, int(amount_paise)) - taxable
    else:
        tax_paise = _paise(Decimal(taxable) * rate / Decimal("100"))

    supplier_state = _state_code(plan.supplier_state_code, "24")
    # Intra-state (CGST + SGST) whenever the place of supply matches the
    # supplier state; IGST only for a known, different state. An unknown
    # place of supply is treated as the supplier state.
    recipient_state = _state_code(recipient_state_code, supplier_state)
    if supplier_state == recipient_state:
        half_rate = (rate / Decimal("2")).quantize(Decimal("0.01"))
        sgst = tax_paise // 2
        cgst = tax_paise - sgst
        return TaxBreakdown(
            taxable_value_paise=taxable,
            cgst_rate=half_rate,
            sgst_rate=half_rate,
            igst_rate=Decimal("0.00"),
            cgst_amount_paise=cgst,
            sgst_amount_paise=sgst,
            igst_amount_paise=0,
            total_paise=taxable + tax_paise,
            invoice_type="TAX_INVOICE",
        )
    return TaxBreakdown(
        taxable_value_paise=taxable,
        cgst_rate=Decimal("0.00"),
        sgst_rate=Decimal("0.00"),
        igst_rate=rate,
        cgst_amount_paise=0,
        sgst_amount_paise=0,
        igst_amount_paise=tax_paise,
        total_paise=taxable + tax_paise,
        invoice_type="TAX_INVOICE",
    )


def _next_invoice_number(db: Session, financial_year: str, prefix: str) -> tuple[str, int]:
    """Atomically allocate the next consecutive number in an Indian FY.

    PostgreSQL's upsert ... RETURNING serialises concurrent issuers on the
    sequence row; the invoice_number unique index is the final safety net.
    """
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        statement = (
            pg_insert(PlatformInvoiceSequence)
            .values(financial_year=financial_year, last_number=1)
            .on_conflict_do_update(
                index_elements=[PlatformInvoiceSequence.financial_year],
                set_={"last_number": PlatformInvoiceSequence.last_number + 1},
            )
            .returning(PlatformInvoiceSequence.last_number)
        )
        sequence_number = int(db.execute(statement).scalar_one())
    else:
        row = db.execute(
            select(PlatformInvoiceSequence)
            .where(PlatformInvoiceSequence.financial_year == financial_year)
            .with_for_update()
        ).scalars().first()
        if row is None:
            row = PlatformInvoiceSequence(financial_year=financial_year, last_number=0)
            db.add(row)
            db.flush()
        row.last_number += 1
        db.flush()
        sequence_number = int(row.last_number)
    return f"{prefix}/{financial_year}/{sequence_number:04d}", sequence_number


def _supplier_snapshot(plan: PlatformPricingPlan) -> str:
    import json

    fields = (
        "supplier_legal_name",
        "supplier_trade_name",
        "supplier_gstin",
        "supplier_address",
        "supplier_state_code",
        "sac_code",
        "gst_rate_percent",
        "gst_inclusive",
        "invoice_prefix",
    )
    snapshot: dict[str, str] = {}
    for field in fields:
        value = getattr(plan, field, None)
        snapshot[field] = str(value) if value is not None else ""
    return json.dumps(snapshot)


def issue_invoice(
    db: Session,
    *,
    recipient_legal_name: str,
    purpose: str,
    amount_paise: int,
    venue: Venue | None = None,
    recipient_gstin: str | None = None,
    recipient_state_code: str | None = None,
    recipient_address: str | None = None,
    description: str | None = None,
    invoice_date: date | None = None,
    payment_id: int | None = None,
    payment_mode: str | None = None,
    transaction_id: str | None = None,
    user_id: int | None = None,
    gst_inclusive: bool | None = None,
) -> PlatformInvoice:
    """Issue the next sequential invoice; caller owns commit/rollback."""
    if payment_id is not None:
        existing = db.execute(
            select(PlatformInvoice).where(PlatformInvoice.payment_id == payment_id)
        ).scalars().first()
        if existing is not None:
            return existing

    plan = pricing_service.get_current_pricing(db)
    issued_on = invoice_date or ist_today()
    supplier_state = _state_code(plan.supplier_state_code, "24")
    # An explicit place-of-supply state or GSTIN wins; otherwise the venue
    # location decides it for an unregistered recipient.
    place_of_supply = _state_code(recipient_state_code, "") or _infer_place_of_supply_state(
        venue, supplier_state
    )
    breakdown = calculate_tax(
        plan, amount_paise, place_of_supply, gst_inclusive=gst_inclusive
    )
    # Auto-fill mode and transaction/UTR id from the linked payment when the
    # caller did not supply them explicitly.
    payment = db.get(PaymentTransaction, payment_id) if payment_id is not None else None
    resolved_mode = (payment_mode or "").strip() or (
        _payment_mode_for(payment) if payment is not None else ""
    )
    resolved_reference = (transaction_id or "").strip() or (
        _payment_reference(payment) if payment is not None else ""
    )
    financial_year = financial_year_for(issued_on)
    invoice_number, sequence_number = _next_invoice_number(
        db, financial_year, (plan.invoice_prefix or "EZB").strip().upper()
    )
    invoice = PlatformInvoice(
        invoice_number=invoice_number,
        financial_year=financial_year,
        sequence_number=sequence_number,
        invoice_date=issued_on,
        invoice_type=breakdown.invoice_type,
        purpose=purpose.strip().upper(),
        venue_id=venue.id if venue is not None else None,
        user_id=venue.owner_id if venue is not None else user_id,
        payment_id=payment_id,
        payment_mode=resolved_mode[:20] or None,
        transaction_id=resolved_reference[:100] or None,
        venue_name=venue.name if venue is not None else None,
        recipient_legal_name=recipient_legal_name.strip(),
        recipient_gstin=(recipient_gstin or "").strip().upper() or None,
        recipient_state_code=place_of_supply,
        recipient_address=(recipient_address or "").strip() or None,
        description=(description or purpose.replace("_", " ").title())[:255],
        taxable_value_paise=breakdown.taxable_value_paise,
        cgst_rate=breakdown.cgst_rate,
        sgst_rate=breakdown.sgst_rate,
        igst_rate=breakdown.igst_rate,
        cgst_amount_paise=breakdown.cgst_amount_paise,
        sgst_amount_paise=breakdown.sgst_amount_paise,
        igst_amount_paise=breakdown.igst_amount_paise,
        total_paise=breakdown.total_paise,
        supplier_snapshot_json=_supplier_snapshot(plan),
    )
    db.add(invoice)
    db.flush()
    return invoice


def _valid_month(month: str) -> str:
    cleaned = (month or "").strip()
    if _MONTH_PATTERN.fullmatch(cleaned) is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="month must be in YYYY-MM format",
        )
    return cleaned


def _month_bounds(month: str) -> tuple[date, date]:
    year, number = (int(part) for part in _valid_month(month).split("-"))
    start = date(year, number, 1)
    end = date(year + 1, 1, 1) if number == 12 else date(year, number + 1, 1)
    return start, end


def _invoice_out(invoice: PlatformInvoice) -> InvoiceOut:
    return InvoiceOut.model_validate(invoice, from_attributes=True)


def _invoice_rows(db: Session, month: str) -> list[PlatformInvoice]:
    start, end = _month_bounds(month)
    return list(
        db.execute(
            select(PlatformInvoice)
            .where(PlatformInvoice.invoice_date >= start, PlatformInvoice.invoice_date < end)
            .order_by(PlatformInvoice.invoice_date.asc(), PlatformInvoice.sequence_number.asc())
        ).scalars().all()
    )


def list_invoices(db: Session, admin: User, month: str) -> InvoiceListOut:
    """List a calendar month's invoices with totals for Super Admin review."""
    _require_admin(admin)
    cleaned_month = _valid_month(month)
    invoices = [_invoice_out(invoice) for invoice in _invoice_rows(db, cleaned_month)]
    summary = InvoiceSummary(
        invoice_count=len(invoices),
        taxable_value_paise=sum(item.taxable_value_paise for item in invoices),
        cgst_amount_paise=sum(item.cgst_amount_paise for item in invoices),
        sgst_amount_paise=sum(item.sgst_amount_paise for item in invoices),
        igst_amount_paise=sum(item.igst_amount_paise for item in invoices),
        tax_amount_paise=sum(item.tax_amount_paise for item in invoices),
        total_paise=sum(item.total_paise for item in invoices),
    )
    return InvoiceListOut(month=cleaned_month, invoices=invoices, summary=summary)


def record_manual_invoice(db: Session, admin: User, payload: InvoiceCreate) -> InvoiceOut:
    """Record a verified manual payment and issue its invoice atomically."""
    _require_admin(admin)
    venue = db.get(Venue, payload.venue_id) if payload.venue_id is not None else None
    if payload.venue_id is not None and venue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Venue not found")
    plan = pricing_service.get_current_pricing(db)
    purpose = (payload.purpose or "ASSISTED_SETUP").strip().upper()
    # The live assisted-setup fee is only a safe default for an assisted-setup
    # invoice. Renewals and registrations must state their own charged amount so
    # a ₹1,000 onboarding fee can never be booked as a subscription/venue fee.
    if payload.amount_paise is not None:
        amount_paise = int(payload.amount_paise)
    elif payload.amount_inr is not None:
        amount_paise = pricing_service.rupees_to_paise(payload.amount_inr)
    elif purpose == "ASSISTED_SETUP":
        amount_paise = pricing_service.rupees_to_paise(plan.assisted_setup_fee_inr)
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "amount_paise or amount_inr is required for invoice purposes "
                "other than ASSISTED_SETUP"
            ),
        )
    invoice = issue_invoice(
        db,
        recipient_legal_name=payload.recipient_legal_name,
        purpose=purpose,
        amount_paise=amount_paise,
        venue=venue,
        recipient_gstin=payload.recipient_gstin,
        recipient_state_code=payload.recipient_state_code,
        recipient_address=payload.recipient_address,
        description=payload.description,
        invoice_date=payload.invoice_date,
        payment_id=payload.verified_payment_id,
        payment_mode=payload.payment_mode,
        transaction_id=payload.transaction_id,
    )
    db.commit()
    db.refresh(invoice)
    return _invoice_out(invoice)


def export_csv(db: Session, admin: User, month: str) -> str:
    """Return a CA-ready GSTR-1 CSV for one calendar month."""
    _require_admin(admin)
    cleaned_month = _valid_month(month)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "Invoice No.",
            "Date",
            "Venue Name",
            "Recipient Legal Name",
            "Recipient GSTIN",
            "Place of Supply State Code",
            "SAC",
            "Taxable Value",
            "CGST Rate & Amount",
            "SGST Rate & Amount",
            "IGST Rate & Amount",
            "Total",
        ]
    )
    plan = pricing_service.get_current_pricing(db)
    sac_code = plan.sac_code
    for invoice in _invoice_rows(db, cleaned_month):
        writer.writerow(
            [
                invoice.invoice_number,
                invoice.invoice_date.isoformat(),
                invoice.venue_name or "",
                invoice.recipient_legal_name,
                invoice.recipient_gstin or "",
                invoice.recipient_state_code or "",
                sac_code,
                _rupee_amount(invoice.taxable_value_paise),
                f"{_percent(invoice.cgst_rate)}% | {_rupee_amount(invoice.cgst_amount_paise)}",
                f"{_percent(invoice.sgst_rate)}% | {_rupee_amount(invoice.sgst_amount_paise)}",
                f"{_percent(invoice.igst_rate)}% | {_rupee_amount(invoice.igst_amount_paise)}",
                _rupee_amount(invoice.total_paise),
            ]
        )
    return output.getvalue()


def _money_cell(label: str, rate: Decimal, amount_paise: int) -> str:
    return (
        f"<tr><td>{html.escape(label)}</td><td class='num'>{_percent(rate)}%</td>"
        f"<td class='num'>₹{_rupee_amount(amount_paise)}</td></tr>"
    )


def render_print_html(db: Session, admin: User, invoice_id: int) -> str:
    """Build a clean printable Rule 46 invoice from live Super-Admin config."""
    _require_admin(admin)
    return _render_invoice_markup(db, invoice_id)


def render_owner_print_html(db: Session, owner: User, invoice_id: int) -> str:
    """Owner-scoped print view: an owner may only open their own invoices."""
    invoice = db.get(PlatformInvoice, invoice_id)
    if invoice is None or invoice.user_id != owner.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    return _render_invoice_markup(db, invoice_id)


def _render_invoice_markup(db: Session, invoice_id: int) -> str:
    invoice = db.get(PlatformInvoice, invoice_id)
    if invoice is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    plan = pricing_service.get_current_pricing(db)
    legal_name = (plan.supplier_legal_name or "").strip()
    trade_name = (plan.supplier_trade_name or "").strip()
    # Rule 46: do not print a duplicate Trade Name line when it is blank or
    # the same as the legal name.
    trade_line = ""
    if trade_name and trade_name.casefold() != legal_name.casefold():
        trade_line = f"<div class='muted'>Trading as: {html.escape(trade_name)}</div>"
    title = "TAX INVOICE" if invoice.invoice_type == "TAX_INVOICE" else "BILL OF SUPPLY"
    gstin_line = (
        f"<div>GSTIN: {html.escape((plan.supplier_gstin or '').strip().upper())}</div>"
        if (plan.supplier_gstin or "").strip()
        else ""
    )
    recipient_gstin_line = (
        f"<div>GSTIN: {html.escape(invoice.recipient_gstin)}</div>"
        if invoice.recipient_gstin
        else "<div>GSTIN: — (unregistered recipient)</div>"
    )
    payment_block = ""
    if invoice.payment_mode or invoice.transaction_id:
        payment_block = (
            "<section class='pay'><h2>Payment</h2>"
            f"<div>Mode: {html.escape(invoice.payment_mode or '—')}</div>"
            f"<div>Transaction / UTR ID: {html.escape(invoice.transaction_id or '—')}</div>"
            "</section>"
        )
    rows = "".join(
        [
            "<tr><th>Description</th><th class='num'>Rate</th><th class='num'>Amount</th></tr>",
            f"<tr><td>{html.escape(invoice.description)}<div class='muted'>SAC: {html.escape(plan.sac_code)}</div></td>"
            f"<td class='num'>—</td><td class='num'>₹{_rupee_amount(invoice.taxable_value_paise)}</td></tr>",
            "<tr><td class='muted' colspan='2'>Taxable value</td>"
            f"<td class='num'>₹{_rupee_amount(invoice.taxable_value_paise)}</td></tr>",
            _money_cell("CGST", invoice.cgst_rate, invoice.cgst_amount_paise),
            _money_cell("SGST", invoice.sgst_rate, invoice.sgst_amount_paise),
            _money_cell("IGST", invoice.igst_rate, invoice.igst_amount_paise),
            f"<tr class='total'><td colspan='2'>Invoice total</td>"
            f"<td class='num'>₹{_rupee_amount(invoice.total_paise)}</td></tr>",
        ]
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(invoice.invoice_number)}</title>
<style>
 body {{ font-family: Arial, sans-serif; color: #0f172a; margin: 24px; }}
 .sheet {{ max-width: 860px; margin: auto; border: 1px solid #cbd5e1; padding: 28px; }}
 header {{ display: flex; justify-content: space-between; gap: 20px; flex-wrap: wrap; }}
 h1 {{ font-size: 20px; letter-spacing: .08em; margin: 0 0 12px; }}
 h2 {{ font-size: 14px; margin: 0 0 6px; }}
 .muted {{ color: #64748b; font-size: 12px; }}
 .pay {{ margin-top: 18px; }}
 table {{ width: 100%; border-collapse: collapse; margin-top: 24px; }}
 th, td {{ border: 1px solid #cbd5e1; padding: 8px; text-align: left; font-size: 13px; }}
 .num {{ text-align: right; }}
 .total td {{ font-weight: bold; background: #f1f5f9; }}
 @media print {{ body {{ margin: 0; }} .sheet {{ border: none; }} }}
</style></head><body><div class="sheet">
<header><div><h1>{title}</h1><div class="muted">{html.escape(invoice.invoice_number)} · {invoice.invoice_date.isoformat()} · FY {html.escape(invoice.financial_year)}</div></div>
<div><h2>Supplier</h2><div>{html.escape(legal_name)}</div>{trade_line}{gstin_line}
<div>{html.escape((plan.supplier_address or '').strip())}</div>
<div>State Code: {html.escape(plan.supplier_state_code)}</div></div></header>
<section><h2>Recipient</h2><div>{html.escape(invoice.recipient_legal_name)}</div>{recipient_gstin_line}
<div>Place of Supply State Code: {html.escape(invoice.recipient_state_code or '')}</div>
<div>{html.escape(invoice.recipient_address or '')}</div></section>
{payment_block}
<table>{rows}</table>
<p class="muted">Amounts are shown in Indian Rupees. Place of supply: {html.escape(invoice.recipient_state_code or '')}; supplier state: {html.escape(plan.supplier_state_code)}. CGST + SGST apply for an intra-state supply; IGST applies only when the place of supply is a different state.</p>
</div></body></html>"""


def auto_invoice_for_quota_unlock(
    db: Session, payment_id: int, venue: Venue, owner: User, amount_paise: int
) -> PlatformInvoice | None:
    """Issue an invoice once when a category-unlock payment is verified."""
    from app.services.venue_service import is_valid_gstin

    registration = (venue.registration_number or "").strip()
    gstin = registration.upper() if is_valid_gstin(registration) else None
    return issue_invoice(
        db,
        recipient_legal_name=(owner.full_name or "").strip() or owner.phone,
        purpose="CATEGORY_UNLOCK",
        amount_paise=amount_paise,
        venue=venue,
        recipient_gstin=gstin,
        recipient_state_code=gstin[:2] if gstin else None,
        recipient_address=venue.address,
        description="Category quota unlock",
        payment_id=payment_id,
    )
