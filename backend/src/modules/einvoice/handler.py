"""子專案 2 發票請求的處理器（細部設計 §5.9；Task 3）。`module` 匯入時以
`invoice_hooks.register(EInvoiceRequestHandler())` 註冊。

處理器是全域的，在子專案 2 命令的同一個交易內被呼叫；公司沒有啟用 `einvoice` 或沒有電子發票
設定時一律不處理（裁定 R-15）：`accept` 回 `AcceptResult(False, "einvoice_disabled")`（請求停在
`pending`，啟用後補交），`withdraw` 回 `withdrawn`。

- `accept`（以請求 id 冪等：已有發票直接回已接手）：`sale`、`deposit` → `build_invoice` 建立
  `queued`（或 `rejected`）發票與明細。`held_reason` 依序：設定不是 `live` → `not_live`
  （`suspended` → `suspended`）、`auto_issue = false` → `paused`；沒有暫停也不是 `rejected` 時
  排入送出工作。訂金已涵蓋整張出貨時不開發票，回 `AcceptResult(True, "covered_by_deposit")`
  （裁定 R-20）。`withdraw` 種類回已接手；`adjustment`（Task 5）交給 `adjustments.process`，
  一律回已接手（原發票還沒開出時先不建立任何東西，等原發票開立，裁定 R-13；以請求 id 冪等：
  已有作廢或折讓帶著它的 id 時直接回已接手）；`platform_periodic`（Task 7）交給
  `drafts.accept`：建立 B2B 發票草稿與平台加值中心的提醒，不排入送出。
- `withdraw` 調整請求（裁定 R-14 與其補充，`adjustments.withdraw`）：還沒有任何作廢或折讓帶著
  它的 id（仍在等原發票）、或全部都是確定沒有開出的 `rejected`（這些改成 `withdrawn`）→
  `withdrawn`；否則 `too_late`（子專案 2 顯示「折讓或作廢正在處理中」）。
- `withdraw` 其他請求：目標請求為 `original_request_id`（沒有時是請求本身）；依 id 順序以
  `FOR UPDATE` 鎖住它的發票：沒有發票、或都是 `draft|queued|rejected`（已撤回的略過）→
  改成 `withdrawn`、回 `withdrawn`；任何一張已經送出、或 `needs_query` 為 true（可能已在
  加值中心開出，例如 `duplicate_number`）→ `too_late`。送出工作的開始段也鎖同一列，所以兩者
  恰有一個先到。
"""

from typing import Literal

from sqlmodel import select

from src.modules.einvoice import adjustments, drafts, issuing
from src.modules.einvoice.api import COVERED, ISSUE_KINDS
from src.modules.einvoice.entity import (
    EDITABLE_STATUSES,
    LIVE,
    SUSPENDED,
    EinvoiceRow,
    EinvoiceSettingRow,
)
from src.modules.einvoice.request_mapping import build_invoice
from src.modules.erp.invoice_hooks import AcceptResult
from src.modules.erp.invoice_requests import InvoiceRequestRow
from src.platform.context import CommandContext

MODULE = "einvoice"
DISABLED = "einvoice_disabled"
COVERED_BY_DEPOSIT = COVERED


def active_setting(ctx: CommandContext) -> EinvoiceSettingRow | None:
    """公司啟用 `einvoice` 而且有電子發票設定時的設定列（裁定 R-15）；否則 None。發票請求與門市
    銷售的處理器共用（`store_handler.enabled`）。"""
    workspace = ctx.workspace
    if workspace is None or MODULE not in (workspace.modules or []):
        return None
    return ctx.db.get(EinvoiceSettingRow, workspace.id)


def held_reason(setting: EinvoiceSettingRow) -> str | None:
    if setting.status == SUSPENDED:
        return "suspended"
    if setting.status != LIVE:
        return "not_live"
    if not setting.auto_issue:
        return "paused"
    return None


class EInvoiceRequestHandler:
    def enabled(self, ctx: CommandContext) -> bool:
        """公司啟用 `einvoice` 且有電子發票設定（裁定 R-15）。"""
        return active_setting(ctx) is not None

    def accept(self, ctx: CommandContext, request: InvoiceRequestRow) -> AcceptResult:
        setting = active_setting(ctx)
        if setting is None:
            return AcceptResult(False, DISABLED)
        if request.kind == "withdraw":
            return AcceptResult(True)
        if request.kind == "adjustment":
            if not adjustments.has_records(ctx, request.id):
                adjustments.process(ctx, request)
            return AcceptResult(True)
        if request.kind == drafts.KIND:
            return drafts.accept(ctx, request, setting)
        if request.kind not in ISSUE_KINDS:
            return AcceptResult(False)
        existing = ctx.db.execute(
            select(EinvoiceRow.id)
            .where(EinvoiceRow.company_id == request.company_id)
            .where(EinvoiceRow.request_id == request.id)
            .limit(1)
        ).first()
        if existing is not None:
            return AcceptResult(True)
        built = build_invoice(ctx, request, setting)
        if built is None:
            return AcceptResult(True, COVERED_BY_DEPOSIT)
        invoice, lines = built
        if invoice.status == "queued":
            invoice.held_reason = held_reason(setting)
        ctx.db.add(invoice)
        ctx.db.flush()
        for line in lines:
            ctx.db.add(line)
        ctx.db.flush()
        if invoice.status == "queued" and invoice.held_reason is None:
            issuing.enqueue_issue(ctx, invoice)
        return AcceptResult(True)

    def withdraw(
        self, ctx: CommandContext, request: InvoiceRequestRow
    ) -> Literal["withdrawn", "too_late"]:
        if active_setting(ctx) is None:
            return "withdrawn"
        target = request.original_request_id or request.id
        original = ctx.db.get(InvoiceRequestRow, target)
        if original is not None and original.kind == "adjustment":
            return adjustments.withdraw(ctx, target)
        rows = list(
            ctx.db.execute(
                select(EinvoiceRow)
                .where(EinvoiceRow.company_id == request.company_id)
                .where(EinvoiceRow.request_id == target)
                .order_by(EinvoiceRow.id)  # type: ignore[arg-type]
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalars()
        )
        live = [row for row in rows if row.status != "withdrawn"]
        if any(row.status not in EDITABLE_STATUSES or row.needs_query for row in live):
            return "too_late"
        for row in live:
            row.status = "withdrawn"
            issuing.touch(ctx, row)
        ctx.db.flush()
        return "withdrawn"
