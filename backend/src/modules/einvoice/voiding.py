"""發票的作廢與註銷重開（細部設計 §5.6；Task 5）。

紀錄在 `einvoice_void`（`kind = void|cancel`、原因必填），送出工作沿用 Task 3 的三段模式
（開始 → 交易外呼叫加值中心 → 記錄結果，`needs_query` 表示上一次送出沒有確定結果、下一次先查詢）：

- `request(ctx, inv, kind=…, reason=…)`：呼叫端已鎖住發票、檢查過規則。寫入作廢紀錄
  （`queued`），發票改成 `void_pending`／`cancel_pending`，排入 `einvoice.void`／
  `einvoice.cancel`（payload 只有 id 與世代，`dedup_key` 含世代）。
- `begin`：先鎖發票、再鎖作廢紀錄（與命令同一個順序）；紀錄不是 `queued|issuing` 或世代不符 →
  `skip`；`needs_query` → `query`（不算一次送出）；要送出時已不在作廢期間
  （`adjust.void_window_open`，按月申報另看月份）→ 不送出
  （`void_deadline_passed`：退回觸發的改為 `withdrawn` 並重新判斷成折讓，使用者的改為
  `rejected`），回 `skip`；否則 `issuing`、`attempts + 1`、`needs_query = true` → `send`。
- `finish`：成功 → `record_done`；`retryable` → 紀錄回到 `queued`；`ambiguous` → 維持
  `issuing`、`needs_query`；`rejected|unsupported` → 與過了作廢期限同一條路（`_fall_back`，
  SP4 最終審查 I-1）：使用者的作廢或註銷紀錄 `rejected`（需要處理清單列出），退回觸發的作廢
  改為 `withdrawn` 並改開全額折讓；發票回到原本的 `issued`（有 `stored_at` 時 `stored`），
  錯誤訊息寫在作廢紀錄與發票上，並喚醒等待這張發票的退回（`adjustments.process_waiting`）。
- `record_done`（作廢日是記錄當下的臺灣日期）：
  - 作廢：發票 `voided`、事件 `invoice.voided`；訂金發票回呼 `invoice_voided`；由退回
    （`adjustment` 請求）觸發時回呼 `invoice_adjusted(調整請求, "voided", 號碼, 日期)` 與
    `invoice_voided(原開立請求, 號碼)`；通路彙總發票（`platform_periodic`）也回呼 `invoice_voided`
    （裁定 T7-c3）。
  - 註銷：發票 `cancelled`，同一交易建立 `purpose = "reissue"` 的新發票（套用 `corrections`，
    `reissued_from_id`／`reissued_to_id` 互相連結，通路欄位與來源照抄）並排入開立；事件
    `invoice.cancelled`。新發票開立後照一般流程以同一個請求回呼 `invoice_issued`。
    加值中心不支援註銷（`capabilities().cancel_for_reissue` 為 False，例如綠界）時送的是一般
    作廢，紀錄的 `kind` 仍是 `cancel`（由 `jobs` 決定呼叫哪一個）。
- `validate_corrections`：註銷重開要更正的欄位；載具號碼加密後才存進紀錄，不保存原文。
- `retry(ctx, inv)`（`einvoice.void.retry`，SP4 最終審查 I-1）：送出工作已停止重試（`dead`，
  `stalled`）的作廢或註銷以新的世代重新排入；`needs_query` 保留，先查詢再決定是否重送。
"""

import uuid
from typing import Any

from sqlmodel import Session, select

from src.core.problem import Problem
from src.modules.company import tax_id as tax_ids
from src.modules.einvoice import adjust, events, issuing
from src.modules.einvoice.entity import (
    EinvoiceLineRow,
    EinvoiceRow,
    EinvoiceSettingRow,
    EinvoiceVoidRow,
)
from src.modules.einvoice.periods import store_deadline, taipei_date
from src.modules.einvoice.providers.base import ProviderAck, ProviderError, VoidRequest
from src.modules.einvoice.request_mapping import (
    Delivery,
    Rejected,
    b2b_delivery_problem,
    fit_lines,
    resolve_delivery,
)
from src.platform import audit, jobs, secretbox
from src.platform.context import CommandContext

VOID_KIND = "einvoice.void"
CANCEL_KIND = "einvoice.cancel"
RETRY_ACTION = "einvoice.void.retry"
JOB_KINDS = {"void": VOID_KIND, "cancel": CANCEL_KIND}
PENDING = {"void": "void_pending", "cancel": "cancel_pending"}
CORRECTION_KEYS = (
    "buyer_tax_id",
    "buyer_name",
    "buyer_email",
    "buyer_address",
    "carrier_type",
    "carrier_id",
    "npoban",
)
_TEXT_MAX = 200
DEADLINE_PASSED = "void_deadline_passed"
MSG_DEADLINE_PASSED = "已經過了這張發票的作廢期限（跨期），沒有送出作廢；請改開全額折讓單。"
MSG_NOT_STALLED = "這張發票的作廢或註銷仍在處理中（或已經有結果），不需要重新送出"


def job_key(kind: str, void_id: uuid.UUID, generation: int, attempt: int, step: str) -> str:
    return f"{JOB_KINDS[kind]}:{void_id}:{generation}:{attempt}:{step}"


def lock_void(ctx: CommandContext, void_id: uuid.UUID) -> EinvoiceVoidRow | None:
    company = ctx.require_workspace()
    return ctx.db.execute(
        select(EinvoiceVoidRow)
        .where(EinvoiceVoidRow.company_id == company.id, EinvoiceVoidRow.id == void_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _touch(ctx: CommandContext, row: EinvoiceVoidRow) -> None:
    row.updated_at = ctx.now
    row.row_version += 1
    ctx.db.add(row)


def _lock_pair(
    ctx: CommandContext, void_id: uuid.UUID
) -> tuple[EinvoiceRow, EinvoiceVoidRow] | None:
    """先鎖發票、再鎖作廢紀錄（發票 id 寫入後不變，先不加鎖讀出來）。"""
    company = ctx.require_workspace()
    invoice_id = ctx.db.execute(
        select(EinvoiceVoidRow.invoice_id).where(
            EinvoiceVoidRow.company_id == company.id, EinvoiceVoidRow.id == void_id
        )
    ).scalar_one_or_none()
    if invoice_id is None:
        return None
    inv = issuing.lock_invoice(ctx, invoice_id)
    row = lock_void(ctx, void_id)
    if inv is None or row is None:
        return None
    return inv, row


def _note(ctx: CommandContext, inv: EinvoiceRow, before: str, **extra: Any) -> None:
    changes: dict[str, Any] = dict(extra)
    if before != inv.status:
        changes["status"] = {"from": before, "to": inv.status}
    audit.note(ctx, target_kind="einvoice", target_id=str(inv.id), changes=changes or None)


# --- 申請 ---------------------------------------------------------------------------------


def dedup_key(row: EinvoiceVoidRow) -> str:
    """目前這一世代的送出工作的 `dedup_key`。"""
    return f"{JOB_KINDS[row.kind]}:{row.id}:{row.send_generation}"


def enqueue(ctx: CommandContext, row: EinvoiceVoidRow) -> None:
    row.send_generation += 1
    ctx.db.add(row)
    ctx.db.flush()
    jobs.enqueue(
        ctx,
        JOB_KINDS[row.kind],
        {
            "company_id": str(row.company_id),
            "void_id": str(row.id),
            "generation": row.send_generation,
        },
        dedup_key=dedup_key(row),
    )


def stalled(db: Session, row: EinvoiceVoidRow) -> bool:
    """還沒有結果（`queued|issuing`）而送出工作已停止重試（`dead` 或不存在）。"""
    if row.status not in ("queued", "issuing"):
        return False
    return bool(issuing.stalled_jobs(db, row.company_id, [dedup_key(row)]))


def retry(ctx: CommandContext, inv: EinvoiceRow) -> EinvoiceVoidRow:
    """重新送出停止重試的作廢或註銷（呼叫端已鎖住發票；SP4 最終審查 I-1）：以新的世代排入，
    `needs_query` 保留，上一次可能已送出的會先查詢、不會重送。"""
    company = ctx.require_workspace()
    void_id = ctx.db.execute(
        select(EinvoiceVoidRow.id)
        .where(
            EinvoiceVoidRow.company_id == company.id,
            EinvoiceVoidRow.invoice_id == inv.id,
            EinvoiceVoidRow.status.in_(("queued", "issuing")),  # type: ignore[attr-defined]
        )
        .order_by(EinvoiceVoidRow.created_at.desc(), EinvoiceVoidRow.id.desc())  # type: ignore[attr-defined]
        .limit(1)
    ).scalar_one_or_none()
    row = lock_void(ctx, void_id) if void_id is not None else None
    if row is None or inv.status != PENDING[row.kind] or not stalled(ctx.db, row):
        raise Problem(409, "void_status", MSG_NOT_STALLED)
    _touch(ctx, row)
    enqueue(ctx, row)
    audit.note(
        ctx,
        target_kind="einvoice",
        target_id=str(inv.id),
        changes={"void_id": str(row.id), "send_generation": row.send_generation},
    )
    return row


def request(
    ctx: CommandContext,
    inv: EinvoiceRow,
    *,
    kind: str,
    reason: str,
    request_id: int | None = None,
    corrections: dict[str, Any] | None = None,
    note: bool = False,
) -> EinvoiceVoidRow:
    """寫入作廢或註銷紀錄並排入送出（呼叫端已鎖住發票並檢查過規則）。`note`：寫這個命令的稽核
    目標（使用者的作廢命令）；在子專案 2 的命令內（退回過帳）不寫，稽核目標仍是那張單據。"""
    before = inv.status
    row = EinvoiceVoidRow(
        company_id=inv.company_id,
        invoice_id=inv.id,
        kind=kind,
        reason=reason,
        requested_by=ctx.account.id if ctx.account is not None else None,
        request_id=request_id,
        corrections=corrections,
        status="queued",
        store_deadline_at=store_deadline(ctx.now, inv.kind),  # type: ignore[arg-type]
        created_at=ctx.now,
        updated_at=ctx.now,
    )
    ctx.db.add(row)
    inv.status = PENDING[kind]
    issuing.touch(ctx, inv)
    ctx.db.flush()
    enqueue(ctx, row)
    if note:
        _note(ctx, inv, before, reason=reason)
    return row


# --- 開始段 -------------------------------------------------------------------------------


def begin(ctx: CommandContext, void_id: uuid.UUID, generation: int) -> str:
    pair = _lock_pair(ctx, void_id)
    if pair is None:
        return issuing.SKIP
    inv, row = pair
    if row.send_generation != generation or row.status not in ("queued", "issuing"):
        return issuing.SKIP
    if row.needs_query:
        if row.status == "queued":
            row.status = "issuing"
            _touch(ctx, row)
            ctx.db.flush()
        return issuing.QUERY
    if not adjust.void_window_open(ctx.db, inv, ctx.now):
        _deadline_passed(ctx, inv, row)
        return issuing.SKIP
    row.status = "issuing"
    row.attempts += 1
    row.needs_query = True
    _touch(ctx, row)
    ctx.db.flush()
    return issuing.SEND


def _restore(ctx: CommandContext, inv: EinvoiceRow, row: EinvoiceVoidRow) -> None:
    """作廢或註銷沒有完成：發票回到原本的已開立狀態（修正回合 M-4）。由退回觸發的作廢改開全額
    折讓（`redo_sale_part`，裁定：過了作廢期限與被加值中心退件走同一條路），之後處理其他等待這張
    發票的退回（`adjustments.process_waiting`）。"""
    from src.modules.einvoice import adjustments

    if inv.status == PENDING[row.kind]:
        inv.status = "stored" if inv.stored_at is not None else "issued"
        inv.last_error_code = row.last_error_code
        inv.last_error_message = row.last_error_message
        issuing.touch(ctx, inv)
        ctx.db.flush()
    if row.request_id is not None:
        from src.modules.erp.invoice_requests import InvoiceRequestRow

        # 這筆退回在這張發票上的部分直接重做成全額折讓（不能看 has_records：同一筆退回在訂金
        # 發票上的折讓仍然有效，修正回合 2 RI-1）；先重做，之後的 process_waiting 會看到這筆
        # 請求已有紀錄而略過它。
        request = ctx.db.get(InvoiceRequestRow, row.request_id)
        if request is not None and request.status == "accepted":
            adjustments.redo_sale_part(ctx, request, inv)
    if inv.status in adjust.VOIDABLE_STATUSES:
        adjustments.process_waiting(ctx, inv)


def _fall_back(
    ctx: CommandContext, inv: EinvoiceRow, row: EinvoiceVoidRow, code: str, message: str
) -> None:
    """作廢或註銷不會完成（`code`、`message` 寫在紀錄與發票上）：由退回觸發的作廢改為
    `withdrawn`（改開全額折讓，見 `_restore`），使用者的作廢或註銷改為 `rejected`，請人處理
    （需要處理清單的 `void_rejected`）。發票回到已開立。"""
    row.needs_query = False
    row.last_error_code = code
    row.last_error_message = message
    row.status = "withdrawn" if row.request_id is not None else "rejected"
    _touch(ctx, row)
    ctx.db.flush()
    _restore(ctx, inv, row)


def _deadline_passed(ctx: CommandContext, inv: EinvoiceRow, row: EinvoiceVoidRow) -> None:
    """送出前已過作廢期限（例如期末申請、加值中心不通、重試到下一期，修正回合 M-7）：不送出。"""
    _fall_back(ctx, inv, row, DEADLINE_PASSED, MSG_DEADLINE_PASSED)


def to_void_request(inv: EinvoiceRow, row: EinvoiceVoidRow) -> VoidRequest:
    assert inv.number is not None and inv.issued_at is not None
    return VoidRequest(
        relate_number=issuing.relate_number(inv.id),
        kind=inv.kind,  # type: ignore[arg-type]
        number=inv.number,
        issued_on=taipei_date(inv.issued_at),
        reason=row.reason,
        issued_via=inv.issue_api,
    )


# --- 結果段 -------------------------------------------------------------------------------


def finish(
    ctx: CommandContext,
    void_id: uuid.UUID,
    outcome: ProviderAck | ProviderError,
    step: str = issuing.SEND,
) -> str | None:
    pair = _lock_pair(ctx, void_id)
    if pair is None:
        return None
    inv, row = pair
    if row.status != "issuing":
        return None
    before = inv.status
    if isinstance(outcome, ProviderAck):
        record_done(ctx, inv, row)
    else:
        status, needs_query = issuing.failure_state(outcome, step)
        message = issuing.mask(ctx, outcome.message)
        if status == "rejected":
            _fall_back(ctx, inv, row, outcome.code, message)
        else:
            row.status = status
            row.needs_query = needs_query
            row.last_error_code = outcome.code
            row.last_error_message = message
            _touch(ctx, row)
            ctx.db.flush()
    _note(ctx, inv, before)
    return str(row.id)


def record_done(ctx: CommandContext, inv: EinvoiceRow, row: EinvoiceVoidRow) -> None:
    day = taipei_date(ctx.now)
    row.status = "done"
    row.done_at = ctx.now
    row.needs_query = False
    row.last_error_code = None
    row.last_error_message = None
    _touch(ctx, row)
    assert inv.number is not None
    if row.kind == "void":
        inv.status = "voided"
        issuing.touch(ctx, inv)
        ctx.db.flush()
        events.emit_voided(ctx, inv, day)
        if inv.request_id is None:
            return
        if row.request_id is not None:
            issuing.enqueue_callback(ctx, row.request_id, "adjusted", inv.number, day, "voided")
            issuing.enqueue_callback(ctx, inv.request_id, "voided", inv.number, day)
        elif inv.request_kind in ("deposit", "platform_periodic"):
            issuing.enqueue_callback(ctx, inv.request_id, "voided", inv.number, day)
        # 作廢期間進來、在等這張發票的退回：現在處理（發票已作廢，會建出待處理的紀錄讓人看到，
        # 修正回合 2 RM-2）
        from src.modules.einvoice import adjustments

        adjustments.process_waiting(ctx, inv)
        return
    inv.status = "cancelled"
    issuing.touch(ctx, inv)
    ctx.db.flush()  # 舊的先改成 cancelled，「同一來源只有一張有效發票」的索引才放得下新的
    if inv.request_kind == "platform_periodic" and inv.request_id is not None:
        # 通路彙總發票：舊號碼已失效（裁定 T7-c3）；新號碼開出後以 issued 回呼記下，子專案 2
        # 只在號碼仍是舊號碼時才清掉，所以兩個回呼誰先到都對
        issuing.enqueue_callback(ctx, inv.request_id, "voided", inv.number, day)
    new = reissue(ctx, inv, row)
    inv.reissued_to_id = new.id
    ctx.db.add(inv)
    ctx.db.flush()
    events.emit_cancelled(ctx, inv, new, day)


# --- 註銷重開 -----------------------------------------------------------------------------


def _text(value: object, what: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > _TEXT_MAX:
        raise Problem(422, "payload_invalid", f"{what}的格式不正確")
    return value.strip() or None


def _delivery_content(inv: EinvoiceRow, fields: dict[str, Any]) -> dict[str, Any]:
    """原發票的買方與交付方式套上更正後，給 `resolve_delivery` 的內容。"""
    return {
        "buyer_name": fields.get("buyer_name", inv.buyer_name),
        "buyer_email": fields.get("buyer_email", inv.buyer_email),
        "buyer_address": fields.get("buyer_address", inv.buyer_address),
        "npoban": fields.get("npoban", inv.donate_npoban),
        "carrier_type": fields.get("carrier_type", inv.carrier_type),
        "carrier_id_enc": fields.get("carrier_id_enc", inv.carrier_id_enc),
        "want_paper": inv.print_mark and "carrier_type" not in fields and "npoban" not in fields,
    }


def validate_corrections(ctx: CommandContext, inv: EinvoiceRow, raw: object) -> dict[str, Any]:
    """註銷重開的更正欄位 → 存進作廢紀錄的 `corrections`（載具號碼存密文 `carrier_id_enc`）。"""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict) or not set(raw) <= set(CORRECTION_KEYS):
        raise Problem(422, "payload_invalid", "更正的欄位不正確")
    out: dict[str, Any] = {}
    if "buyer_tax_id" in raw:
        tax_id = _text(raw["buyer_tax_id"], "買方統編")
        if tax_id is not None:
            try:
                tax_ids.validate(tax_id)
            except Problem:
                raise Problem(
                    422, "payload_invalid", f"買方統編 {tax_id} 的檢查碼不正確，請確認後再送出"
                ) from None
        out["buyer_tax_id"] = tax_id
    for key, what in (
        ("buyer_name", "買方名稱"),
        ("buyer_email", "買方 Email"),
        ("buyer_address", "買方地址"),
        ("carrier_type", "載具類型"),
        ("npoban", "捐贈碼"),
    ):
        if key in raw:
            out[key] = _text(raw[key], what)
    if "carrier_id" in raw:
        plain = _text(raw["carrier_id"], "載具號碼")
        out["carrier_id_enc"] = (
            secretbox.encrypt_text(ctx.settings, secretbox.CARRIER_ID, plain) if plain else None
        )
    if out.get("buyer_tax_id", inv.buyer_tax_id) is None:
        setting = ctx.db.get(EinvoiceSettingRow, inv.company_id)
        assert setting is not None
        try:
            resolve_delivery(_delivery_content(inv, out), setting, ctx.settings)
        except Rejected as problem:
            raise Problem(422, "payload_invalid", problem.message) from None
    else:
        problem = _b2b_problem(inv, out)
        if problem is not None:
            raise Problem(422, "payload_invalid", problem.message)
    return out


def _b2b_problem(inv: EinvoiceRow, fields: dict[str, Any]) -> Rejected | None:
    """重開成有統編的發票時的交付方式（Task 7：組發票時就檢查，`b2b_delivery_problem`）；要不要
    紙本依原發票的列印註記（改了載具或捐贈碼時不要，裁定 T7-c4）。"""
    return b2b_delivery_problem(
        name=fields.get("buyer_name", inv.buyer_name),
        address=fields.get("buyer_address", inv.buyer_address),
        email=fields.get("buyer_email", inv.buyer_email),
        paper=_delivery_content(inv, fields)["want_paper"],
    )


def reissue(ctx: CommandContext, inv: EinvoiceRow, row: EinvoiceVoidRow) -> EinvoiceRow:
    """以 `purpose = "reissue"` 建立新發票並排入開立（同一交易；原發票已改成 cancelled）。"""
    from src.modules.einvoice.handler import held_reason

    fields = dict(row.corrections or {})
    setting = ctx.db.get(EinvoiceSettingRow, inv.company_id)
    assert setting is not None
    buyer_tax_id = fields.get("buyer_tax_id", inv.buyer_tax_id)
    kind = "b2b" if buyer_tax_id else "b2c"
    problem: Rejected | None = None
    delivery = Delivery(None, None, None, "N")
    if kind == "b2c":
        try:
            delivery = resolve_delivery(_delivery_content(inv, fields), setting, ctx.settings)
        except Rejected as err:
            problem = err
            delivery = Delivery(inv.carrier_type, inv.carrier_id_enc, inv.donate_npoban, "N")
    else:
        problem = _b2b_problem(inv, fields)
        paper = _delivery_content(inv, fields)["want_paper"]
        delivery = Delivery(None, None, None, "Y" if paper else "N")
    if kind == "b2b":
        sales, tax_amount = inv.taxable_net, inv.taxable_tax
    else:
        sales, tax_amount = inv.taxable_net + inv.taxable_tax, 0
    new_id = uuid.uuid4()
    new = EinvoiceRow(
        id=new_id,
        company_id=inv.company_id,
        origin=inv.origin,
        provider=setting.provider,
        purpose="reissue",
        request_id=inv.request_id,
        request_kind=inv.request_kind,
        source_kind=inv.source_kind,
        source_id=inv.source_id,
        source_seq=inv.source_seq,
        source_doc_no=inv.source_doc_no,
        channel_account_id=inv.channel_account_id,
        channel_order_no=inv.channel_order_no,
        kind=kind,
        exchange_mode=inv.exchange_mode,
        buyer_tax_id=buyer_tax_id,
        buyer_name=fields.get("buyer_name", inv.buyer_name),
        buyer_email=fields.get("buyer_email", inv.buyer_email),
        buyer_address=fields.get("buyer_address", inv.buyer_address),
        carrier_type=delivery.carrier_type,
        carrier_id_enc=delivery.carrier_id_enc,
        donate_npoban=delivery.donate_npoban,
        print_mark=delivery.print_mark == "Y",
        tax_type=inv.tax_type,
        zero_tax_reason=inv.zero_tax_reason,
        customs_clearance_mark=inv.customs_clearance_mark,
        sales_amount=sales,
        zero_tax_sales_amount=inv.zero_tax_sales_amount,
        free_tax_sales_amount=inv.free_tax_sales_amount,
        tax_amount=tax_amount,
        total_amount=sales + tax_amount + inv.zero_tax_sales_amount + inv.free_tax_sales_amount,
        taxable_net=inv.taxable_net,
        taxable_tax=inv.taxable_tax,
        remark=inv.remark,
        status="rejected" if problem else "queued",
        store_deadline_at=store_deadline(ctx.now, kind),  # type: ignore[arg-type]
        last_error_code=problem.code if problem else None,
        last_error_message=problem.message if problem else None,
        reissued_from_id=inv.id,
        created_by=row.requested_by,
        created_at=ctx.now,
        updated_at=ctx.now,
    )
    if new.status == "queued":
        new.held_reason = held_reason(setting)
    ctx.db.add(new)
    ctx.db.flush()
    old_lines = list(
        ctx.db.execute(
            select(EinvoiceLineRow)
            .where(EinvoiceLineRow.invoice_id == inv.id)
            .order_by(EinvoiceLineRow.seq)  # type: ignore[arg-type]
        ).scalars()
    )
    lines = [
        EinvoiceLineRow(
            invoice_id=new_id,
            seq=line.seq,
            product_id=line.product_id,
            description=line.description,
            qty=line.qty,
            unit_price_minor=line.unit_price_minor,
            amount=line.amount,
            tax_type=line.tax_type,
            remark=line.remark,
        )
        for line in old_lines
    ]
    if kind != inv.kind:
        # B2C 明細是含稅額、B2B 是未稅額：依新的發票種類重新分攤
        targets = {"1": sales, "2": inv.zero_tax_sales_amount, "3": inv.free_tax_sales_amount}
        present = {line.tax_type for line in lines}
        lines = fit_lines(lines, {code: goal for code, goal in targets.items() if code in present})
    # 新發票列已寫入並由本交易持有（明細的 trigger 以 FOR SHARE 讀它），再寫明細
    issuing.lock_invoice(ctx, new_id)
    for line in lines:
        ctx.db.add(line)
    ctx.db.flush()
    if new.status == "queued" and new.held_reason is None:
        issuing.enqueue_issue(ctx, new)
    return new
