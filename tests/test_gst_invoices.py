import csv
import io
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.database import ensure_schema
from app.services import invoice_service, whatsapp_service
from tests.conftest import test_engine

ADMIN_PHONE = "+916555550001"
OWNER_PHONE = "+916555550002"
GSTIN_29 = "29ABCDE1234F1Z5"
GSTIN_27 = "27ABCDE1234F1ZV"


def _register(client: TestClient, phone: str, role: str = "owner") -> str:
    request = client.post("/auth/otp/request", json={"phone": phone, "role": role})
    assert request.status_code == 200, request.text
    verify = client.post(
        "/auth/otp/verify", json={"phone": phone, "code": request.json()["otp"]}
    )
    assert verify.status_code == 200, verify.text
    return str(verify.json()["access_token"])


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def admin_headers(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> dict[str, str]:
    monkeypatch.setattr(settings, "ADMIN_PHONE", ADMIN_PHONE)
    monkeypatch.setattr(
        whatsapp_service, "send_whatsapp_text", lambda phone, text: {"status": "stub"}
    )
    return _headers(_register(client, ADMIN_PHONE))


def _configure(
    client: TestClient,
    headers: dict[str, str],
    *,
    supplier_state_code: str = "29",
    gst_enabled: bool = True,
    gst_rate_percent: str = "18.00",
    gst_inclusive: bool = False,
    supplier_legal_name: str = "EzziBook Test Suppliers LLP",
    supplier_trade_name: str | None = None,
    supplier_gstin: str | None = GSTIN_29,
    supplier_address: str = "1 Test Street, Bengaluru",
    invoice_prefix: str = "EZB",
    assisted_setup_fee_inr: str = "1000.00",
    sac_code: str = "998315",
) -> dict[str, Any]:
    response = client.post(
        "/api/v1/admin/pricing",
        json={
            "effective_mode": "immediate",
            "first_venue_paise": 150000,
            "first_venue_included_facilities": 3,
            "additional_venue_paise": 100000,
            "additional_venue_included_facilities": 2,
            "extra_facility_paise": 50000,
            "gst_enabled": gst_enabled,
            "supplier_legal_name": supplier_legal_name,
            "supplier_trade_name": supplier_trade_name,
            "supplier_gstin": supplier_gstin,
            "supplier_address": supplier_address,
            "supplier_state_code": supplier_state_code,
            "sac_code": sac_code,
            "gst_rate_percent": gst_rate_percent,
            "gst_inclusive": gst_inclusive,
            "invoice_prefix": invoice_prefix,
            "assisted_setup_fee_inr": assisted_setup_fee_inr,
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    return response.json()


def _manual_invoice(
    client: TestClient,
    headers: dict[str, str],
    *,
    recipient_legal_name: str = "Test Recipient",
    recipient_state_code: str | None = "29",
    recipient_gstin: str | None = None,
    amount_paise: int | None = 30000,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "purpose": "ASSISTED_SETUP",
        "recipient_legal_name": recipient_legal_name,
        "recipient_state_code": recipient_state_code,
        "recipient_gstin": recipient_gstin,
        "amount_paise": amount_paise,
    }
    response = client.post("/api/v1/admin/invoices/manual", json=payload, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_gst_columns_migrate_idempotently(client: TestClient) -> None:
    ensure_schema(bind=test_engine)
    ensure_schema(bind=test_engine)
    from sqlalchemy import inspect

    columns = {column["name"] for column in inspect(test_engine).get_columns("platform_pricing_plans")}
    assert {
        "gst_enabled",
        "supplier_legal_name",
        "supplier_trade_name",
        "supplier_gstin",
        "supplier_address",
        "supplier_state_code",
        "sac_code",
        "gst_rate_percent",
        "gst_inclusive",
        "invoice_prefix",
        "assisted_setup_fee_inr",
    } <= columns


def test_sequential_numbering_within_16_chars_and_summary(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    _configure(client, admin_headers)
    first = _manual_invoice(client, admin_headers)
    second = _manual_invoice(client, admin_headers)
    expected_fy = invoice_service.financial_year_for(invoice_service.ist_today())
    assert first["invoice_number"] == f"EZB/{expected_fy}/0001"
    assert second["invoice_number"] == f"EZB/{expected_fy}/0002"
    assert all(len(item["invoice_number"]) <= 16 for item in (first, second))
    assert first["taxable_value_paise"] == 30000
    assert first["cgst_amount_paise"] == 2700
    assert first["sgst_amount_paise"] == 2700
    assert first["total_paise"] == 35400

    month = invoice_service.ist_today().strftime("%Y-%m")
    listing = client.get(f"/api/v1/admin/invoices?month={month}", headers=admin_headers)
    assert listing.status_code == 200, listing.text
    data = listing.json()
    assert [row["invoice_number"] for row in data["invoices"]] == [
        first["invoice_number"],
        second["invoice_number"],
    ]
    assert data["summary"]["invoice_count"] == 2
    assert data["summary"]["total_paise"] == 70800


def test_supplier_state_code_drives_intra_and_inter_state_tax(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    _configure(client, admin_headers, supplier_state_code="29")
    intra = _manual_invoice(client, admin_headers, recipient_state_code="29")
    assert intra["cgst_rate"] == "9.00"
    assert intra["sgst_rate"] == "9.00"
    assert intra["igst_rate"] == "0.00"
    assert intra["igst_amount_paise"] == 0
    intra_print = client.get(
        f"/api/v1/admin/invoices/{intra['id']}/print", headers=admin_headers
    )
    assert intra_print.status_code == 200
    assert "CGST" in intra_print.text and "SGST" in intra_print.text

    _configure(client, admin_headers, supplier_state_code="27")
    inter = _manual_invoice(client, admin_headers, recipient_state_code="29")
    assert inter["cgst_amount_paise"] == 0
    assert inter["sgst_amount_paise"] == 0
    assert inter["igst_rate"] == "18.00"
    assert inter["igst_amount_paise"] == 5400

    # A recipient GSTIN also supplies the place-of-supply state code.
    from_gstin = _manual_invoice(
        client, admin_headers, recipient_state_code=None, recipient_gstin=GSTIN_29
    )
    assert from_gstin["recipient_state_code"] == "29"
    assert from_gstin["igst_amount_paise"] == 5400
    inter_print = client.get(
        f"/api/v1/admin/invoices/{inter['id']}/print", headers=admin_headers
    )
    assert "IGST" in inter_print.text


def test_print_suppresses_duplicate_trade_name(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    legal = "Proprietor Legal Name"
    _configure(
        client, admin_headers, supplier_legal_name=legal, supplier_trade_name=None
    )
    invoice = _manual_invoice(client, admin_headers)
    markup = client.get(
        f"/api/v1/admin/invoices/{invoice['id']}/print", headers=admin_headers
    ).text
    assert markup.count(legal) == 1
    assert "Trading as:" not in markup

    _configure(
        client, admin_headers, supplier_legal_name=legal, supplier_trade_name=legal
    )
    identical_markup = client.get(
        f"/api/v1/admin/invoices/{invoice['id']}/print", headers=admin_headers
    ).text
    assert "Trading as:" not in identical_markup

    _configure(
        client, admin_headers, supplier_legal_name=legal, supplier_trade_name="Ezzi Trade"
    )
    distinct_markup = client.get(
        f"/api/v1/admin/invoices/{invoice['id']}/print", headers=admin_headers
    ).text
    assert "Trading as: Ezzi Trade" in distinct_markup


def test_custom_prefix_rate_and_assisted_fee_from_admin(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    _configure(
        client,
        admin_headers,
        invoice_prefix="EZ9",
        gst_rate_percent="12.50",
        assisted_setup_fee_inr="750.50",
    )
    public = client.get("/api/v1/public/pricing").json()
    assert public["assisted_setup_fee_inr"] == "750.50"
    assert public["assisted_setup_fee_paise"] == 75050
    assert public["gst_rate_percent"] == "12.50"
    assert public["gst_enabled"] is True

    invoice = _manual_invoice(client, admin_headers, amount_paise=None)
    assert invoice["invoice_number"].startswith("EZ9/")
    assert invoice["taxable_value_paise"] == 75050
    assert invoice["cgst_amount_paise"] == 4690
    assert invoice["sgst_amount_paise"] == 4691
    assert invoice["total_paise"] == 84431


def test_gst_disabled_issues_bill_of_supply(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    _configure(client, admin_headers, gst_enabled=False)
    invoice = _manual_invoice(client, admin_headers)
    assert invoice["invoice_type"] == "BILL_OF_SUPPLY"
    assert invoice["taxable_value_paise"] == 30000
    assert invoice["cgst_amount_paise"] == 0
    assert invoice["sgst_amount_paise"] == 0
    assert invoice["igst_amount_paise"] == 0
    assert invoice["total_paise"] == 30000
    markup = client.get(
        f"/api/v1/admin/invoices/{invoice['id']}/print", headers=admin_headers
    ).text
    assert "BILL OF SUPPLY" in markup


def test_inclusive_rate_back_calculates_taxable_value(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    _configure(
        client, admin_headers, gst_inclusive=True, gst_rate_percent="18.00"
    )
    invoice = _manual_invoice(client, admin_headers, amount_paise=35400)
    assert invoice["taxable_value_paise"] == 30000
    assert invoice["cgst_amount_paise"] + invoice["sgst_amount_paise"] == 5400
    assert invoice["total_paise"] == 35400


def test_owner_ui_renders_live_fee_and_gst_breakdown() -> None:
    owner_page = (
        Path(__file__).resolve().parents[1] / "app" / "static" / "owner.html"
    ).read_text(encoding="utf-8")
    assert "₹1,000" not in owner_page
    assert "assistedSetupFeePaise" in owner_page
    assert "gstBreakdown(" in owner_page
    admin_page = (
        Path(__file__).resolve().parents[1] / "app" / "static" / "admin.html"
    ).read_text(encoding="utf-8")
    assert "Platform Pricing &amp; GST Configuration" in admin_page
    assert "GST Invoices &amp; Monthly CA Export" in admin_page


def test_ca_csv_export_and_admin_guard(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    _configure(client, admin_headers, supplier_state_code="29")
    intra = _manual_invoice(client, admin_headers, recipient_legal_name="Karnataka Buyer")
    _configure(client, admin_headers, supplier_state_code="27")
    inter = _manual_invoice(client, admin_headers, recipient_legal_name="Delhi Buyer", recipient_state_code="29")
    month = invoice_service.ist_today().strftime("%Y-%m")

    response = client.get(
        f"/api/v1/admin/invoices/export-csv?month={month}", headers=admin_headers
    )
    assert response.status_code == 200
    assert "attachment" in response.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(response.text)))
    assert rows[0] == [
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
    by_number = {row[0]: row for row in rows[1:]}
    assert by_number[intra["invoice_number"]][7] == "300.00"
    assert "9.00% | 27.00" in by_number[intra["invoice_number"]][8]
    assert by_number[intra["invoice_number"]][11] == "354.00"
    assert by_number[inter["invoice_number"]][6] == "998315"
    assert "18.00% | 54.00" in by_number[inter["invoice_number"]][10]

    owner_headers = _headers(_register(client, OWNER_PHONE))
    denied = client.get("/api/v1/admin/invoices", headers=owner_headers)
    assert denied.status_code == 403
    denied_csv = client.get("/api/v1/admin/invoices/export-csv", headers=owner_headers)
    assert denied_csv.status_code == 403


def test_quota_unlock_payment_auto_issues_invoice(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    _configure(client, admin_headers, supplier_state_code="29")
    token = _register(client, OWNER_PHONE)
    headers = _headers(token)
    created = client.post(
        "/venues",
        json={"name": "GST Venue", "address": "2 Tax Lane", "city": "Bengaluru"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    venue_id = int(created.json()["id"])
    payment = client.post(f"/venues/{venue_id}/pay-registration", headers=headers)
    assert payment.status_code == 201, payment.text
    assert client.post(
        f"/payments/mock-confirm/{payment.json()['gateway_order_id']}"
    ).status_code == 200
    for index in range(3):
        response = client.post(
            f"/venues/{venue_id}/facilities",
            json={
                "name": f"Unit {index}",
                "sport_or_category": f"Category {index}",
                "category": f"Category {index}",
                "is_paid_booking": False,
                "price_per_slot_paise": 0,
                "slot_duration_minutes": 60,
            },
            headers=headers,
        )
        assert response.status_code == 201, response.text
    order = client.post(
        f"/api/v1/venues/{venue_id}/quota-unlock/order", headers=headers
    )
    assert order.status_code == 200, order.text
    order_data = order.json()
    verified = client.post(
        f"/api/v1/venues/{venue_id}/quota-unlock/verify",
        json={
            "order_id": order_data["gateway_order_id"],
            "confirm_manual": True,
            "utr": "123456789012",
        },
        headers=headers,
    )
    assert verified.status_code == 200, verified.text

    listing = client.get("/api/v1/admin/invoices", headers=admin_headers).json()
    invoices = [row for row in listing["invoices"] if row["purpose"] == "CATEGORY_UNLOCK"]
    assert len(invoices) == 1
    assert invoices[0]["venue_id"] == venue_id
    assert invoices[0]["taxable_value_paise"] == order_data["amount_paise"]
    assert invoices[0]["cgst_amount_paise"] == 4500
    assert invoices[0]["sgst_amount_paise"] == 4500

    repeat = client.post(
        f"/api/v1/venues/{venue_id}/quota-unlock/verify",
        json={
            "order_id": order_data["gateway_order_id"],
            "confirm_manual": True,
            "utr": "123456789012",
        },
        headers=headers,
    )
    assert repeat.json()["status"] == "already_unlocked"
    listing_again = client.get("/api/v1/admin/invoices", headers=admin_headers).json()
    assert len([row for row in listing_again["invoices"] if row["purpose"] == "CATEGORY_UNLOCK"]) == 1
