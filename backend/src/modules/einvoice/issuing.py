"""發票送出的狀態轉換（細部設計 §5.6；Task 3）。

背景工作 `einvoice.issue`（`jobs`）分三段：開始（`begin`，系統命令）→ 呼叫加值中心（交易外）→
記錄結果（`finish`，系統命令）。這裡是兩段命令裡做的事，以及送出前一刻組出加值中心請求的
`to_issue_request`。

- `enqueue_issue`：`send_generation + 1` 後排入 `einvoice.issue`（payload 只有 id 與世代）；
  `dedup_key` 含世代，重新送出（Task 7）排入新的一筆，舊世代的工作在開始段直接結束。
- `begin`：鎖發票；不是 `queued|issuing`、被暫停（`held_reason`）或世代不符 → `"skip"`；
  `needs_query` 為 true（上一次送出後沒收到結果或記錄結果前當掉）→ 改成 `issuing`（不算一次
  送出）、回 `"query"`；否則改成
  `issuing`、`attempts + 1`、`needs_query = true`，回 `"send"`。
- `record_issued`：寫號碼、隨機碼、`issued_at`、期別（開立日）、以 `issued_at` 重算存證期限、
  作廢期限；寫事件 `invoice.issued` 並排入回呼子專案 2 的 `einvoice.callback`。號碼已用在
  同一期別的另一張有效發票時（號碼在公司＋期別內唯一，裁定 T7-c1）不寫號碼、
  `last_error_code = "duplicate_number"`、改為 `rejected` 等人處理，不發事件（`needs_query` 留著，
  之後重送一律先查詢）。開出號碼後處理等待這張發票的退回
  （`adjustments.process_waiting`，Task 5）。
- `record_failure`：`retryable` → 回到 `queued`、`needs_query = false`（工作退避重試；從查詢段
  開始的這次保留 `needs_query = true`）；
  `ambiguous` → 維持 `issuing`、`needs_query = true`（下一次先查詢）；`rejected`、
  `unsupported` → `rejected`。`last_error_message` 先遮蔽設定中的密鑰與載具號碼再截斷。
- `to_issue_request`：只在交易外、送出前一刻解開載具號碼；結果不放進命令結果、收據或日誌。

RelateNumber 是發票 id 16 位元組的 Base32（大寫英文與數字、不補 `=`，26 字）：綠界查詢文件的
上限是 30 字，32 碼十六進位放不下（Task 4 查證）。由 id 決定、不另外儲存。
"""

import base64
import uuid
from collections.abc import Iterable
from datetime import date
from decimal import Decimal

from pydantic import SecretStr
from sqlalchemy import text
from sqlmodel import Session, select

from src.config.settings import Settings
from src.modules.einvoice import events
from src.modules.einvoice.entity import EinvoiceLineRow, EinvoiceRow
from src.modules.einvoice.periods import invoice_period, store_deadline, taipei_date, void_deadline
from src.modules.einvoice.providers.base import IssueLine, IssueRequest, IssueResult, ProviderError
from src.modules.einvoice.request_mapping import MSG_CARRIER_UNREADABLE
from src.platform import audit, jobs, redact, secretbox
from src.platform.context import CommandContext

ISSUE_KIND = "einvoice.issue"
QUERY_KIND = "einvoice.query"
CALLBACK_KIND = "einvoice.callback"
SEND, QUERY, SKIP = "send", "query", "skip"
# 載具號碼要解開送出的載具類型（會員載具沒有號碼）
CARRIERS_WITH_ID = ("3J0002", "CQ0001")
LINE_UNIT = "個"
_CENT = Decimal("0.01")
MSG_DUPLICATE = (
    "加值中心回傳的發票號碼 {number} 已經用在另一張發票，系統沒有記下這個號碼。"
    "請聯絡加值中心確認這張發票的號碼。"
)


def relate_number(invoice_id: uuid.UUID) -> str:
    """送給加值中心的 RelateNumber（26 字，見模組說明）。"""
    return base64.b32encode(invoice_id.bytes).decode("ascii").rstrip("=")


def issue_key(invoice_id: uuid.UUID, generation: int, attempt: int, step: str) -> str:
    """送出工作兩段系統命令的冪等 key（最長約 64 字，符合 `[A-Za-z0-9_.:-]{1,100}`）。"""
    return f"{ISSUE_KIND}:{invoice_id}:{generation}:{attempt}:{step}"


def callback_key(op: str, request_id: int, number: str) -> str:
    return f"{CALLBACK_KIND}:{op}:{request_id}:{number}"


def stalled_jobs(db: Session, company_id: uuid.UUID, keys: Iterable[str]) -> set[str]:
    """`keys`（送出工作的 `dedup_key`，含世代）中已停止重試的：工作 `dead` 或不存在。需要處理
    清單（開立、作廢、註銷、折讓作廢卡住）與「重新送出作廢」的命令共用。"""
    wanted = list(dict.fromkeys(keys))
    if not wanted:
        return set()
    alive = {
        key
        for (key,) in db.execute(
            text(
                "SELECT dedup_key FROM bg_job WHERE company_id = :c AND dedup_key = ANY(:k)"
                " AND status <> 'dead'"
            ),
            {"c": company_id, "k": wanted},
        ).all()
    }
    return {key for key in wanted if key not in alive}


def lock_invoice(ctx: CommandContext, invoice_id: uuid.UUID) -> EinvoiceRow | None:
    """鎖住這家公司的發票列（FOR UPDATE，讀最新的值）；別家公司或不存在時回 None。"""
    company = ctx.require_workspace()
    return ctx.db.execute(
        select(EinvoiceRow)
        .where(EinvoiceRow.company_id == company.id, EinvoiceRow.id == invoice_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def touch(ctx: CommandContext, inv: EinvoiceRow) -> None:
    inv.updated_at = ctx.now
    inv.row_version += 1
    ctx.db.add(inv)


def _note(ctx: CommandContext, inv: EinvoiceRow, before: str) -> None:
    changes = {"status": {"from": before, "to": inv.status}} if before != inv.status else {}
    audit.note(ctx, target_kind="einvoice", target_id=str(inv.id), changes=changes or None)


# --- 排入 ---------------------------------------------------------------------------------


def enqueue_issue(ctx: CommandContext, inv: EinvoiceRow) -> None:
    inv.send_generation += 1
    ctx.db.add(inv)
    ctx.db.flush()
    generation = inv.send_generation
    jobs.enqueue(
        ctx,
        ISSUE_KIND,
        {"company_id": str(inv.company_id), "invoice_id": str(inv.id), "generation": generation},
        dedup_key=f"{ISSUE_KIND}:{inv.id}:{generation}",
    )


def enqueue_callback(
    ctx: CommandContext,
    request_id: int,
    op: str,
    number: str,
    day: date,
    result: str | None = None,
) -> None:
    """排入回呼子專案 2 的工作（`op`：`issued|voided|adjusted`）。"""
    jobs.enqueue(
        ctx,
        CALLBACK_KIND,
        {
            "company_id": str(ctx.require_workspace().id),
            "request_id": request_id,
            "op": op,
            "number": number,
            "date": day.isoformat(),
            "result": result,
        },
        dedup_key=callback_key(op, request_id, number),
    )


# --- 開始段 -------------------------------------------------------------------------------


def begin(ctx: CommandContext, invoice_id: uuid.UUID, generation: int) -> str:
    inv = lock_invoice(ctx, invoice_id)
    if inv is None or inv.send_generation != generation or inv.status not in ("queued", "issuing"):
        return SKIP
    if inv.status == "queued" and inv.held_reason is not None:
        return SKIP
    before = inv.status
    if inv.needs_query:
        # 可能已經開出：先查詢。重新送出時（queued）先改回 issuing，結果段才會記下結果
        if inv.status == "queued":
            inv.status = "issuing"
            touch(ctx, inv)
            ctx.db.flush()
            _note(ctx, inv, before)
        return QUERY
    inv.status = "issuing"
    inv.attempts += 1
    inv.needs_query = True
    touch(ctx, inv)
    ctx.db.flush()
    _note(ctx, inv, before)
    return SEND


# --- 結果段 -------------------------------------------------------------------------------


def _number_taken(ctx: CommandContext, inv: EinvoiceRow, number: str, period: str) -> bool:
    """同一期別已有另一張有效發票用了這個號碼（號碼在公司＋期別內唯一，裁定 T7-c1）。"""
    other = ctx.db.execute(
        select(EinvoiceRow.id)
        .where(
            EinvoiceRow.company_id == inv.company_id,
            EinvoiceRow.period == period,
            EinvoiceRow.number == number,
            EinvoiceRow.id != inv.id,
            EinvoiceRow.status != "withdrawn",
        )
        .limit(1)
    ).first()
    return other is not None


def record_issued(ctx: CommandContext, inv: EinvoiceRow, result: IssueResult) -> None:
    issued_on = taipei_date(result.issued_at)
    period = invoice_period(issued_on)
    if _number_taken(ctx, inv, result.number, period):
        inv.status = "rejected"
        inv.last_error_code = "duplicate_number"
        inv.last_error_message = MSG_DUPLICATE.format(number=result.number)
        touch(ctx, inv)
        ctx.db.flush()
        return
    inv.number = result.number
    inv.random_number = result.random_number
    inv.issued_at = result.issued_at
    inv.period = period
    inv.issue_api = result.api
    inv.recorded_at = ctx.now
    inv.store_deadline_at = store_deadline(result.issued_at, inv.kind)  # type: ignore[arg-type]
    inv.void_deadline_at = void_deadline(period)
    inv.status = "issued"
    inv.needs_query = False
    inv.held_reason = None
    inv.last_error_code = None
    inv.last_error_message = None
    touch(ctx, inv)
    ctx.db.flush()
    events.emit_issued(ctx, inv)
    if inv.request_id is not None:
        enqueue_callback(ctx, inv.request_id, "issued", result.number, issued_on)
        # 等待這張發票的退回（調整請求，裁定 R-13）：以現在的日期判斷作廢或折讓
        from src.modules.einvoice import adjustments

        adjustments.process_waiting(ctx, inv)


def mask(ctx: CommandContext, message: str, secrets: Iterable[str] = ()) -> str:
    """給人看的錯誤訊息：遮蔽設定中的密鑰與 `secrets`（例如載具號碼）後截斷。"""
    hidden = [*redact.settings_secrets(ctx.settings), *secrets]
    return redact.redact(message, hidden)[: redact.ERROR_MAX]


def failure_state(err: ProviderError, step: str) -> tuple[str, bool]:
    """作廢、註銷、折讓共用的失敗處理（Task 5）：回傳（紀錄的狀態, needs_query）。規則同
    `record_failure`：`retryable` → `queued`（從查詢段開始的保留 `needs_query`）；`ambiguous` →
    `issuing` 且 `needs_query`；其他 → `rejected`。"""
    if err.kind == "retryable":
        return "queued", step == QUERY
    if err.kind == "ambiguous":
        return "issuing", True
    return "rejected", False


def record_failure(
    ctx: CommandContext,
    inv: EinvoiceRow,
    err: ProviderError,
    *,
    secrets: Iterable[str] = (),
    step: str = SEND,
) -> None:
    """`step` 是這次從哪一段開始：`query`（先前送出沒有確定結果）時即使 `retryable` 也保留
    `needs_query`，下一次仍先查詢。"""
    inv.last_error_code = err.code
    inv.last_error_message = mask(ctx, err.message, secrets)
    if err.kind == "retryable":
        inv.status = "queued"
        inv.needs_query = step == QUERY
    elif err.kind == "ambiguous":
        inv.status = "issuing"
        inv.needs_query = True
    else:
        inv.status = "rejected"
        inv.needs_query = False
    touch(ctx, inv)
    ctx.db.flush()


def finish(
    ctx: CommandContext,
    invoice_id: uuid.UUID,
    outcome: IssueResult | ProviderError,
    secrets: Iterable[str] = (),
    step: str = SEND,
) -> str | None:
    """結果段：發票必須仍是 `issuing`（開始段之後只有這個工作會改它）。"""
    inv = lock_invoice(ctx, invoice_id)
    if inv is None or inv.status != "issuing":
        return None
    before = inv.status
    if isinstance(outcome, IssueResult):
        record_issued(ctx, inv, outcome)
    else:
        record_failure(ctx, inv, outcome, secrets=secrets, step=step)
    _note(ctx, inv, before)
    return str(inv.id)


def record_stored(ctx: CommandContext, invoice_id: uuid.UUID) -> str | None:
    """加值中心已上傳大平台：`issued` → `stored`。作廢或註銷處理中收到的存證確認只記下
    `stored_at`（作廢被退件回到已開立時依它回到 `stored`，T5 M-5）。"""
    inv = lock_invoice(ctx, invoice_id)
    if inv is None:
        return None
    if inv.status in ("void_pending", "cancel_pending") and inv.stored_at is None:
        inv.stored_at = ctx.now
        touch(ctx, inv)
        ctx.db.flush()
        return str(inv.id)
    if inv.status != "issued":
        return None
    inv.status = "stored"
    inv.stored_at = ctx.now
    touch(ctx, inv)
    ctx.db.flush()
    _note(ctx, inv, "issued")
    return str(inv.id)


# --- 送出前 -------------------------------------------------------------------------------


def to_issue_request(db: Session, settings: Settings, inv: EinvoiceRow) -> IssueRequest:
    """組出送給加值中心的請求（交易外、送出前一刻呼叫）。載具號碼解不開時拋 `rejected`。"""
    lines = db.execute(
        select(EinvoiceLineRow)
        .where(EinvoiceLineRow.invoice_id == inv.id)
        .order_by(EinvoiceLineRow.seq)  # type: ignore[arg-type]
    ).scalars()
    carrier: SecretStr | None = None
    if inv.carrier_id_enc and inv.carrier_type in CARRIERS_WITH_ID:
        try:
            carrier = SecretStr(
                secretbox.decrypt_text(settings, secretbox.CARRIER_ID, inv.carrier_id_enc)
            )
        except secretbox.DecryptError:
            raise ProviderError("rejected", "carrier_invalid", MSG_CARRIER_UNREADABLE) from None
    return IssueRequest(
        relate_number=relate_number(inv.id),
        kind=inv.kind,  # type: ignore[arg-type]
        buyer_tax_id=inv.buyer_tax_id,
        buyer_name=inv.buyer_name,
        buyer_email=inv.buyer_email,
        buyer_address=inv.buyer_address,
        carrier_type=inv.carrier_type,
        carrier_id=carrier,
        donate_npoban=inv.donate_npoban,
        print_mark=inv.print_mark,
        tax_type=inv.tax_type,
        zero_tax_reason=inv.zero_tax_reason,
        customs_clearance_mark=inv.customs_clearance_mark,
        sales_amount=inv.sales_amount,
        zero_tax_sales_amount=inv.zero_tax_sales_amount,
        free_tax_sales_amount=inv.free_tax_sales_amount,
        tax_amount=inv.tax_amount,
        total_amount=inv.total_amount,
        lines=[
            IssueLine(
                seq=line.seq,
                description=line.description,
                qty=Decimal(line.qty),
                unit=LINE_UNIT,
                unit_price=(Decimal(line.unit_price_minor) / 100).quantize(_CENT),
                amount=line.amount,
                tax_type=line.tax_type,  # type: ignore[arg-type]
                remark=line.remark,
            )
            for line in lines
        ],
        remark=inv.remark,
    )
