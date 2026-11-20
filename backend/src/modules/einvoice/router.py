"""電子發票的 HTTP（只在正式模式掛上；讀取 `einvoice:read`，需要啟用 einvoice 模組）。

- `GET /api/v1/einvoice/requests/{request_id}/status` → `InvoiceStatusView | null`
- `GET /api/v1/einvoice/by-source?source_kind=&source_id=` → `{items: [InvoiceStatusView]}`

`InvoiceStatusView` 的形狀：`{invoice_id, number, status, status_label, issued_on}`。

作廢、註銷重開與折讓（Task 5；`einvoice:void`，`If-Match-Record` 是發票或折讓的 `row_version`，
回 `{result: id}`）：
- `POST /api/v1/einvoice/invoices/{id}/void {reason, buyer_contacted?}`（`einvoice.void`）：原因空白
  422 `reason_required`；來自出貨單的發票 409 `invoice_void_use_return`（要退貨請開銷貨退回單）；
  訂金已扣抵到出貨發票的訂金發票 409 `invoice_void_deposit_applied`（裁定 R-30）；
  `adjust.can_void` 不行 409 `void_not_allowed`，`detail = {reason, alternative: {kind:
  "allowance", label: "改開全額折讓單"}}`；B2B 沒有 `buyer_contacted: true` 422 `payload_invalid`。
- `POST …/invoices/{id}/cancel-reissue {reason, buyer_contacted?, corrections: {buyer_tax_id?,
  buyer_name?, buyer_email?, buyer_address?, carrier_type?, carrier_id?, npoban?}}`
  （`einvoice.cancel_reissue`）：規則同作廢（`can_void`；已扣抵的訂金發票同樣 409
  `invoice_void_deposit_applied`；B2B 同樣要 `buyer_contacted: true`）。
- `POST …/invoices/{id}/allowances {reason, lines: [{description, qty, unit_price_minor,
  tax_type}]}`（`einvoice.allowance.create`，`source_kind = "manual"`）：超過剩餘可折讓額 422
  `allowance_exceeds`。
- `POST /api/v1/einvoice/allowances/{id}/void {reason, acknowledge_warning?}`
  （`einvoice.allowance.void`）：折讓不是已開立 409 `allowance_void_not_allowed`；折讓所屬的
  營業稅期已申報 409 `vat_period_filed`（`adjust.allowance_void_problem`，SP4 最終審查 I-2）；
  系統自動開立的折讓（`allowances.void_warning` 有值）沒帶 `acknowledge_warning: true` 時 409
  `allowance_void_warning`，訊息與 `detail.warning` 是提醒原文（SP6 使用者決定）。

手動開立、重新送出、修正與彙總發票草稿（Task 7；規則見 `manual`、`drafts`）：
- `POST /api/v1/einvoice/invoices {buyer_tax_id?, buyer_name?, buyer_email?, buyer_address?,
  price_includes_tax, lines: [{description, qty, unit_price_minor, tax_type}], carrier_type?,
  carrier_id?, npoban?, want_paper?, remark?}`（`einvoice.issue_manual`，`einvoice:issue`）→
  `{result: 發票 id}`。
- `GET …/manual-notes`（`einvoice:read`）→ `{notes: [白話提醒]}`：啟用會計時，手動開立的發票會自動
  入帳、第一張傳票過帳後開帳日不能再改（`manual.manual_notes`）；沒有會計時是空的。
- `POST …/invoices/{id}/retry {}`（`einvoice.retry`）、`PATCH …/invoices/{id} {buyer_tax_id?,
  buyer_name?, buyer_email?, buyer_address?, carrier_type?, carrier_id?, npoban?,
  zero_tax_reason?, customs_clearance_mark?}`（`einvoice.fix_rejected`）。
- `POST …/invoices/{id}/issue-draft {buyer_tax_id?, buyer_name?, buyer_email?, buyer_address?,
  remark?}`（`einvoice.draft.issue`）、`POST …/invoices/{id}/refresh-draft {}`
  （`einvoice.draft.refresh`，裁定 R-34）、`POST …/platform-requests/{request_id}/rebuild-draft {}`
  （`einvoice.draft.rebuild`，彙總發票作廢或草稿撤回後依目前的結算單據重建，Task 13 c1）。
- `POST /api/v1/einvoice/allowances/{id}/resolve {outcome: "issued"|"not_issued", reason,
  provider_allowance_no?, issued_on?}`（`einvoice.allowance.resolve`）、
  `POST …/allowances/{id}/resolve-void {outcome: "voided"|"not_voided", reason, voided_on?}`
  （`einvoice.allowance.resolve_void`）：人工確認 `allowance_unconfirmed`、
  `allowance_void_unconfirmed`（`einvoice:void`；不是那個狀態 409 `allowance_status`）。
- `POST …/invoices/{id}/retry-void {}`（`einvoice.void.retry`）、`POST …/allowances/{id}/retry-void
  {}`（`einvoice.allowance.void_retry`）：送出工作已停止重試（`dead`）的作廢、註銷或折讓作廢以
  新的世代重新排入（先查詢再決定是否重送；SP4 最終審查 I-1）。沒有卡住的 409 `void_status`／
  `allowance_status`。
以上帶發票或折讓 id 的命令都要 `If-Match-Record`。

需要處理、首頁卡片與證明聯（Task 13；`einvoice:read`，規則見 `attention`、`pdf`）：
- `GET /api/v1/einvoice/attention` → `{items: [{code, invoice_id, allowance_id, number,
  source_doc_no, title, next_step, deadline_at, request_id, actions}], count}`（`count` 是發票
  異常的不重複張數；`actions` 依角色計算，例如通路彙總的 `rebuild_draft`）。
- `GET /api/v1/einvoice/summary` → `{status, status_label, headline, attention_count, held_count,
  current_period, current_period_label}`。
- `GET /api/v1/einvoice/invoices/{id}/proof.pdf` → A4 證明聯；B2C 409 `not_b2b`；不是
  `issued|stored` 409 `invoice_status`。
- `POST …/invoices/{id}/allowances {reason, full: true}`：全額折讓，明細由後端依剩餘可折讓額組成
  （`allowances.full_lines`；`full` 與 `lines` 擇一）。
- `POST /verify` 也開放給 `einvoice:void`（註銷重開要驗載具）。

外部發票登錄（Task 10；`einvoice:register_external`，規則見 `external`、`backlog`）：
- `POST /api/v1/einvoice/external {invoice_no, invoice_date, external_kind, tax_type, total, net?,
  tax?, buyer_tax_id?, voided?, customs_clearance_mark?, zero_tax_reason?, reminder_id?}`
  （`einvoice.external.register`）→ `{result: 發票 id}`；同號碼已登錄 409 `invoice_no_taken`。
- `POST /api/v1/einvoice/backlog/store-sales {store_sale_ids}`
  （`einvoice.backlog.register_store_sales`）→ `result` 是補登的張數。
- CSV 匯入走共用的匯入框架（種類 `einvoice_external`，`/api/v1/imports/einvoice_external/…`）。

讀取（Task 7，`views`）：
- `GET /api/v1/einvoice/invoices?period=|vat_period=&status=&kind=&origin=&q=&cursor=&limit=`
  → `{items, next_cursor}`；`GET …/invoices/{id}` → 明細（另一家公司的 id 404 `doc_missing`）。
- `GET /api/v1/einvoice/platform-reminders?status=open|registered` → `{items: [{id, label,
  amount, status, request_id, source_doc_no, text}]}`。
- `POST /api/v1/einvoice/verify {kind: "mobile_barcode"|"love_code", code}` → `{valid, message}`
  （`einvoice:issue`；不寫入、不是命令，仍檢查 csrf）。

字軌與通路發票責任（Task 9；命令 `einvoice:manage`，規則見 `tracks`、`channel_modes`）：
- `POST /api/v1/einvoice/tracks/sync {period?}`（`einvoice.track.sync`）：沒給期別時同步本期與
  下期；呼叫加值中心在取得公司寫入鎖之前。失敗 502 `provider_error`。
- `POST /api/v1/einvoice/tracks {period, track, start_no, end_no}`（`einvoice.track.add`）：區間
  不對 422 `track_range_invalid`；加值中心退回 422 `track_rejected`；新增後同步該期。
- `GET /api/v1/einvoice/tracks?period=` → `{items: [{period, period_label, track, start_no, end_no,
  status, status_label, usable, used_count, remaining, low, estimated_run_out, enough_for_period,
  run_out_label}], synced_at, warnings, actions: {sync, add}}`；沒給期別時是本期與下期。
- `POST /api/v1/einvoice/channel-modes {channel_account_id, invoice_mode, effective_from?}`
  （`einvoice.channel_mode.update`，只新增一列）→ `{result: 新列 id}`。
- `GET /api/v1/einvoice/channel-modes` → `{items: [{channel_account_id, name, kind, kind_label,
  mode, mode_label, responsibility, responsibility_label, issuer_label, upcoming: {mode, mode_label,
  effective_from} | null, options: [{mode, label}],
  history: [{mode, mode_label, effective_from, pending, set_by_name}], actions: {update}}]}`。
- `GET /api/v1/einvoice/responsibility?channel_account_id=&at=` → `{responsibility,
  responsibility_label, issuer_label}`；`at` 預設現在；通路帳號不屬於本公司 404 `record_missing`。
"""

import re
import uuid
from collections.abc import Callable
from datetime import date, datetime, time
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from sqlmodel import select

from src.core.problem import Problem
from src.modules.einvoice import (
    adjust,
    allowances,
    api,
    attention,
    backlog,
    channel_modes,
    drafts,
    external,
    inputs,
    issuing,
    manual,
    pdf,
    tracks,
    views,
    voiding,
)
from src.modules.einvoice.entity import (
    EinvoiceAllowanceRow,
    EinvoiceLineRow,
    EinvoiceRow,
    EinvoiceSettingRow,
)
from src.modules.einvoice.periods import TAIPEI, as_taipei, taipei_date
from src.modules.erp.common import routes
from src.platform import audit, commands, permissions
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    check_csrf,
    company_read,
    get_pipeline,
    parse_body,
    raw_body,
)
from src.platform.records import RECORD_VERSION_HEADER, parse_record_version

MODULE = "einvoice"
READ = "einvoice:read"
ISSUE = "einvoice:issue"
VOID = "einvoice:void"
MANAGE = "einvoice:manage"
MSG_USE_RETURN = adjust.MSG_USE_RETURN
MSG_DEPOSIT_APPLIED = adjust.MSG_DEPOSIT_APPLIED
MSG_B2B_CONTACT = "作廢 B2B 發票前，請先聯絡買方取回或確認作廢"
MSG_ALLOWANCE_VOID = "這張折讓單目前不是已開立的狀態，不能作廢"
ALTERNATIVE = {"kind": "allowance", "label": "改開全額折讓單"}

commands.register_production(
    MODULE,
    Command("einvoice.void", VOID, "transition", label="作廢發票", allowed_when_read_only=True),
    Command("einvoice.cancel_reissue", VOID, "transition", label="註銷重開發票"),
    Command("einvoice.allowance.create", VOID, "create", label="開立折讓單"),
    Command(
        "einvoice.allowance.void",
        VOID,
        "transition",
        label="作廢折讓單",
        allowed_when_read_only=True,
    ),
    # Task 7
    Command("einvoice.issue_manual", ISSUE, "create", label="手動開立發票"),
    Command(manual.RETRY_ACTION, ISSUE, "transition", label="重新送出發票"),
    Command("einvoice.fix_rejected", ISSUE, "update", label="修正被退回的發票"),
    Command("einvoice.draft.issue", ISSUE, "transition", label="確認開立彙總發票"),
    Command(
        "einvoice.draft.refresh",
        ISSUE,
        "transition",
        label="依最新撥款資料更新彙總發票草稿",
    ),
    # Task 13 c1
    Command(drafts.REBUILD_ACTION, ISSUE, "create", label="重建彙總發票草稿"),
    Command(
        "einvoice.allowance.resolve",
        VOID,
        "transition",
        label="確認折讓單是否已開立",
        allowed_when_read_only=True,
    ),
    Command(
        "einvoice.allowance.resolve_void",
        VOID,
        "transition",
        label="確認折讓單是否已作廢",
        allowed_when_read_only=True,
    ),
    # SP4 最終審查 I-1：送出工作停止重試的作廢、註銷與折讓作廢
    Command(
        voiding.RETRY_ACTION,
        VOID,
        "transition",
        label="重新送出作廢或註銷",
        allowed_when_read_only=True,
    ),
    Command(
        allowances.RETRY_VOID_ACTION,
        VOID,
        "transition",
        label="重新送出折讓單作廢",
        allowed_when_read_only=True,
    ),
    # Task 9
    Command(tracks.SYNC, MANAGE, "system", label="同步字軌"),
    Command(tracks.ADD, MANAGE, "create", label="新增字軌區間"),
    Command(channel_modes.UPDATE, MANAGE, "update", label="設定通路發票模式"),
)
_REQUEST_ID_RE = re.compile(r"[0-9]{1,18}", re.ASCII)
_SOURCE_KIND_MAX = 40

router = APIRouter(prefix="/api/v1/einvoice", dependencies=[Depends(commands.available(MODULE))])


def _query_invalid() -> Problem:
    return Problem(422, "query_invalid", "查詢條件不正確")


_company = inputs.require_company


def view_out(view: api.InvoiceStatusView) -> dict[str, Any]:
    return {
        "invoice_id": str(view.invoice_id) if view.invoice_id is not None else None,
        "number": view.number,
        "status": view.status,
        "status_label": view.status_label,
        "issued_on": view.issued_on.isoformat() if view.issued_on is not None else None,
    }


@router.get("/requests/{request_id}/status")
def request_status(
    request_id: str, ctx: CommandContext = Depends(company_read(READ))
) -> dict[str, Any] | None:
    company_id = _company(ctx)
    if _REQUEST_ID_RE.fullmatch(request_id) is None:
        raise _query_invalid()
    view = api.status_for(ctx.db, company_id, int(request_id))
    return view_out(view) if view is not None else None


@router.get("/by-source")
def by_source(
    source_kind: str | None = None,
    source_id: str | None = None,
    ctx: CommandContext = Depends(company_read(READ)),
) -> dict[str, Any]:
    company_id = _company(ctx)
    if not source_kind or len(source_kind) > _SOURCE_KIND_MAX or not source_id:
        raise _query_invalid()
    try:
        source = uuid.UUID(source_id)
    except ValueError:
        raise _query_invalid() from None
    views = api.by_source(ctx.db, company_id, source_kind, source)
    return {"items": [view_out(v) for v in views]}


# --- 作廢、註銷重開與折讓（Task 5）---------------------------------------------------------


def _invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


def _reason(body: dict[str, Any]) -> str:
    return inputs.reason_text(body.get("reason"))


def _only(body: dict[str, Any], keys: set[str]) -> None:
    if not set(body) <= keys:
        raise _invalid("欄位不正確")


def _uuid(rid: str, what: str) -> uuid.UUID:
    try:
        return uuid.UUID(rid)
    except ValueError:
        raise Problem(404, "record_missing", f"找不到這張{what}") from None


def _stale(current: int, version: int | None) -> None:
    if version is not None and current != version:
        raise Problem(
            409,
            "record_stale",
            "這筆資料剛被別人修改，請重新整理後再改",
            detail={"current_version": current},
        )


def _invoice(ctx: CommandContext, rid: str, version: int | None) -> EinvoiceRow:
    _company(ctx)
    inv = issuing.lock_invoice(ctx, _uuid(rid, "發票"))
    if inv is None:
        raise Problem(404, "record_missing", "找不到這張發票")
    _stale(inv.row_version, version)
    return inv


def _require_voidable(ctx: CommandContext, inv: EinvoiceRow) -> None:
    check = adjust.can_void(ctx.db, inv, ctx.now)
    if not check.allowed:
        raise Problem(
            409,
            "void_not_allowed",
            check.reason or adjust.MSG_NOT_ISSUED,
            detail={"reason": check.reason, "alternative": ALTERNATIVE},
        )


def _require_deposit_unapplied(ctx: CommandContext, inv: EinvoiceRow) -> None:
    """已扣抵到出貨發票的訂金發票不能作廢，也不能註銷重開（綠界的註銷是作廢再重開，出貨發票
    備註裡的訂金發票號碼會變成已作廢的號碼；裁定 R-30）。"""
    if adjust.deposit_applied(ctx.db, inv):
        raise Problem(409, "invoice_void_deposit_applied", MSG_DEPOSIT_APPLIED)


def void_invoice(ctx: CommandContext, body: dict[str, Any], rid: str, version: int | None) -> str:
    _only(body, {"reason", "buyer_contacted"})
    reason = _reason(body)
    inv = _invoice(ctx, rid, version)
    if inv.request_kind == "sale":
        raise Problem(
            409, "invoice_void_use_return", MSG_USE_RETURN.format(doc_no=inv.source_doc_no or "")
        )
    _require_deposit_unapplied(ctx, inv)
    _require_voidable(ctx, inv)
    if inv.kind == "b2b" and body.get("buyer_contacted") is not True:
        raise _invalid(MSG_B2B_CONTACT)
    voiding.request(ctx, inv, kind="void", reason=reason, note=True)
    return str(inv.id)


def cancel_reissue(ctx: CommandContext, body: dict[str, Any], rid: str, version: int | None) -> str:
    _only(body, {"reason", "corrections", "buyer_contacted"})
    reason = _reason(body)
    inv = _invoice(ctx, rid, version)
    _require_deposit_unapplied(ctx, inv)
    _require_voidable(ctx, inv)
    if inv.kind == "b2b" and body.get("buyer_contacted") is not True:
        # 註銷（或加值中心不支援時改送的作廢）同樣要先聯絡買方（規格 §5.6、§10 F8）
        raise _invalid(MSG_B2B_CONTACT)
    corrections = voiding.validate_corrections(ctx, inv, body.get("corrections"))
    voiding.request(ctx, inv, kind="cancel", reason=reason, corrections=corrections, note=True)
    return str(inv.id)


def create_allowance(
    ctx: CommandContext, body: dict[str, Any], rid: str, version: int | None
) -> str:
    _only(body, {"reason", "lines", "full"})
    reason = _reason(body)
    full = body.get("full", False)
    if not isinstance(full, bool) or (full and "lines" in body):
        raise _invalid("全額折讓不用填明細（full 與 lines 擇一）")
    inv = _invoice(ctx, rid, version)
    lines = (
        allowances.full_lines(ctx, inv) if full else allowances.manual_lines(inv, body.get("lines"))
    )
    allowance_id = allowances.create_allowance(
        ctx,
        inv,
        source_kind="manual",
        source_id=None,
        request_id=None,
        lines=lines,
        amount=sum(line.amount for line in lines),
        tax_amount=sum(line.tax for line in lines),
        reason=reason,
    )
    audit.note(
        ctx,
        target_kind="einvoice_allowance",
        target_id=str(allowance_id),
        changes={"invoice_id": str(inv.id), "reason": reason},
    )
    return str(allowance_id)


def void_allowance(ctx: CommandContext, body: dict[str, Any], rid: str, version: int | None) -> str:
    _only(body, {"reason", "acknowledge_warning"})
    reason = _reason(body)
    ack = body.get("acknowledge_warning", False)
    if not isinstance(ack, bool):
        raise _invalid("acknowledge_warning 必須是 true 或 false")
    company_id = _company(ctx)
    allowance_id = _uuid(rid, "折讓單")
    row = ctx.db.get(EinvoiceAllowanceRow, allowance_id)
    if row is None or row.company_id != company_id:
        raise Problem(404, "record_missing", "找不到這張折讓單")
    issuing.lock_invoice(ctx, row.invoice_id)  # 先鎖發票、再鎖折讓（與背景工作同一個順序）
    locked = allowances.lock_allowance(ctx, allowance_id)
    assert locked is not None
    _stale(locked.row_version, version)
    if locked.status not in allowances.ISSUED_STATUSES:
        raise Problem(409, "allowance_void_not_allowed", MSG_ALLOWANCE_VOID)
    problem = adjust.allowance_void_problem(ctx.db, locked)
    if problem is not None:
        raise problem
    warning = allowances.void_warning(ctx.db, locked)
    if warning is not None and not ack:
        # 自動開立的折讓：使用者要先看過「庫存與銷貨不會自動調整」才能作廢（SP6 使用者決定）
        raise Problem(409, "allowance_void_warning", warning, detail={"warning": warning})
    allowances.request_void(ctx, locked, reason)
    return str(locked.id)


CommandFn = Callable[[CommandContext, dict[str, Any], str, int | None], str]


def _add(path: str, action: str, fn: CommandFn, method: str = "POST") -> None:
    def endpoint(
        rid: str,
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        header = request.headers.get(RECORD_VERSION_HEADER)

        def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
            return fn(ctx, body, rid, parse_record_version(header))

        return pipeline.mutate(request, raw, action=action, handler=handler, module=MODULE)

    router.add_api_route(path, endpoint, methods=[method], name=action)


_add("/invoices/{rid}/void", "einvoice.void", void_invoice)
_add("/invoices/{rid}/cancel-reissue", "einvoice.cancel_reissue", cancel_reissue)
_add("/invoices/{rid}/allowances", "einvoice.allowance.create", create_allowance)
_add("/allowances/{rid}/void", "einvoice.allowance.void", void_allowance)


# --- 手動開立、重新送出、修正、彙總發票草稿（Task 7）---------------------------------------


@router.post("/invoices", name="einvoice.issue_manual")
def issue_manual(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        _company(ctx)
        return manual.issue_manual(ctx, body)

    return pipeline.mutate(
        request, raw, action="einvoice.issue_manual", handler=handler, module=MODULE
    )


def retry_invoice(ctx: CommandContext, body: dict[str, Any], rid: str, version: int | None) -> str:
    _only(body, set())
    inv = _invoice(ctx, rid, version)
    manual.retry(ctx, inv)
    return str(inv.id)


def fix_rejected(ctx: CommandContext, body: dict[str, Any], rid: str, version: int | None) -> str:
    inv = _invoice(ctx, rid, version)
    manual.fix_rejected(ctx, inv, body)
    return str(inv.id)


def issue_draft(ctx: CommandContext, body: dict[str, Any], rid: str, version: int | None) -> str:
    inv = _invoice(ctx, rid, version)
    drafts.issue(ctx, inv, body)
    return str(inv.id)


def refresh_draft(ctx: CommandContext, body: dict[str, Any], rid: str, version: int | None) -> str:
    _only(body, set())
    inv = _invoice(ctx, rid, version)
    drafts.refresh(ctx, inv)
    return str(inv.id)


@router.post("/platform-requests/{rid}/rebuild-draft", name=drafts.REBUILD_ACTION)
def rebuild_draft(
    rid: str,
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    """以發票請求 id 定位（請求只能新增、沒有版本），不需要 `If-Match-Record`；同一個請求以
    鎖住請求列與「沒有有效發票」的檢查避免重複重建。"""

    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        _only(body, set())
        _company(ctx)
        if not rid.isascii() or not rid.isdigit() or len(rid) > 18:
            raise Problem(404, "doc_missing", drafts.MSG_NO_REQUEST)
        return drafts.rebuild(ctx, int(rid))

    return pipeline.mutate(
        request, raw, action=drafts.REBUILD_ACTION, handler=handler, module=MODULE
    )


# --- 人工確認沒有確定結果的折讓（Task 7）-------------------------------------------------

_PROVIDER_NO_RE = re.compile(r"[A-Za-z0-9-]{1,40}", re.ASCII)
_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)


def _day(value: object, what: str) -> date:
    if not isinstance(value, str) or _DATE_RE.fullmatch(value) is None:
        raise _invalid(f"請填{what}（YYYY-MM-DD）")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise _invalid(f"請填{what}（YYYY-MM-DD）") from None


def _locked_allowance(
    ctx: CommandContext, rid: str, version: int | None
) -> tuple[EinvoiceRow, EinvoiceAllowanceRow]:
    company_id = _company(ctx)
    allowance_id = _uuid(rid, "折讓單")
    row = ctx.db.get(EinvoiceAllowanceRow, allowance_id)
    if row is None or row.company_id != company_id:
        raise Problem(404, "record_missing", "找不到這張折讓單")
    inv = issuing.lock_invoice(ctx, row.invoice_id)  # 先鎖發票、再鎖折讓
    locked = allowances.lock_allowance(ctx, allowance_id)
    assert inv is not None and locked is not None
    _stale(locked.row_version, version)
    return inv, locked


def _check_day(
    ctx: CommandContext, day: date, earliest: list[datetime | None], what: str, since: str
) -> None:
    """人工確認的日期（修正回合 1 M-6）：不晚於今天、不早於 `earliest`（折讓建立或送出作廢的
    時候），而且不能落在已結帳的月份或已申報的營業稅期。"""
    bounds = [taipei_date(e) for e in earliest if e is not None]
    if day > taipei_date(ctx.now) or (bounds and day < max(bounds)):
        raise _invalid(f"{what}要在{since}之後、不晚於今天")
    allowances.check_period_open(ctx, day, what)


def resolve_allowance(
    ctx: CommandContext, body: dict[str, Any], rid: str, version: int | None
) -> str:
    _only(body, {"outcome", "reason", "provider_allowance_no", "issued_on"})
    reason = _reason(body)
    outcome = body.get("outcome")
    if outcome not in (allowances.RESOLVE_ISSUED, allowances.RESOLVE_NOT_ISSUED):
        raise _invalid("請選擇加值中心是否已經開出這張折讓單")
    inv, row = _locked_allowance(ctx, rid, version)
    number: str | None = None
    issued_at: datetime | None = None
    if outcome == allowances.RESOLVE_ISSUED:
        value = body.get("provider_allowance_no")
        number = value.strip() if isinstance(value, str) else ""
        if _PROVIDER_NO_RE.fullmatch(number) is None:
            raise _invalid("請填加值中心的折讓單號（英數字，40 字以內）")
        day = _day(body.get("issued_on"), "折讓日期")
        _check_day(ctx, day, [inv.issued_at, row.created_at], "折讓日期", "折讓單建立")
        issued_at = datetime.combine(day, time(), tzinfo=TAIPEI)
    allowances.resolve_issue(
        ctx,
        inv,
        row,
        outcome=outcome,
        reason=reason,
        provider_allowance_no=number,
        issued_at=issued_at,
    )
    return str(row.id)


def resolve_allowance_void(
    ctx: CommandContext, body: dict[str, Any], rid: str, version: int | None
) -> str:
    _only(body, {"outcome", "reason", "voided_on"})
    reason = _reason(body)
    outcome = body.get("outcome")
    if outcome not in (allowances.RESOLVE_VOIDED, allowances.RESOLVE_NOT_VOIDED):
        raise _invalid("請選擇加值中心是否已經作廢這張折讓單")
    _inv, row = _locked_allowance(ctx, rid, version)
    voided_on: date | None = None
    if outcome == allowances.RESOLVE_VOIDED:
        voided_on = _day(body.get("voided_on"), "作廢日期")
        requested = allowances.void_requested_at(ctx.db, row)
        _check_day(ctx, voided_on, [row.issued_at, requested], "作廢日期", "送出作廢")
    allowances.resolve_void(ctx, row, outcome=outcome, reason=reason, voided_on=voided_on)
    return str(row.id)


def retry_void(ctx: CommandContext, body: dict[str, Any], rid: str, version: int | None) -> str:
    _only(body, set())
    inv = _invoice(ctx, rid, version)
    voiding.retry(ctx, inv)
    return str(inv.id)


def retry_allowance_void(
    ctx: CommandContext, body: dict[str, Any], rid: str, version: int | None
) -> str:
    _only(body, set())
    _inv, row = _locked_allowance(ctx, rid, version)
    allowances.retry_void(ctx, row)
    return str(row.id)


_add("/invoices/{rid}/retry", manual.RETRY_ACTION, retry_invoice)
_add("/invoices/{rid}/retry-void", voiding.RETRY_ACTION, retry_void)
_add("/allowances/{rid}/retry-void", allowances.RETRY_VOID_ACTION, retry_allowance_void)
_add("/invoices/{rid}", "einvoice.fix_rejected", fix_rejected, method="PATCH")
_add("/invoices/{rid}/issue-draft", "einvoice.draft.issue", issue_draft)
_add("/invoices/{rid}/refresh-draft", "einvoice.draft.refresh", refresh_draft)
_add("/allowances/{rid}/resolve", "einvoice.allowance.resolve", resolve_allowance)
_add("/allowances/{rid}/resolve-void", "einvoice.allowance.resolve_void", resolve_allowance_void)


# --- 讀取（Task 7）--------------------------------------------------------------------------

REMINDER_STATUSES = ("open", "registered")


@router.get("/invoices")
def list_invoices(
    period: str | None = None,
    vat_period: str | None = None,
    status: str | None = None,
    kind: str | None = None,
    origin: str | None = None,
    q: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
    ctx: CommandContext = Depends(company_read(READ)),
) -> dict[str, Any]:
    _company(ctx)
    query = {
        "period": period,
        "vat_period": vat_period,
        "status": status,
        "kind": kind,
        "origin": origin,
        "q": q,
        "cursor": cursor,
        "limit": limit,
    }
    return views.list_invoices(ctx, query)


@router.get("/manual-notes")
def manual_notes(ctx: CommandContext = Depends(company_read(READ))) -> dict[str, Any]:
    _company(ctx)
    return {"notes": manual.manual_notes(ctx)}


@router.get("/invoices/{rid}")
def invoice_detail(rid: str, ctx: CommandContext = Depends(company_read(READ))) -> dict[str, Any]:
    _company(ctx)
    return views.detail(ctx, rid)


@router.get("/platform-reminders")
def platform_reminders(
    status: str | None = None, ctx: CommandContext = Depends(company_read(READ))
) -> dict[str, Any]:
    company_id = _company(ctx)
    value = status or "open"
    if value not in REMINDER_STATUSES:
        raise _query_invalid()
    return {"items": drafts.reminders(ctx.db, company_id, value)}


VERIFY_KINDS = ("mobile_barcode", "love_code")
VERIFY_CODE_MAX = 20


@router.post("/verify")
def verify(
    request: Request,
    raw: bytes = Depends(raw_body),
    ctx: CommandContext = Depends(company_read(READ)),
) -> dict[str, Any]:
    """不寫入、不是命令；仍檢查 csrf（POST）。`einvoice:issue` 或 `einvoice:void`（註銷重開
    要驗載具，T11 M-5）都可以呼叫。"""
    _company(ctx)
    if not (permissions.has(ctx.roles, ISSUE) or permissions.has(ctx.roles, VOID)):
        raise Problem(403, "permission_denied", "你的角色沒有這項操作的權限")
    if ctx.auth_session is not None:
        check_csrf(request, ctx.auth_session.csrf)
    body = parse_body(raw)
    kind, code = body.get("kind"), body.get("code")
    if (
        set(body) != {"kind", "code"}
        or kind not in VERIFY_KINDS
        or not isinstance(code, str)
        or len(code) > VERIFY_CODE_MAX
    ):
        raise _invalid("請送出要驗證的種類與號碼")
    return views.verify(ctx, kind, code.strip())


# --- 字軌與通路發票責任（Task 9）---------------------------------------------------------


@router.get("/tracks")
def list_tracks(
    period: str | None = None, ctx: CommandContext = Depends(company_read(READ))
) -> dict[str, Any]:
    _company(ctx)
    return tracks.listing(ctx, period)


def _track_command(
    request: Request,
    raw: bytes,
    pipeline: CommandPipeline,
    action: str,
    prepare: Callable[..., tracks.PreparedSync],
) -> MutationResponse:
    prepared: dict[str, tracks.PreparedSync] = {}

    def before_lock(company_id: uuid.UUID) -> None:
        prepared["sync"] = prepare(
            request.app.state.engine, request.app.state.settings, company_id, parse_body(raw)
        )

    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        _company(ctx)
        sync = prepared.get("sync")
        if sync is None:
            raise RuntimeError("字軌同步必須先經過 before_lock")
        return tracks.record_sync(ctx, sync)

    return pipeline.mutate(
        request, raw, action=action, handler=handler, module=MODULE, before_lock=before_lock
    )


@router.post("/tracks/sync", name=tracks.SYNC)
def sync_tracks(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    return _track_command(request, raw, pipeline, tracks.SYNC, tracks.prepare_sync)


@router.post("/tracks", name=tracks.ADD)
def add_track(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    return _track_command(request, raw, pipeline, tracks.ADD, tracks.prepare_add)


@router.post("/channel-modes", name=channel_modes.UPDATE)
def update_channel_mode(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        _company(ctx)
        return channel_modes.update(ctx, body)

    return pipeline.mutate(
        request, raw, action=channel_modes.UPDATE, handler=handler, module=MODULE
    )


@router.get("/channel-modes")
def list_channel_modes(ctx: CommandContext = Depends(company_read(READ))) -> dict[str, Any]:
    _company(ctx)
    return channel_modes.listing(ctx)


_AT_MAX = 40


def _at(value: str) -> datetime:
    """查詢的時間點；不帶時區時視為臺灣時間。"""
    if len(value) > _AT_MAX:
        raise _query_invalid()
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        raise _query_invalid() from None
    return as_taipei(when)


@router.get("/responsibility")
def responsibility(
    channel_account_id: str | None = None,
    at: str | None = None,
    ctx: CommandContext = Depends(company_read(READ)),
) -> dict[str, Any]:
    company_id = _company(ctx)
    if not channel_account_id:
        raise _query_invalid()
    when = _at(at) if at else ctx.now
    account_id = _uuid(channel_account_id, "通路帳號")
    return channel_modes.responsibility_out(ctx.db, company_id, account_id, when)


# --- 外部發票登錄（Task 10）-----------------------------------------------------------------

REGISTER_EXTERNAL = "einvoice:register_external"
EXTERNAL_REGISTER = "einvoice.external.register"
BACKLOG_STORE_SALES = "einvoice.backlog.register_store_sales"

commands.register_production(
    MODULE,
    Command(EXTERNAL_REGISTER, REGISTER_EXTERNAL, "create", label="登錄外部發票"),
    Command(BACKLOG_STORE_SALES, REGISTER_EXTERNAL, "create", label="補登門市銷售發票"),
)


def _add_simple(
    path: str, action: str, fn: Callable[[CommandContext, dict[str, Any]], str]
) -> None:
    def endpoint(
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
            _company(ctx)
            return fn(ctx, body)

        return pipeline.mutate(request, raw, action=action, handler=handler, module=MODULE)

    router.add_api_route(path, endpoint, methods=["POST"], name=action)


def _register_store_sales(ctx: CommandContext, body: dict[str, Any]) -> str:
    return str(backlog.register_store_sales(ctx, body))


_add_simple("/external", EXTERNAL_REGISTER, external.register_manual)
_add_simple("/backlog/store-sales", BACKLOG_STORE_SALES, _register_store_sales)


# --- 需要處理、首頁卡片與 B2B 證明聯（Task 13）-------------------------------------------

MSG_NOT_B2B = "B2C 發票不提供證明聯（第一版只提供 B2B 的 A4 證明聯）"
MSG_PROOF_STATUS = "這張發票目前不是已開立或已存證的狀態，不能下載證明聯"


@router.get("/attention")
def attention_list(ctx: CommandContext = Depends(company_read(READ))) -> dict[str, Any]:
    company_id = _company(ctx)
    found = attention.items(ctx.db, company_id, ctx.now)
    return {
        "items": [
            attention.item_out(item, lambda action: routes.may_run(ctx, action)) for item in found
        ],
        "count": attention.distinct_count(found),
    }


@router.get("/summary")
def summary(ctx: CommandContext = Depends(company_read(READ))) -> dict[str, Any]:
    company_id = _company(ctx)
    return attention.summary(ctx.db, company_id, ctx.now)


@router.get("/invoices/{rid}/proof.pdf")
def proof_pdf(rid: str, ctx: CommandContext = Depends(company_read(READ))) -> Response:
    company_id = _company(ctx)
    inv = views.load(ctx, rid)
    if inv.kind != "b2b":
        raise Problem(409, "not_b2b", MSG_NOT_B2B)
    if inv.status not in ("issued", "stored") or inv.number is None:
        raise Problem(409, "invoice_status", MSG_PROOF_STATUS)
    setting = ctx.db.get(EinvoiceSettingRow, company_id)
    assert setting is not None
    lines = list(
        ctx.db.execute(
            select(EinvoiceLineRow)
            .where(EinvoiceLineRow.invoice_id == inv.id)
            .order_by(EinvoiceLineRow.seq)  # type: ignore[arg-type]
        ).scalars()
    )
    content = pdf.render_b2b_proof(
        inv, lines, setting, ctx.settings, seller_tax_id=ctx.require_workspace().tax_id
    )
    filename = f"{inv.number}-proof.pdf"
    return Response(
        content,
        media_type=pdf.MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
