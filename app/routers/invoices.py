from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import get_current_user
from app.models.user import User
from app.schemas.invoice import InvoiceCreate, InvoiceListOut, InvoiceOut
from app.services import invoice_service

router = APIRouter()


def _month_or_current(month: str | None) -> str:
    return month or invoice_service.ist_today().strftime("%Y-%m")


@router.get("/api/v1/admin/invoices", response_model=InvoiceListOut)
def list_invoices(
    month: str | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> InvoiceListOut:
    return invoice_service.list_invoices(db=db, admin=current_user, month=_month_or_current(month))


@router.post("/api/v1/admin/invoices/manual", response_model=InvoiceOut)
def record_manual_invoice(
    payload: InvoiceCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> InvoiceOut:
    return invoice_service.record_manual_invoice(db=db, admin=current_user, payload=payload)


@router.get("/api/v1/admin/invoices/export-csv")
def export_invoices_csv(
    month: str | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    cleaned_month = _month_or_current(month)
    csv_text = invoice_service.export_csv(db=db, admin=current_user, month=cleaned_month)
    return Response(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="gstr1_{cleaned_month}.csv"'},
    )


@router.get("/api/v1/admin/invoices/{invoice_id}/print", response_class=Response)
def print_invoice(
    invoice_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    markup = invoice_service.render_print_html(db=db, admin=current_user, invoice_id=invoice_id)
    return Response(content=markup, media_type="text/html; charset=utf-8")
