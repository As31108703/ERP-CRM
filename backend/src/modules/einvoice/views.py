"""發票清單與明細的讀取（細部設計 §5.13；Task 7）。全部是 `einvoice:read`，不寫入。

- `carrier_mask(carrier_type, value)`：載具號碼保留前 3 字，其餘以 `•` 取代（`/ABC1234` →
  `/AB•••••`，規格 §5.13 的「載具：手機條碼 /AB•••••」）；沒有號碼（會員載具）時 None。
  載具號碼只在這裡解開，結果不寫進任何地方。
- `list_invoices(ctx, query)`：`period`（預設今天所屬的期別；已有期別的看期別，還沒開出的看建立
  時間落在這一期）或 `vat_period`（營業稅期，依公司的申報週期解讀：按月申報是那一個月，例如
  `11511`；看開立時間，還沒開出的看建立時間；兩者擇一，Task 13 附錄 13）、`status`、`kind`、
  `origin`、`q`（號碼、買方統編、來源單號，部分比對）、
  `cursor`、`limit`（預設 50，最多 200）。依建立時間新到舊。
- `detail(ctx, invoice_id)`：清單欄位加上明細、折讓、作廢紀錄、註銷重開的連結、最近的錯誤與
  `actions`。另一家公司或不存在的 id 一律 404 `doc_missing`。
  `actions` 依目前角色能執行的命令（`routes.may_run`）與發票狀態計算，`explanation` 是對話框的
  第一句（作廢的規則在 `adjust`）：
  - `void`：`mode = "void"`（可以作廢）、`"allowance"`（跨期或已有折讓：系統改開全額折讓單，
    `explanation` 是 `adjust.can_void` 的原因）或 None（來自出貨單要開退回單、訂金已扣抵、
    還沒開立或已經全額折讓）；`allowed` 是角色可以作廢而且 `mode` 不是 None。
  - `cancel_reissue`、`allowance {allowed, remaining}`、`retry`（`manual.may_retry`）、`fix`
    （`manual.may_fix`：可能已開出的不能改欄位）、`issue_draft`（草稿沒有建立時的問題、撥款
    資料也沒有更新）、
    `refresh_draft`（彙總發票草稿有更新的撥款資料，裁定 R-34）、`proof_pdf`（有統編、已開出）、
    `retry_void`（作廢或註銷的送出工作已停止重試，`voiding.retry`）。
  - `voids[]` 帶 `source`（`return` 銷貨退回自動觸發、`manual` 使用者作廢或註銷）、
    `source_label` 與退回單號 `source_doc_no`；有統編的發票被退回自動作廢時 `warnings` 加
    `{code: "b2b_contact_buyer", label}`（手動作廢不加，Task 13）。
  - 折讓的 `void_warning`：系統依銷貨退回自動開立的折讓（紀錄帶調整請求 `request_id`）作廢前要
    看到的提醒（作廢折讓不會調整庫存與銷貨，SP6 使用者決定，`allowances.void_warning`）；
    使用者自己開的折讓是 None。作廢這種折讓要帶 `acknowledge_warning: true`。
  - 折讓的 `actions`：`void`（作廢折讓）、`resolve_issue`（送出沒有確定結果，等人確認是否已
    開立）、`resolve_void`（作廢沒有確定結果，等人確認是否已作廢）、`retry_void`（作廢工作已
    停止重試，`allowances.retry_void`）。
- `verify(ctx, kind, code)`：先檢查格式（手機條碼 8 碼、以 `/` 開頭；捐贈碼 3 到 7 位數字），
  格式不對直接回 `valid: false` 與說明，**不呼叫加值中心**；格式對才問加值中心（先讀完設定與
  金鑰、結束讀取交易，呼叫期間不占資料庫連線）。加值中心無法
  回答（還沒設定、連線失敗）時 `valid: null`，送出時仍會再檢查。
"""

import base64
import json
import re
import uuid
from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy import func, or_
from sqlmodel import Session, select

from src.core import clock
from src.core.problem import Problem
from src.modules.einvoice import adjust, allowances, api, drafts, manual, voiding
from src.modules.einvoice.allowances import (
    ISSUED_STATUSES,
    unconfirmed,
    void_unconfirmed,
)
from src.modules.einvoice.entity import (
    INVOICE_STATUSES,
    LIVE,
    TESTING,
    EinvoiceAllowanceRow,
    EinvoiceLineRow,
    EinvoiceRow,
    EinvoiceSettingRow,
    EinvoiceVoidRow,
)
from src.modules.einvoice.periods import TAIPEI, invoice_period, period_range, taipei_date
from src.modules.einvoice.providers import factory
from src.modules.einvoice.providers.base import ProviderError
from src.modules.einvoice.request_mapping import (
    MIXED,
    MOBILE_BARCODE_RE,
    NPOBAN_RE,
    TAX_LABELS,
)
from src.modules.erp.common import routes
from src.modules.erp.sales.orders import CARRIER_TYPE_LABELS
from src.modules.privacy import mask
from src.platform import secretbox
from src.platform.context import CommandContext

MASK = "•"
CONSUMER = "消費者"
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
Q_MAX = 50
_CURSOR_MAX = 200
_PERIOD_RE = re.compile(r"[0-9]{3}(0[2468]|1[02])", re.ASCII)
_VAT_PERIOD_RE = re.compile(r"[0-9]{3}(0[1-9]|1[0-2])", re.ASCII)
_LIMIT_RE = re.compile(r"[0-9]{1,3}", re.ASCII)
KINDS = ("b2c", "b2b")
ORIGINS = ("system", "external")
CARRIER_LABELS = CARRIER_TYPE_LABELS
TAX_TYPE_LABELS = {**TAX_LABELS, MIXED: "混合稅率"}
VOID_KIND_LABELS = {"void": "作廢", "cancel": "註銷重開"}
VOID_SOURCE_RETURN = "return"
VOID_SOURCE_MANUAL = "manual"
VOID_SOURCE_LABELS = {VOID_SOURCE_RETURN: "銷貨退回自動作廢", VOID_SOURCE_MANUAL: "手動"}
MSG_B2B_CONTACT_AUTO = (
    "這張有統編的發票因銷貨退回 {doc_no} 由系統自動作廢，請聯絡買方取回或確認作廢"
)
VOID_STATUS_LABELS = {
    "queued": "等待送出",
    "issuing": "處理中",
    "done": "已完成",
    "rejected": "需要處理",
    "withdrawn": "已撤回",
}
# 還沒開出、或已經失效的發票沒有存證期限要盯
_NO_DEADLINE = frozenset({"stored", "voided", "cancelled", "withdrawn", "registered", "draft"})
MSG_VOID = "這張發票會作廢，作廢後不能復原"
MSG_VOID_B2B = "這張發票會作廢，作廢後不能復原。作廢 B2B 發票前，請先聯絡買方取回或確認作廢"
MSG_CANCEL = "這張發票會註銷，系統會用更正後的資料重開一張新號碼的發票"
MSG_FULLY_ALLOWED = "這張發票已經全額折讓，沒有可以作廢或折讓的金額"
MSG_REFRESH = "撥款資料已經更新，這張彙總發票草稿可以依最新確認的撥款資料更新"
MSG_MOBILE_FORMAT = "手機條碼是 8 碼、以 / 開頭"
MSG_LOVE_FORMAT = "捐贈碼是 3 到 7 位數字"
MSG_MOBILE_MISSING = "加值中心查不到這個手機條碼，請確認後再輸入"
MSG_LOVE_MISSING = "加值中心查不到這個捐贈碼，請確認後再輸入"
MSG_UNAVAILABLE = "加值中心暫時無法驗證，送出時會再檢查一次"
MSG_NOT_SET_UP = "電子發票還沒設定完成，送出時會再檢查一次"


def _query_invalid() -> Problem:
    return Problem(422, "query_invalid", "查詢條件不正確")


def doc_missing() -> Problem:
    return Problem(404, "doc_missing", "找不到這張單據")


def _iso(value: datetime | None) -> str | None:
    return clock.iso(value) if value is not None else None


# --- 載具 ---------------------------------------------------------------------------------


def carrier_mask(carrier_type: str | None, value: str | None) -> str | None:
    """保留前 3 字，其餘以 `•` 取代；沒有號碼時 None（`carrier_type` 只為了與呼叫端對稱）。"""
    del carrier_type
    if not value:
        return None
    return value[:3] + MASK * max(len(value) - 3, 0)


def _carrier(ctx: CommandContext, inv: EinvoiceRow) -> dict[str, Any] | None:
    if not inv.carrier_type:
        return None
    plain: str | None = None
    if inv.carrier_id_enc:
        try:
            plain = secretbox.decrypt_text(ctx.settings, secretbox.CARRIER_ID, inv.carrier_id_enc)
        except secretbox.DecryptError:
            plain = None
    masked = carrier_mask(inv.carrier_type, plain)
    if masked is None and inv.carrier_id_enc:
        masked = MASK * 4  # 解不開：只表示有號碼
    return {
        "type_label": CARRIER_LABELS.get(inv.carrier_type, inv.carrier_type),
        "masked": masked,
    }


# --- 清單 ---------------------------------------------------------------------------------


def encode_cursor(inv: EinvoiceRow) -> str:
    raw = json.dumps(
        {"c": inv.created_at.isoformat(), "i": str(inv.id)}, separators=(",", ":")
    ).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    invalid = Problem(422, "cursor_invalid", "分頁位置無效，請重新載入清單")
    if len(cursor) > _CURSOR_MAX:
        raise invalid
    try:
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        data = json.loads(raw)
        if not isinstance(data, dict) or set(data) != {"c", "i"}:
            raise ValueError
        created = datetime.fromisoformat(str(data["c"]))
        if created.tzinfo is None:
            raise ValueError
        return created, uuid.UUID(str(data["i"]))
    except (ValueError, TypeError):
        raise invalid from None


def _limit(value: str | None) -> int:
    if value is None or value == "":
        return DEFAULT_LIMIT
    if _LIMIT_RE.fullmatch(value) is None or not 1 <= int(value) <= MAX_LIMIT:
        raise _query_invalid()
    return int(value)


def _choice(value: str | None, allowed: tuple[str, ...]) -> str | None:
    if value is None or value == "":
        return None
    if value not in allowed:
        raise _query_invalid()
    return value


def _like(q: str) -> str:
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def buyer_label(inv: EinvoiceRow) -> str:
    if inv.kind == "b2c":
        return CONSUMER
    return inv.buyer_name or inv.buyer_tax_id or "營業人（尚未填統編）"


def _source(inv: EinvoiceRow) -> dict[str, Any] | None:
    if inv.source_id is None or inv.source_kind is None:
        return None
    return {"kind": inv.source_kind, "id": str(inv.source_id), "doc_no": inv.source_doc_no}


def _allowance_totals(db: Session, ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not ids:
        return {}
    rows = db.execute(
        select(EinvoiceAllowanceRow.invoice_id, func.sum(EinvoiceAllowanceRow.total))
        .where(
            EinvoiceAllowanceRow.invoice_id.in_(ids),  # type: ignore[attr-defined]
            *adjust.live_allowances_filter(),
        )
        .group_by(EinvoiceAllowanceRow.invoice_id)
    ).all()
    return {invoice_id: int(total or 0) for invoice_id, total in rows}


def _prefetched(ctx: CommandContext, page: list[EinvoiceRow]) -> list[EinvoiceRow]:
    """清單的一頁：一次查好限制顯示，`item_out` 不再逐列查詢。"""
    mask.prefetch_restricted(ctx, EinvoiceRow.__tablename__, [inv.id for inv in page])
    return page


def item_out(ctx: CommandContext, inv: EinvoiceRow, allowance_total: int) -> dict[str, Any]:
    data = {
        "id": str(inv.id),
        "number": inv.number,
        "issued_at": _iso(inv.issued_at),
        "buyer_label": buyer_label(inv),
        "total_amount": inv.total_amount,
        "status": inv.status,
        "status_label": api.status_label(inv),
        "allowance_total": allowance_total,
        "source": _source(inv),
        "deadline_at": None if inv.status in _NO_DEADLINE else _iso(inv.store_deadline_at),
        "simulated": inv.provider == "simulated" or ctx.mode != "production",
    }
    # 停止利用而依法保留的發票（子專案 6 Task 20）：沒有老闆、會計、記帳士角色時買方個資為 null
    if mask.is_restricted(ctx, EinvoiceRow.__tablename__, inv.id):
        if inv.buyer_tax_id is None:
            data["buyer_label"] = None
        data[mask.RESTRICTED_KEY] = True
    return data


def _vat_bounds(ctx: CommandContext, value: str) -> tuple[date, date]:
    """營業稅期（`vat_period`，依公司的申報週期解讀）的第一天與最後一天。按月申報是那一個月
    （例如 `11511`）；按雙月申報要是雙數月，與發票期別相同。"""
    if _VAT_PERIOD_RE.fullmatch(value) is None:
        raise _query_invalid()
    year, month = int(value[:3]) + 1911, int(value[3:])
    if adjust.vat_cycle(ctx.db, ctx.require_workspace().id) == adjust.MONTHLY:
        first = date(year, month, 1)
        nxt = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
        return first, nxt - timedelta(days=1)
    if _PERIOD_RE.fullmatch(value) is None:
        raise _query_invalid()
    return period_range(value)


def list_invoices(ctx: CommandContext, query: dict[str, str | None]) -> dict[str, Any]:
    company_id = ctx.require_workspace().id
    vat_period = query.get("vat_period")
    if vat_period and query.get("period"):
        raise _query_invalid()
    if vat_period:
        return _list(ctx, company_id, query, *_vat_bounds(ctx, vat_period), by_period=None)
    period = query.get("period") or invoice_period(taipei_date(ctx.now))
    if _PERIOD_RE.fullmatch(period) is None:
        raise _query_invalid()
    first, last = period_range(period)
    return _list(ctx, company_id, query, first, last, by_period=period)


def _list(
    ctx: CommandContext,
    company_id: uuid.UUID,
    query: dict[str, str | None],
    first: date,
    last: date,
    *,
    by_period: str | None,
) -> dict[str, Any]:
    """`by_period` 有值時看發票期別（還沒開出的看建立時間）；None 時（營業稅期）看開立時間
    （還沒開出的看建立時間）。"""
    status = _choice(query.get("status"), INVOICE_STATUSES)
    kind = _choice(query.get("kind"), KINDS)
    origin = _choice(query.get("origin"), ORIGINS)
    q = (query.get("q") or "").strip()
    if len(q) > Q_MAX:
        raise _query_invalid()
    limit = _limit(query.get("limit"))
    start = datetime.combine(first, time(), tzinfo=TAIPEI)
    end = datetime.combine(last + timedelta(days=1), time(), tzinfo=TAIPEI)
    unissued = (
        (EinvoiceRow.period.is_(None))  # type: ignore[union-attr]
        & (EinvoiceRow.created_at >= start)  # type: ignore[operator]
        & (EinvoiceRow.created_at < end)  # type: ignore[operator]
    )
    if by_period is not None:
        matched = EinvoiceRow.period == by_period
    else:
        matched = (EinvoiceRow.issued_at >= start) & (EinvoiceRow.issued_at < end)  # type: ignore[operator]
    stmt = select(EinvoiceRow).where(EinvoiceRow.company_id == company_id, or_(matched, unissued))
    if status is not None:
        stmt = stmt.where(EinvoiceRow.status == status)
    if kind is not None:
        stmt = stmt.where(EinvoiceRow.kind == kind)
    if origin is not None:
        stmt = stmt.where(EinvoiceRow.origin == origin)
    if q:
        pattern = _like(q)
        stmt = stmt.where(
            or_(
                EinvoiceRow.number.ilike(pattern),  # type: ignore[union-attr]
                EinvoiceRow.buyer_tax_id.ilike(pattern),  # type: ignore[union-attr]
                EinvoiceRow.source_doc_no.ilike(pattern),  # type: ignore[union-attr]
            )
        )
    cursor = query.get("cursor")
    if cursor:
        created, last_id = decode_cursor(cursor)
        stmt = stmt.where(
            or_(
                EinvoiceRow.created_at < created,  # type: ignore[operator]
                (EinvoiceRow.created_at == created) & (EinvoiceRow.id < last_id),  # type: ignore[operator]
            )
        )
    rows = list(
        ctx.db.execute(
            stmt.order_by(
                EinvoiceRow.created_at.desc(),  # type: ignore[attr-defined]
                EinvoiceRow.id.desc(),  # type: ignore[attr-defined]
            ).limit(limit + 1)
        ).scalars()
    )
    page, more = rows[:limit], len(rows) > limit
    totals = _allowance_totals(ctx.db, [inv.id for inv in page])
    return {
        "items": [item_out(ctx, inv, totals.get(inv.id, 0)) for inv in _prefetched(ctx, page)],
        "next_cursor": encode_cursor(page[-1]) if more else None,
    }


# --- 明細 ---------------------------------------------------------------------------------


def _error(code: str | None, message: str | None) -> dict[str, Any] | None:
    return {"code": code, "message": message} if code else None


def _void_action(ctx: CommandContext, inv: EinvoiceRow, remaining: int) -> dict[str, Any]:
    mode: str | None
    if inv.status not in adjust.VOIDABLE_STATUSES or inv.issued_at is None:
        mode, explanation = None, adjust.MSG_NOT_ISSUED
    elif inv.request_kind == "sale":
        mode = None
        explanation = adjust.MSG_USE_RETURN.format(doc_no=inv.source_doc_no or "")
    elif adjust.deposit_applied(ctx.db, inv):
        mode, explanation = None, adjust.MSG_DEPOSIT_APPLIED
    else:
        check = adjust.can_void(ctx.db, inv, ctx.now)
        if check.allowed:
            mode, explanation = "void", MSG_VOID_B2B if inv.kind == "b2b" else MSG_VOID
        elif remaining > 0:
            mode, explanation = "allowance", check.reason or adjust.MSG_PREVIOUS_PERIOD
        else:
            mode, explanation = None, MSG_FULLY_ALLOWED
    permitted = routes.may_run(ctx, "einvoice.void") and (
        mode != "allowance" or routes.may_run(ctx, "einvoice.allowance.create")
    )
    return {"allowed": permitted and mode is not None, "mode": mode, "explanation": explanation}


def actions(ctx: CommandContext, inv: EinvoiceRow, refreshable: bool) -> dict[str, Any]:
    remaining = adjust.remaining_allowable(ctx.db, inv) if inv.number is not None else 0
    issued = inv.status in adjust.VOIDABLE_STATUSES and inv.issued_at is not None
    check = adjust.can_void(ctx.db, inv, ctx.now)
    if check.allowed and adjust.deposit_applied(ctx.db, inv):
        check = adjust.VoidCheck(False, adjust.MSG_DEPOSIT_APPLIED)
    cancel_allowed = routes.may_run(ctx, "einvoice.cancel_reissue") and check.allowed
    return {
        "void": _void_action(ctx, inv, remaining),
        "cancel_reissue": {
            "allowed": cancel_allowed,
            "explanation": MSG_CANCEL if check.allowed else check.reason,
        },
        "allowance": {
            "allowed": routes.may_run(ctx, "einvoice.allowance.create")
            and issued
            and remaining > 0,
            "remaining": remaining,
        },
        "retry": routes.may_run(ctx, manual.RETRY_ACTION) and manual.may_retry(inv),
        "retry_void": routes.may_run(ctx, voiding.RETRY_ACTION) and _void_stalled(ctx, inv),
        "fix": routes.may_run(ctx, "einvoice.fix_rejected") and manual.may_fix(inv),
        # 草稿建立時就有的問題（例如負數明細）確認一定 422；撥款資料已更新的要先更新草稿
        "issue_draft": routes.may_run(ctx, "einvoice.draft.issue")
        and inv.status == "draft"
        and inv.last_error_code is None
        and not refreshable,
        "refresh_draft": routes.may_run(ctx, "einvoice.draft.refresh") and refreshable,
        "proof_pdf": inv.kind == "b2b" and inv.number is not None and issued,
    }


def _void_stalled(ctx: CommandContext, inv: EinvoiceRow) -> bool:
    """作廢或註銷中的發票，送出工作已停止重試（可以按『重新送出作廢』）。"""
    if inv.status not in voiding.PENDING.values():
        return False
    rows = ctx.db.execute(
        select(EinvoiceVoidRow).where(
            EinvoiceVoidRow.invoice_id == inv.id,
            EinvoiceVoidRow.status.in_(("queued", "issuing")),  # type: ignore[attr-defined]
        )
    ).scalars()
    return any(voiding.stalled(ctx.db, row) for row in rows)


def _refreshable(ctx: CommandContext, inv: EinvoiceRow) -> bool:
    if inv.status != "draft" or inv.request_kind != drafts.KIND:
        return False
    return drafts.refreshable(ctx, inv)


def _allowance_out(ctx: CommandContext, row: EinvoiceAllowanceRow) -> dict[str, Any]:
    may = routes.may_run
    return {
        "id": str(row.id),
        "allowance_number": row.allowance_number,
        "provider_allowance_no": row.provider_allowance_no,
        "source_kind": row.source_kind,
        "issued_at": _iso(row.issued_at),
        "period": row.period,
        "tax_type_label": TAX_TYPE_LABELS.get(row.tax_type, row.tax_type),
        "amount": row.amount,
        "tax_amount": row.tax_amount,
        "total": row.total,
        "reason": row.reason,
        "status": row.status,
        "status_label": api.STATUS_LABELS.get(row.status, row.status),
        "last_error": _error(row.last_error_code, row.last_error_message),
        "row_version": row.row_version,
        "void_warning": allowances.void_warning(ctx.db, row),
        "actions": {
            "void": may(ctx, "einvoice.allowance.void")
            and row.status in ISSUED_STATUSES
            and not void_unconfirmed(row),
            "resolve_issue": may(ctx, "einvoice.allowance.resolve") and unconfirmed(row),
            "resolve_void": may(ctx, "einvoice.allowance.resolve_void") and void_unconfirmed(row),
            "retry_void": may(ctx, allowances.RETRY_VOID_ACTION)
            and allowances.void_stalled(ctx.db, row),
        },
    }


def _void_source(db: Session, row: EinvoiceVoidRow) -> tuple[str, str | None]:
    """作廢的來源：`return`（銷貨退回自動觸發，紀錄帶調整請求）或 `manual`；
    回（來源, 退回單號）。"""
    if row.request_id is None:
        return VOID_SOURCE_MANUAL, None
    return VOID_SOURCE_RETURN, allowances.request_doc_no(db, row.request_id)


def _void_out(db: Session, row: EinvoiceVoidRow) -> dict[str, Any]:
    source, doc_no = _void_source(db, row)
    return {
        "id": str(row.id),
        "kind": row.kind,
        "kind_label": VOID_KIND_LABELS.get(row.kind, row.kind),
        "source": source,
        "source_label": VOID_SOURCE_LABELS[source],
        "source_doc_no": doc_no,
        "reason": row.reason,
        "status": row.status,
        "status_label": VOID_STATUS_LABELS.get(row.status, row.status),
        "done_at": _iso(row.done_at),
        "last_error": _error(row.last_error_code, row.last_error_message),
    }


def _link(db: Session, invoice_id: uuid.UUID | None) -> dict[str, Any] | None:
    if invoice_id is None:
        return None
    other = db.get(EinvoiceRow, invoice_id)
    if other is None:
        return None
    return {"id": str(other.id), "number": other.number}


def load(ctx: CommandContext, rid: str) -> EinvoiceRow:
    try:
        invoice_id = uuid.UUID(rid)
    except ValueError:
        raise doc_missing() from None
    inv = ctx.db.get(EinvoiceRow, invoice_id)
    if inv is None or inv.company_id != ctx.require_workspace().id:
        raise doc_missing()
    return inv


def detail(ctx: CommandContext, rid: str) -> dict[str, Any]:
    inv = load(ctx, rid)
    db = ctx.db
    lines = db.execute(
        select(EinvoiceLineRow)
        .where(EinvoiceLineRow.invoice_id == inv.id)
        .order_by(EinvoiceLineRow.seq)  # type: ignore[arg-type]
    ).scalars()
    allowance_rows = list(
        db.execute(
            select(EinvoiceAllowanceRow)
            .where(EinvoiceAllowanceRow.invoice_id == inv.id)
            .order_by(EinvoiceAllowanceRow.created_at, EinvoiceAllowanceRow.id)  # type: ignore[arg-type]
        ).scalars()
    )
    voids = list(
        db.execute(
            select(EinvoiceVoidRow)
            .where(EinvoiceVoidRow.invoice_id == inv.id)
            .order_by(EinvoiceVoidRow.created_at, EinvoiceVoidRow.id)  # type: ignore[arg-type]
        ).scalars()
    )
    refreshable = _refreshable(ctx, inv)
    warnings = [{"code": "settlement_outdated", "label": MSG_REFRESH}] if refreshable else []
    if inv.status == "draft" and inv.last_error_code and inv.last_error_message:
        warnings.append({"code": inv.last_error_code, "label": inv.last_error_message})
    if inv.kind == "b2b":
        # 銷貨退回自動作廢的有統編發票：提醒聯絡買方（手動作廢時使用者已勾選聯絡過，不提醒）
        for row in voids:
            source, doc_no = _void_source(db, row)
            if source == VOID_SOURCE_RETURN and row.kind == "void" and row.status != "withdrawn":
                label = MSG_B2B_CONTACT_AUTO.format(doc_no=doc_no or "")
                warnings.append({"code": "b2b_contact_buyer", "label": label})
                break
    head = item_out(ctx, inv, adjust.allowed_total(db, inv.id))
    restricted = bool(head.get(mask.RESTRICTED_KEY))
    return {
        **head,
        "kind": inv.kind,
        "period": inv.period,
        "random_number": inv.random_number,
        "buyer_tax_id": inv.buyer_tax_id,
        "buyer_name": None if restricted else inv.buyer_name,
        "carrier": None if restricted else _carrier(ctx, inv),
        "donate_npoban": inv.donate_npoban,
        "print_mark": inv.print_mark,
        "tax_type_label": TAX_TYPE_LABELS.get(inv.tax_type, inv.tax_type),
        "remark": inv.remark,
        "amounts": {
            "sales_amount": inv.sales_amount,
            "zero_tax_sales_amount": inv.zero_tax_sales_amount,
            "free_tax_sales_amount": inv.free_tax_sales_amount,
            "tax_amount": inv.tax_amount,
            "total_amount": inv.total_amount,
            "net": inv.taxable_net + inv.zero_tax_sales_amount + inv.free_tax_sales_amount,
            "tax": inv.taxable_tax,
        },
        "lines": [
            {
                "seq": line.seq,
                "description": line.description,
                "qty": format(line.qty.normalize(), "f"),
                "unit_price_minor": line.unit_price_minor,
                "amount": line.amount,
                "tax_type": line.tax_type,
                "tax_type_label": TAX_TYPE_LABELS.get(line.tax_type, line.tax_type),
                "remark": line.remark,
            }
            for line in lines
        ],
        "allowances": [_allowance_out(ctx, row) for row in allowance_rows],
        "voids": [_void_out(db, row) for row in voids],
        "reissued_from": _link(db, inv.reissued_from_id),
        "reissued_to": _link(db, inv.reissued_to_id),
        "last_error": _error(inv.last_error_code, inv.last_error_message),
        "row_version": inv.row_version,
        "actions": actions(ctx, inv, refreshable),
        "warnings": warnings,
    }


# --- 驗證載具與捐贈碼 ---------------------------------------------------------------------


def verify(ctx: CommandContext, kind: str, code: str) -> dict[str, Any]:
    """見模組說明；不寫入、不是命令。"""
    mobile = kind == "mobile_barcode"
    pattern = MOBILE_BARCODE_RE if mobile else NPOBAN_RE
    if pattern.fullmatch(code) is None:
        return {"valid": False, "message": MSG_MOBILE_FORMAT if mobile else MSG_LOVE_FORMAT}
    company_id = ctx.require_workspace().id
    setting = ctx.db.get(EinvoiceSettingRow, company_id)
    if setting is None or setting.status not in (TESTING, LIVE):
        return {"valid": None, "message": MSG_NOT_SET_UP}
    environment = "live" if setting.status == LIVE else "test"
    try:
        provider = factory.get_provider(ctx.settings, ctx.db, company_id, environment=environment)
    except RuntimeError:
        return {"valid": None, "message": MSG_NOT_SET_UP}
    # 讀完設定與金鑰就結束讀取交易、交還連線，呼叫加值中心時不占著資料庫（修正回合 1 M-7）
    ctx.db.rollback()
    try:
        valid = provider.verify_mobile_barcode(code) if mobile else provider.verify_love_code(code)
    except ProviderError:
        return {"valid": None, "message": MSG_UNAVAILABLE}
    if valid is None:
        return {"valid": None, "message": MSG_UNAVAILABLE}
    if not valid:
        return {"valid": False, "message": MSG_MOBILE_MISSING if mobile else MSG_LOVE_MISSING}
    return {"valid": True, "message": None}
