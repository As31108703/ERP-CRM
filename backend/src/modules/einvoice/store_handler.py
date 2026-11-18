"""門市銷售的發票登錄處理器（子專案 2 §5.12 的 `StoreInvoiceHandler`；細部設計 §5.7；Task 10）。

`module` 匯入時以 `store_invoice_hooks.register(EInvoiceStoreHandler())` 註冊。處理器是全域的，在
子專案 2 門市銷售過帳與作廢的同一個交易內被呼叫；子專案 2 先問 `enabled(ctx)`（公司啟用
`einvoice` 而且有電子發票設定，裁定 R-15），不適用的公司不呼叫、門市銷售單維持
`invoices_registered = false`，之後可以在「累積待送」補登。

- `register(ctx, store_sale_id, invoices)`：逐張以 `external.register_external` 登錄
  （`external_kind = "e_invoice"`、`source_kind = "store_sale"`、`source_id` 為門市銷售單 id、
  `source_doc_no` 為門市銷售單號）。以（門市銷售單, 發票號碼）冪等：同一期同號碼已由這張門市銷售單
  登錄 → 列在已登錄；已被其他來源登錄（CSV、單張、別張門市銷售單或系統開立）→ 列在略過。
  收銀機標示作廢的發票照樣登錄為 `voided`。
  **金額與稅別（裁定 R-17）**：沒有作廢的發票讀這張門市銷售單自己的明細
  （`rtl_store_sale_line`，同一個發票號碼，過帳時已寫入）依稅別加總含稅金額；不只一個稅別有金額
  時課稅別為 `9`，三個金額欄各自寫入。作廢的發票沒有明細，用掛鉤給的稅別與金額。
  某個稅別合計是負數（例如整張只有退貨列）的發票不是一張銷售發票，不登錄、列在略過。
  略過的號碼帶原因（`RegisterResult.reasons`，子專案 2 寫在門市銷售單的
  `skipped_invoice_reasons`）：`number_taken`（已由其他來源登錄，含同時登錄被號碼唯一索引擋下的，
  在 savepoint 內處理，不讓匯入失敗）、`negative_tax_type_sum`（稅別合計是負數）。
- `withdraw(ctx, store_sale_id)`：這張門市銷售單登錄的發票（還不是 `withdrawn` 的）依 id 順序
  鎖住後改為 `withdrawn`，各寫一筆 `invoice.registration_withdrawn`。同一批號碼之後可以重新匯入
  （號碼的唯一索引不含撤回的發票）。
"""

import uuid

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from src.modules.einvoice import events, issuing
from src.modules.einvoice.entity import EinvoiceRow, EinvoiceSettingRow
from src.modules.einvoice.external import ExternalInvoiceIn, register_external, taken
from src.modules.einvoice.periods import invoice_period, taipei_date
from src.modules.erp.retail.entity import StoreSaleLineRow, StoreSaleRow
from src.modules.erp.store_invoice_hooks import RegisterResult, StoreSaleInvoice
from src.platform.context import CommandContext

MODULE = "einvoice"
SOURCE_KIND = "store_sale"
STORE_EXTERNAL_KIND = "e_invoice"
# 略過的原因代碼（寫在門市銷售單的 `skipped_invoice_reasons`，給記帳士的待辦列出）
NUMBER_TAKEN = "number_taken"
NEGATIVE_SUM = "negative_tax_type_sum"
NUMBER_INDEX = "einvoice_number_idx"


def enabled(ctx: CommandContext) -> bool:
    """公司啟用 `einvoice` 而且有電子發票設定（裁定 R-15）。"""
    workspace = ctx.workspace
    if workspace is None or MODULE not in (workspace.modules or []):
        return False
    return ctx.db.get(EinvoiceSettingRow, workspace.id) is not None


def _split(ctx: CommandContext, store_sale_id: uuid.UUID, number: str) -> dict[str, int]:
    """這張門市銷售單上同一個發票號碼的明細，依稅別加總含稅金額。"""
    company = ctx.require_workspace()
    rows = ctx.db.execute(
        select(StoreSaleLineRow.tax_type, func.sum(StoreSaleLineRow.amount))
        .where(
            StoreSaleLineRow.workspace_id == company.id,
            StoreSaleLineRow.doc_id == store_sale_id,
            StoreSaleLineRow.invoice_no == number,
        )
        .group_by(StoreSaleLineRow.tax_type)
    ).all()
    return {str(tax_type): int(total or 0) for tax_type, total in rows}


def _doc_no(ctx: CommandContext, store_sale_id: uuid.UUID) -> str | None:
    company = ctx.require_workspace()
    return ctx.db.execute(
        select(StoreSaleRow.doc_no).where(
            StoreSaleRow.workspace_id == company.id, StoreSaleRow.id == store_sale_id
        )
    ).scalar_one_or_none()


def _register(
    ctx: CommandContext,
    item: ExternalInvoiceIn,
    store_sale_id: uuid.UUID,
    doc_no: str | None,
    split: dict[str, int],
) -> EinvoiceRow | None:
    """在 savepoint 內登錄：同一個號碼同時被別的來源（CSV、單張登錄）登錄時，號碼的唯一索引
    擋下的那一張視為略過，不讓子專案 2 的門市銷售匯入整個失敗（修正回合 M-3）。"""
    try:
        with ctx.db.begin_nested():
            return register_external(
                ctx,
                item,
                source_kind=SOURCE_KIND,
                source_id=store_sale_id,
                source_doc_no=doc_no,
                split=split,
            )
    except IntegrityError as exc:
        if getattr(getattr(exc.orig, "diag", None), "constraint_name", None) != NUMBER_INDEX:
            raise
        return None


class EInvoiceStoreHandler:
    def enabled(self, ctx: CommandContext) -> bool:
        return enabled(ctx)

    def register(
        self, ctx: CommandContext, store_sale_id: uuid.UUID, invoices: list[StoreSaleInvoice]
    ) -> RegisterResult:
        if not enabled(ctx):
            return RegisterResult(registered=[], skipped=[])
        doc_no = _doc_no(ctx, store_sale_id)
        registered: list[str] = []
        reasons: dict[str, str] = {}
        for invoice in invoices:
            number = invoice.invoice_no
            existing = taken(ctx, number, invoice_period(invoice.invoice_date))
            if existing is not None:
                if existing.source_kind == SOURCE_KIND and existing.source_id == store_sale_id:
                    registered.append(number)
                else:
                    reasons[number] = NUMBER_TAKEN
                continue
            split = None if invoice.voided else _split(ctx, store_sale_id, number)
            if not split:
                split = {invoice.tax_type: invoice.total}
            if min(split.values()) < 0:
                reasons[number] = NEGATIVE_SUM
                continue
            item = ExternalInvoiceIn(
                invoice_no=number,
                invoice_date=invoice.invoice_date,
                external_kind=STORE_EXTERNAL_KIND,
                tax_type=invoice.tax_type,
                total=sum(split.values()),
                net=None,
                tax=None,
                buyer_tax_id=invoice.buyer_tax_id,
                voided=invoice.voided,
                customs_clearance_mark=None,
                zero_tax_reason=None,
            )
            inv = _register(ctx, item, store_sale_id, doc_no, split)
            if inv is None:
                reasons[number] = NUMBER_TAKEN
            else:
                registered.append(number)
        return RegisterResult(registered=registered, skipped=list(reasons), reasons=reasons)

    def withdraw(self, ctx: CommandContext, store_sale_id: uuid.UUID) -> None:
        company = ctx.require_workspace()
        rows = list(
            ctx.db.execute(
                select(EinvoiceRow)
                .where(
                    EinvoiceRow.company_id == company.id,
                    EinvoiceRow.origin == "external",
                    EinvoiceRow.source_kind == SOURCE_KIND,
                    EinvoiceRow.source_id == store_sale_id,
                    EinvoiceRow.status != "withdrawn",
                )
                .order_by(EinvoiceRow.id)  # type: ignore[arg-type]
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalars()
        )
        today = taipei_date(ctx.now)
        for inv in rows:
            inv.status = "withdrawn"
            issuing.touch(ctx, inv)
            ctx.db.flush()
            events.emit_registration_withdrawn(ctx, inv, today)
