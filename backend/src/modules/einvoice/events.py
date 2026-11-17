"""電子發票的事件（細部設計 §5.10；寫入共用的 `evt_business_event`）。

- `invoice.issued`：`{schema: 1, invoice_id, number, issued_on, period, kind, buyer_tax_id,
  tax_type, sales_amount, zero_tax_sales_amount, free_tax_sales_amount, tax_amount, total_amount,
  net, tax, request_id, request_kind, source_kind, source_id, channel_account_id,
  channel_order_no, origin}`。`net` 是應稅未稅＋零稅率＋免稅、`tax` 是應稅稅額（B2C 也拆出）；
  不含載具與 Email。`doc = DocRef("einvoice", id, number)`，`occurred_on` 是開立日（臺灣日期）。
"""

from typing import Any

from src.modules.einvoice.entity import EinvoiceRow
from src.modules.einvoice.periods import taipei_date
from src.platform import events
from src.platform.context import CommandContext
from src.platform.events import DocRef

INVOICE_ISSUED = "invoice.issued"
DOC_KIND = "einvoice"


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
