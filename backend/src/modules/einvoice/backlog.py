"""啟用前累積的發票與暫停中的發票（細部設計 §5.4；Task 8）。

累積待送有兩種：
- **還在等處理器的請求**：子專案 4 上線前（或公司還沒有電子發票設定時）就已存在、仍是
  `pending` 的子專案 2 發票請求（`invoice_requests.pending_page`）。
- **暫停的發票**：已建立但 `held_reason` 有值、還沒送出的 `queued` 發票：`not_live`（設定還沒
  啟用）、`paused`（關閉出貨時自動開立）、`suspended`（老闆暫停電子發票）。

- **還沒登錄發票的門市銷售單**（Task 10）：已過帳、`invoices_registered = false` 而且有發票的
  門市銷售單（子專案 2 `retail.api.unregistered_store_sales`，例如電子發票啟用前匯入的）。

- `page(ctx, query)`：另有 `actions: {send_held, register_store_sales}`（依權限與設定，Task 13）；
  `pending_requests[].kind_label`、`held_invoices[].held_reason_label`、`kind_label`。
  `store_sales` 是 `[{store_sale_id, doc_no, business_date, invoice_count}]`
  （依營業日，最多 `limit` 筆，發票一次查詢；補登之後下一批就會出現，所以不另外分頁）。
  兩份清單各自以游標分頁（裁定 R-32）：`requests_cursor`（上一頁最後一筆請求的 id）、
  `invoices_cursor`（上一頁最後一張發票的 `(created_at, id)`，格式同發票清單）、
  `limit`（預設 50、最多 200，兩份清單共用）。兩個游標不正確都回 422 `cursor_invalid`。
  依建立順序。這裡不讀通路平台的提醒（`einvoice_platform_reminder`），金額 0 的提醒
  （T7 修正回合 M-4）不會出現在累積待送裡。
- `release(ctx, body)`：設定必須是 `live`（否則 409 `einvoice_not_live`）。請求依 id 順序逐筆
  鎖住後交給處理器（`invoice_requests.accept_pending`）；發票依 id 順序鎖住，清掉
  `held_reason` 並排入送出。已經不是 `pending` 的請求、不是暫停中的發票（例如同時有人放行）
  略過不算。回傳處理的筆數。使用者明確選擇送出，所以兩者都不看 `auto_issue`：放行的請求若被
  處理器建成 `paused` 的發票，同樣清掉暫停原因並排入送出（修正回合 M-5）。
- `register_store_sales(ctx, body)`（`einvoice.backlog.register_store_sales`「補登門市銷售發票」）：
  `{store_sale_ids}`（一次最多 `RELEASE_MAX` 張）。處理器不適用（`enabled` 為 false）時 409
  `einvoice_not_ready`。依 id 順序以 `retail.api.lock_unregistered` 逐張鎖住門市銷售單並在鎖內
  重新確認仍是已過帳、還沒登錄（同時被作廢、或另一個補登已經做完的略過不算），交給門市發票登錄
  處理器 `register` 後以 `retail.api.record_invoice_registration` 寫回。回傳補登的張數。
- `hold_queued(ctx, reason)`：暫停電子發票時，把還沒送出、也沒有暫停的 `queued` 發票標示為
  `reason`（送出工作的開始段會略過暫停中的發票）。
- `requeue(ctx, setting, reasons)`：恢復或重新開啟自動開立時，`held_reason` 在 `reasons` 裡的
  發票依目前的設定重新判斷（`handler.held_reason`），不再暫停的就排入送出。
"""

import uuid
from typing import Any

from sqlmodel import select

from src.core import clock
from src.core.problem import Problem
from src.modules.einvoice import issuing
from src.modules.einvoice.api import HELD_LABELS
from src.modules.einvoice.entity import LIVE, EinvoiceRow, EinvoiceSettingRow
from src.modules.einvoice.handler import held_reason
from src.modules.einvoice.store_handler import EInvoiceStoreHandler
from src.modules.einvoice.views import decode_cursor, encode_cursor
from src.modules.erp import invoice_requests
from src.modules.erp.common import routes
from src.modules.erp.retail import api as retail_api
from src.modules.erp.retail.entity import StoreSaleRow
from src.platform.context import CommandContext

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
# 一次放行的上限（每份清單）
RELEASE_MAX = 200
HELD_REASONS = ("not_live", "paused", "suspended")
# 累積待送的種類名稱（Task 13：前端照登 `kind_label`、`held_reason_label`）
REQUEST_KIND_LABELS = {
    "sale": "出貨發票",
    "deposit": "訂金發票",
    "platform_periodic": "通路彙總發票",
}
MANUAL_LABEL = "手動開立"
RELEASE_ACTION = "einvoice.backlog.release"
REGISTER_STORE_SALES_ACTION = "einvoice.backlog.register_store_sales"
MSG_STORE_NOT_READY = "這家公司還不能登錄門市發票（電子發票沒有啟用或還沒有設定）"
MSG_NOT_LIVE = "電子發票還沒啟用（或已暫停），不能送出累積的發票。請先完成設定並啟用。"


def _query_invalid() -> Problem:
    return Problem(422, "query_invalid", "查詢條件不正確")


def _invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


def _limit(value: str | None) -> int:
    if value is None or value == "":
        return DEFAULT_LIMIT
    if not value.isascii() or not value.isdigit() or not 1 <= int(value) <= MAX_LIMIT:
        raise _query_invalid()
    return int(value)


def _request_cursor(value: str | None) -> int | None:
    """請求清單的游標（上一頁最後一筆的 id）；不正確時與發票游標同一個錯誤碼 `cursor_invalid`。"""
    if not value:
        return None
    if not value.isascii() or not value.isdigit() or len(value) > 18:
        raise Problem(422, "cursor_invalid", "分頁位置無效，請重新載入清單")
    return int(value)


def _total(content: dict[str, Any]) -> int | None:
    """請求的含稅總額（整數元）；沒有或不是整數時 None。"""
    try:
        return int(content.get("total"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _held_stmt(company_id: uuid.UUID) -> Any:
    return select(EinvoiceRow).where(
        EinvoiceRow.company_id == company_id,
        EinvoiceRow.status == "queued",
        EinvoiceRow.held_reason.is_not(None),  # type: ignore[union-attr]
    )


def _actions(ctx: CommandContext) -> dict[str, bool]:
    """依權限與設定狀態（Task 13 附錄 12）：`send_held` 是送出累積的請求與暫停的發票（要 `live`），
    `register_store_sales` 是補登門市銷售發票。"""
    setting = ctx.db.get(EinvoiceSettingRow, ctx.require_workspace().id)
    live = setting is not None and setting.status == LIVE
    return {
        "send_held": routes.may_run(ctx, RELEASE_ACTION) and live,
        "register_store_sales": routes.may_run(ctx, REGISTER_STORE_SALES_ACTION),
    }


def page(ctx: CommandContext, query: dict[str, str | None]) -> dict[str, Any]:
    company_id = ctx.require_workspace().id
    limit = _limit(query.get("limit"))
    after = _request_cursor(query.get("requests_cursor"))
    requests, next_request = invoice_requests.pending_page(
        ctx.db, company_id, after_id=after, limit=limit
    )
    stmt = _held_stmt(company_id)
    cursor = query.get("invoices_cursor")
    if cursor:
        created, last_id = decode_cursor(cursor)
        stmt = stmt.where(
            (EinvoiceRow.created_at > created)  # type: ignore[operator]
            | ((EinvoiceRow.created_at == created) & (EinvoiceRow.id > last_id))  # type: ignore[operator]
        )
    rows = list(
        ctx.db.execute(
            stmt.order_by(EinvoiceRow.created_at, EinvoiceRow.id).limit(limit + 1)  # type: ignore[arg-type]
        ).scalars()
    )
    held, more = rows[:limit], len(rows) > limit
    return {
        "store_sales": _store_sales(ctx, limit),
        "pending_requests": [
            {
                "request_id": row.id,
                "kind": row.kind,
                "kind_label": REQUEST_KIND_LABELS.get(row.kind, row.kind),
                "source_doc_no": row.source_doc_no,
                "total": _total(row.content),
                "occurred_at": row.content.get("occurred_at") or clock.iso(row.created_at),
            }
            for row in requests
        ],
        "held_invoices": [
            {
                "invoice_id": str(inv.id),
                "source_doc_no": inv.source_doc_no,
                "total_amount": inv.total_amount,
                "held_reason": inv.held_reason,
                "held_reason_label": HELD_LABELS.get(inv.held_reason or "", inv.held_reason),
                "kind_label": REQUEST_KIND_LABELS.get(inv.request_kind or "", MANUAL_LABEL),
            }
            for inv in held
        ],
        "actions": _actions(ctx),
        "pending_requests_next_cursor": str(next_request) if next_request is not None else None,
        "held_invoices_next_cursor": encode_cursor(held[-1]) if more else None,
    }


def _store_sales(ctx: CommandContext, limit: int) -> list[dict[str, Any]]:
    company_id = ctx.require_workspace().id
    pending = retail_api.unregistered_store_sales(ctx.db, company_id, limit=limit)
    if not pending:
        return []
    heads = {
        row.id: row
        for row in ctx.db.execute(
            select(StoreSaleRow).where(
                StoreSaleRow.workspace_id == company_id,
                StoreSaleRow.id.in_([sale_id for sale_id, _ in pending]),  # type: ignore[attr-defined]
            )
        ).scalars()
    }
    return [
        {
            "store_sale_id": str(sale_id),
            "doc_no": heads[sale_id].doc_no,
            "business_date": heads[sale_id].doc_date.isoformat(),
            "invoice_count": len(invoices),
        }
        for sale_id, invoices in pending
    ]


# --- 放行 ---------------------------------------------------------------------------------


def _ids(value: object, what: str, parse: Any) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > RELEASE_MAX:
        raise _invalid(f"{what}要是清單，一次最多 {RELEASE_MAX} 筆")
    out = []
    for item in value:
        try:
            out.append(parse(item))
        except (TypeError, ValueError):
            raise _invalid(f"{what}的格式不正確") from None
    return sorted(set(out))


def _request_id(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError
    return value


def _invoice_id(value: object) -> uuid.UUID:
    if not isinstance(value, str):
        raise ValueError
    return uuid.UUID(value)


def release(ctx: CommandContext, setting: EinvoiceSettingRow, body: dict[str, Any]) -> int:
    if not set(body) <= {"request_ids", "invoice_ids"}:
        raise _invalid("欄位不正確")
    request_ids = _ids(body.get("request_ids"), "發票請求", _request_id)
    invoice_ids = _ids(body.get("invoice_ids"), "發票", _invoice_id)
    if not request_ids and not invoice_ids:
        raise _invalid("請選擇要送出的發票請求或發票")
    if setting.status != LIVE:
        raise Problem(409, "einvoice_not_live", MSG_NOT_LIVE)
    done = 0
    # 請求先（依 id 順序）：銷貨請求先於它的退回請求，原發票先建立
    for request_id in request_ids:
        row = invoice_requests.lock(ctx, request_id)
        if row is not None and invoice_requests.accept_pending(ctx, row):
            # 處理器依 `auto_issue` 建成 `paused` 的發票：使用者明確選擇送出，與放行發票一致
            _send_paused(ctx, request_id)
            done += 1
    for invoice_id in invoice_ids:
        inv = issuing.lock_invoice(ctx, invoice_id)
        if inv is None or inv.status != "queued" or inv.held_reason is None:
            continue
        inv.held_reason = None
        issuing.touch(ctx, inv)
        issuing.enqueue_issue(ctx, inv)
        done += 1
    return done


def _send_paused(ctx: CommandContext, request_id: int) -> None:
    rows = _locked(
        ctx,
        _held_stmt(ctx.require_workspace().id).where(
            EinvoiceRow.request_id == request_id,
            EinvoiceRow.held_reason == "paused",
        ),
    )
    for inv in rows:
        inv.held_reason = None
        issuing.touch(ctx, inv)
        issuing.enqueue_issue(ctx, inv)


# --- 暫停與恢復 ---------------------------------------------------------------------------


def _locked(ctx: CommandContext, stmt: Any) -> list[EinvoiceRow]:
    return list(
        ctx.db.execute(
            stmt.order_by(EinvoiceRow.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalars()
    )


def hold_queued(ctx: CommandContext, reason: str) -> int:
    company_id = ctx.require_workspace().id
    rows = _locked(
        ctx,
        select(EinvoiceRow).where(
            EinvoiceRow.company_id == company_id,
            EinvoiceRow.status == "queued",
            EinvoiceRow.held_reason.is_(None),  # type: ignore[union-attr]
        ),
    )
    for inv in rows:
        inv.held_reason = reason
        issuing.touch(ctx, inv)
    ctx.db.flush()
    return len(rows)


def requeue(ctx: CommandContext, setting: EinvoiceSettingRow, reasons: tuple[str, ...]) -> int:
    rows = _locked(
        ctx,
        _held_stmt(setting.company_id).where(
            EinvoiceRow.held_reason.in_(reasons)  # type: ignore[union-attr]
        ),
    )
    released = 0
    for inv in rows:
        new = held_reason(setting)
        if new == inv.held_reason:
            continue
        inv.held_reason = new
        issuing.touch(ctx, inv)
        if new is None:
            issuing.enqueue_issue(ctx, inv)
            released += 1
    ctx.db.flush()
    return released


# --- 門市銷售補登（Task 10）---------------------------------------------------------------


def register_store_sales(ctx: CommandContext, body: dict[str, Any]) -> int:
    if set(body) != {"store_sale_ids"}:
        raise _invalid("請選擇要補登發票的門市銷售單")
    ids = _ids(body.get("store_sale_ids"), "門市銷售單", _invoice_id)
    if not ids:
        raise _invalid("請選擇要補登發票的門市銷售單")
    handler = EInvoiceStoreHandler()
    if not handler.enabled(ctx):
        # 處理器不適用時會回空的結果，不能拿它把門市銷售單標成已登錄（裁定 R-15）
        raise Problem(409, "einvoice_not_ready", MSG_STORE_NOT_READY)
    done = 0
    # 依 id 順序逐張鎖住並在鎖內重新確認（與作廢同一個鎖順序：門市銷售單 → 發票）
    for sale_id in ids:
        invoices = retail_api.lock_unregistered(ctx, sale_id)
        if invoices is None:
            continue
        result = handler.register(ctx, sale_id, invoices)
        retail_api.record_invoice_registration(ctx, sale_id, result)
        done += 1
    return done
