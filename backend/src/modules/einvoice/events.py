"""電子發票的事件（細部設計 §5.10；寫入共用的 `evt_business_event`）。

- `invoice.issued`：`{schema: 1, invoice_id, number, issued_on, period, kind, buyer_tax_id,
  tax_type, sales_amount, zero_tax_sales_amount, free_tax_sales_amount, tax_amount, total_amount,
  net, tax, request_id, request_kind, source_kind, source_id, channel_account_id,
  channel_order_no, origin}`。`net` 是應稅未稅＋零稅率＋免稅、`tax` 是應稅稅額（B2C 也拆出）；
  不含載具與 Email。`doc = DocRef("einvoice", id, number)`，`occurred_on` 是開立日（臺灣日期）。
- `invoice.voided`：`{schema: 1, invoice_id, number, voided_on, period（作廢日所屬期別）,
  request_id}`，`occurred_on` 是作廢日（Task 5）。
- `invoice.cancelled`：`{schema: 1, invoice_id, number, reissued_invoice_id}`，`occurred_on` 是
  註銷日。
- `allowance.issued`：`{schema: 1, allowance_id, allowance_number, invoice_id, invoice_number,
  invoice_period, issued_on, period（折讓日所屬期別）, tax_type, amount, tax_amount}`，
  `doc = DocRef("einvoice_allowance", id, allowance_number)`，`occurred_on` 是折讓日。
- `allowance.voided`：`{schema: 1, allowance_id}`，`occurred_on` 是折讓作廢日。
- `invoice.registered`（Task 10 外部發票登錄）：`invoice.issued` 的鍵（`origin = "external"`）
  加 `external_kind`、`voided`，`occurred_on` 是發票日期。
- `invoice.registration_withdrawn`（門市銷售單作廢，撤回它登錄的外部發票）：`{schema: 1,
  invoice_id, number, source_id}`，`occurred_on` 是撤回日。
日期一律是臺灣日期。
"""

from datetime import date
from typing import Any

from src.modules.einvoice.entity import EinvoiceAllowanceRow, EinvoiceRow
from src.modules.einvoice.periods import invoice_period, taipei_date
from src.platform import events
from src.platform.context import CommandContext
from src.platform.events import DocRef

INVOICE_ISSUED = "invoice.issued"
INVOICE_VOIDED = "invoice.voided"
INVOICE_CANCELLED = "invoice.cancelled"
ALLOWANCE_ISSUED = "allowance.issued"
ALLOWANCE_VOIDED = "allowance.voided"
INVOICE_REGISTERED = "invoice.registered"
REGISTRATION_WITHDRAWN = "invoice.registration_withdrawn"
DOC_KIND = "einvoice"
ALLOWANCE_DOC_KIND = "einvoice_allowance"


def _text(value: object) -> str | None:
    return str(value) if value is not None else None


def issued_payload(inv: EinvoiceRow) -> dict[str, Any]:
    assert inv.issued_at is not None and inv.number is not None
    return {
        "schema": 1,
        "invoice_id": str(inv.id),
        "number": inv.number,
        "issued_on": taipei_date(inv.issued_at).isoformat(),
        "period": inv.period,
        "kind": inv.kind,
        "buyer_tax_id": inv.buyer_tax_id,
        "tax_type": inv.tax_type,
        "sales_amount": inv.sales_amount,
        "zero_tax_sales_amount": inv.zero_tax_sales_amount,
        "free_tax_sales_amount": inv.free_tax_sales_amount,
        "tax_amount": inv.tax_amount,
        "total_amount": inv.total_amount,
        "net": inv.taxable_net + inv.zero_tax_sales_amount + inv.free_tax_sales_amount,
        "tax": inv.taxable_tax,
        "request_id": inv.request_id,
        "request_kind": inv.request_kind,
        "source_kind": inv.source_kind,
        "source_id": _text(inv.source_id),
        "channel_account_id": _text(inv.channel_account_id),
        "channel_order_no": inv.channel_order_no,
        "origin": inv.origin,
    }


def emit_issued(ctx: CommandContext, inv: EinvoiceRow) -> int:
    assert inv.issued_at is not None
    return events.emit(
        ctx,
        INVOICE_ISSUED,
        DocRef(DOC_KIND, inv.id, inv.number),
        issued_payload(inv),
        occurred_on=taipei_date(inv.issued_at),
    )


def emit_registered(ctx: CommandContext, inv: EinvoiceRow) -> int:
    assert inv.issued_at is not None
    payload = {
        **issued_payload(inv),
        "external_kind": inv.external_kind,
        "voided": inv.status == "voided",
    }
    return events.emit(
        ctx,
        INVOICE_REGISTERED,
        DocRef(DOC_KIND, inv.id, inv.number),
        payload,
        occurred_on=taipei_date(inv.issued_at),
    )


def emit_registration_withdrawn(ctx: CommandContext, inv: EinvoiceRow, withdrawn_on: date) -> int:
    return events.emit(
        ctx,
        REGISTRATION_WITHDRAWN,
        DocRef(DOC_KIND, inv.id, inv.number),
        {
            "schema": 1,
            "invoice_id": str(inv.id),
            "number": inv.number,
            "source_id": _text(inv.source_id),
        },
        occurred_on=withdrawn_on,
    )


def emit_voided(ctx: CommandContext, inv: EinvoiceRow, voided_on: date) -> int:
    return events.emit(
        ctx,
        INVOICE_VOIDED,
        DocRef(DOC_KIND, inv.id, inv.number),
        {
            "schema": 1,
            "invoice_id": str(inv.id),
            "number": inv.number,
            "voided_on": voided_on.isoformat(),
            "period": invoice_period(voided_on),
            "request_id": inv.request_id,
        },
        occurred_on=voided_on,
    )


def emit_cancelled(
    ctx: CommandContext, inv: EinvoiceRow, reissued: EinvoiceRow, cancelled_on: date
) -> int:
    return events.emit(
        ctx,
        INVOICE_CANCELLED,
        DocRef(DOC_KIND, inv.id, inv.number),
        {
            "schema": 1,
            "invoice_id": str(inv.id),
            "number": inv.number,
            "reissued_invoice_id": str(reissued.id),
        },
        occurred_on=cancelled_on,
    )


def emit_allowance_issued(ctx: CommandContext, al: EinvoiceAllowanceRow, inv: EinvoiceRow) -> int:
    assert al.issued_at is not None and inv.issued_at is not None
    issued_on = taipei_date(al.issued_at)
    return events.emit(
        ctx,
        ALLOWANCE_ISSUED,
        DocRef(ALLOWANCE_DOC_KIND, al.id, al.allowance_number),
        {
            "schema": 1,
            "allowance_id": str(al.id),
            "allowance_number": al.allowance_number,
            "invoice_id": str(inv.id),
            "invoice_number": inv.number,
            "invoice_period": inv.period,
            "issued_on": issued_on.isoformat(),
            "period": invoice_period(issued_on),
            "tax_type": al.tax_type,
            "amount": al.amount,
            "tax_amount": al.tax_amount,
        },
        occurred_on=issued_on,
    )


def emit_allowance_voided(ctx: CommandContext, al: EinvoiceAllowanceRow, voided_on: date) -> int:
    return events.emit(
        ctx,
        ALLOWANCE_VOIDED,
        DocRef(ALLOWANCE_DOC_KIND, al.id, al.allowance_number),
        {"schema": 1, "allowance_id": str(al.id)},
        occurred_on=voided_on,
    )
