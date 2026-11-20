"""平台訂單的讀取（通路頁的訂單清單、詳情與待處理計數）。

- `list_orders(ctx, ...)`：`{items: [{id, channel_account_id, account_label, external_order_id,
  status, status_label, placed_at, order_total, attention, attention_text, sales_order:
  {id, doc_no} | null, updated_at, row_version, attention_actions: [{code, label}]}],
  next_cursor}`（`attention_actions` 是這項待處理可以按的動作，見 `attention.actions`），
  依建立時間新到舊。篩選：
  `channel_account_id`、`status`（`ORDER_STATUSES` 之一）、`attention`（`any` 表示有待處理，
  其他值是待處理代碼）、`q`（平台訂單編號部分相符）；`limit` 1–200，預設 50。
- `order_detail(ctx, id)`：清單欄位加上 `status_raw`、`attention_params`、`unified`、`timeline`、
  `row_version`。`unified` 的買方與收件人：有 `channels:write` 的角色（老闆、業務、倉管）看完整
  內容，其他角色（會計、記帳士）遮蔽為姓氏與電話末三碼（`privacy.masked_unified`）。
- `timeline: [{at, kind, text}]`，依時間排序：`revision`（每次採用與標記已處理）、`shipment` 與
  `invoice`（子專案 2 的 `order_view`，裁定 R-7；出貨與發票只有日期，`at` 是 `YYYY-MM-DD`）；
  `consignment`、`webhook` 由後續 Task 以 `register_timeline` 加入。
- `attention_count(ctx)`：`{total, by_account: {通路帳號 id: n}}`。
- 缺貨待補：接單時庫存不足（`channel_order.accepted` 事件的 `shortages` 不是空的）而還在待出貨
  的訂單，`status_label` 是「缺貨待補」（細部設計 §5.8）；缺貨明細取自事件紀錄（權威的接單結果），
  不另存一份（`accepted_shortages`，開放 API 也用）。
另一家公司的訂單與不存在一樣 404 `record_missing`。
"""

import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, tuple_

from src.core import clock
from src.core.problem import Problem, ensure
from src.modules.channels import ingest, privacy_source, sync
from src.modules.channels.adapters.base import find_adapter
from src.modules.channels.attention import actions as attention_actions
from src.modules.channels.attention import explain
from src.modules.channels.attention import helpers as attention_helpers
from src.modules.channels.entity import ChannelOrderRevisionRow, ChannelOrderRow
from src.modules.channels.ingest import ACCEPTED_EVENT, attention_text, load_order
from src.modules.channels.privacy import masked_unified
from src.modules.channels.unified import ORDER_STATUSES
from src.modules.channels.unified import status_label as order_status_label
from src.modules.einvoice.platforms import platform_name
from src.modules.erp.sales import api as sales_api
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.modules.erp.sales.entity import SalesOrderRow
from src.modules.privacy import mask
from src.platform import permissions
from src.platform.context import CommandContext
from src.platform.events import BusinessEventRow
from src.platform.records import parse_id

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
Q_MAX = 100
ATTENTION_ANY = "any"
# 看得到完整收件資料的權限（老闆、業務、倉管；會計與記帳士沒有）
FULL_PII = "channels:write"
ORIGIN_LABELS: dict[str, str] = {
    "file": "上傳報表",
    "api": "平台 API",
    "push": "平台通知",
    "open_api": "官網 API",
}
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICRO = timedelta(microseconds=1)
_CURSOR_RE = re.compile(r"([0-9]{1,20})_([0-9a-f-]{36})", re.ASCII)
_LIMIT_RE = re.compile(r"[0-9]{1,3}", re.ASCII)

BACKORDER_LABEL = "缺貨待補"
# 還沒出貨的狀態（缺貨待補只標在這個狀態）
AWAITING = "awaiting_shipment"

TimelineFn = Callable[[CommandContext, ChannelOrderRow], list[dict[str, Any]]]
_TIMELINE: list[TimelineFn] = []


def register_timeline(fn: TimelineFn) -> None:
    """後續 Task（託運單、webhook 投遞）登記訂單詳情時間軸的項目 `[{at, kind, text}]`。"""
    if fn not in _TIMELINE:
        _TIMELINE.append(fn)


def _invalid() -> Problem:
    return Problem(422, "query_invalid", "查詢條件不正確")


def _limit(value: str | None) -> int:
    if value is None or value == "":
        return DEFAULT_LIMIT
    if _LIMIT_RE.fullmatch(value) is None or not 1 <= int(value) <= MAX_LIMIT:
        raise _invalid()
    return int(value)


def _encode_cursor(row: ChannelOrderRow) -> str:
    return f"{(row.created_at - _EPOCH) // _MICRO}_{row.id}"


def _decode_cursor(value: str) -> tuple[datetime, uuid.UUID]:
    m = _CURSOR_RE.fullmatch(value)
    if m is None:
        raise _invalid()
    try:
        return _EPOCH + int(m.group(1)) * _MICRO, uuid.UUID(m.group(2))
    except (ValueError, OverflowError):
        raise _invalid() from None


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _accounts(ctx: CommandContext, ids: set[uuid.UUID]) -> dict[uuid.UUID, ChannelAccountRow]:
    if not ids:
        return {}
    rows = ctx.db.execute(
        select(ChannelAccountRow).where(
            ChannelAccountRow.company_id == ctx.require_workspace().id,
            ChannelAccountRow.id.in_(ids),  # type: ignore[attr-defined]
        )
    ).scalars()
    return {r.id: r for r in rows}


def _doc_nos(ctx: CommandContext, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    rows = ctx.db.execute(
        select(SalesOrderRow.id, SalesOrderRow.doc_no).where(
            SalesOrderRow.workspace_id == ctx.require_workspace().id,
            SalesOrderRow.id.in_(ids),  # type: ignore[attr-defined]
        )
    ).all()
    return {i: no for i, no in rows}


def _instant(value: object) -> str | None:
    """統一訂單裡的時間（JSON 字串）以與其他輸出相同的格式回傳。"""
    if not isinstance(value, str):
        return None
    try:
        return clock.iso(datetime.fromisoformat(value))
    except ValueError:
        return value


def accepted_shortages(
    db: Any, company_id: uuid.UUID, ids: set[uuid.UUID]
) -> dict[uuid.UUID, list[dict[str, Any]]]:
    """各平台訂單接單時的缺貨明細 `[{item_id, code, shortfall}]`（`channel_order.accepted` 事件，
    同一張訂單有多筆時取最後一筆）；沒有接單事件的訂單不在結果中。"""
    if not ids:
        return {}
    rows = db.execute(
        select(BusinessEventRow.doc_id, BusinessEventRow.payload)
        .where(
            BusinessEventRow.company_id == company_id,
            BusinessEventRow.doc_kind == "channel_order",
            BusinessEventRow.doc_id.in_(ids),  # type: ignore[union-attr]
            BusinessEventRow.event_type == ACCEPTED_EVENT,
        )
        .order_by(BusinessEventRow.seq)  # type: ignore[arg-type]
    ).all()
    out: dict[uuid.UUID, list[dict[str, Any]]] = {}
    for doc_id, payload in rows:
        shortages = payload.get("shortages") if isinstance(payload, dict) else None
        out[doc_id] = list(shortages) if isinstance(shortages, list) else []
    return out


def status_label(row: ChannelOrderRow, shortages: list[dict[str, Any]] | None) -> str:
    """狀態的白話；接單時缺貨而還沒出貨的訂單是「缺貨待補」。"""
    if row.status == AWAITING and shortages:
        return BACKORDER_LABEL
    return order_status_label(row.status, row.unified)


def _summary(
    row: ChannelOrderRow,
    account: ChannelAccountRow | None,
    doc_no: str | None,
    shortages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    unified = row.unified or {}
    amounts = unified.get("amounts") or {}
    return {
        "id": str(row.id),
        "channel_account_id": str(row.channel_account_id),
        "account_label": account.display_name if account is not None else None,
        "external_order_id": row.external_order_id,
        "status": row.status,
        "status_label": status_label(row, shortages),
        "placed_at": _instant(unified.get("placed_at")),
        "order_total": amounts.get("order_total"),
        "attention": row.attention,
        "attention_text": attention_text(row, account),
        "attention_actions": attention_actions(row.attention),
        "attention_helpers": attention_helpers(row.attention),
        "sales_order": (
            {"id": str(row.sales_order_id), "doc_no": doc_no}
            if row.sales_order_id is not None
            else None
        ),
        "updated_at": clock.iso(row.updated_at),
        "row_version": row.row_version,
    }


def list_orders(
    ctx: CommandContext,
    *,
    channel_account_id: str | None,
    status: str | None,
    attention: str | None,
    q: str | None,
    cursor: str | None,
    limit: str | None,
) -> dict[str, Any]:
    company_id = ctx.require_workspace().id
    n = _limit(limit)
    stmt = select(ChannelOrderRow).where(ChannelOrderRow.workspace_id == company_id)
    if channel_account_id:
        parsed = parse_id(channel_account_id)
        if parsed is None:
            raise _invalid()
        stmt = stmt.where(ChannelOrderRow.channel_account_id == parsed)
    if status:
        ensure(status in ORDER_STATUSES, 422, "query_invalid", "查詢條件不正確")
        stmt = stmt.where(ChannelOrderRow.status == status)
    if attention:
        if attention == ATTENTION_ANY:
            stmt = stmt.where(ChannelOrderRow.attention.is_not(None))  # type: ignore[union-attr]
        else:
            stmt = stmt.where(ChannelOrderRow.attention == attention)
    if q and q.strip():
        ensure(len(q) <= Q_MAX, 422, "query_invalid", "查詢條件不正確")
        pattern = f"%{_escape_like(q.strip())}%"
        stmt = stmt.where(
            ChannelOrderRow.external_order_id.ilike(pattern, escape="\\")  # type: ignore[attr-defined]
        )
    if cursor:
        at, last_id = _decode_cursor(cursor)
        stmt = stmt.where(
            tuple_(ChannelOrderRow.created_at, ChannelOrderRow.id) < tuple_(at, last_id)
        )
    stmt = stmt.order_by(
        ChannelOrderRow.created_at.desc(),  # type: ignore[attr-defined]
        ChannelOrderRow.id.desc(),  # type: ignore[attr-defined]
    ).limit(n + 1)
    rows = list(ctx.db.execute(stmt).scalars())
    more = len(rows) > n
    rows = rows[:n]
    accounts = _accounts(ctx, {r.channel_account_id for r in rows})
    doc_nos = _doc_nos(ctx, {r.sales_order_id for r in rows if r.sales_order_id is not None})
    shortages = accepted_shortages(ctx.db, company_id, {r.id for r in rows})
    return {
        "items": [
            _summary(
                r,
                accounts.get(r.channel_account_id),
                doc_nos.get(r.sales_order_id) if r.sales_order_id else None,
                shortages.get(r.id),
            )
            for r in rows
        ],
        "next_cursor": _encode_cursor(rows[-1]) if more else None,
    }


# --- 詳情與時間軸 -------------------------------------------------------------------------


def _revision_text(rev: ChannelOrderRevisionRow) -> str:
    if rev.note is not None:
        return f"標記已處理：{rev.note}"
    source = ORIGIN_LABELS.get(rev.origin, rev.origin)
    after = order_status_label(rev.status_after, rev.unified)
    if rev.status_before is None:
        return f"{source}：收到訂單（{after}）"
    if rev.status_before != rev.status_after:
        before = order_status_label(rev.status_before, rev.unified)
        return f"{source}：狀態 {before} → {after}"
    return f"{source}：訂單內容更新（{after}）"


def _timeline(ctx: CommandContext, row: ChannelOrderRow) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    revisions = ctx.db.execute(
        select(ChannelOrderRevisionRow)
        .where(
            ChannelOrderRevisionRow.workspace_id == row.workspace_id,
            ChannelOrderRevisionRow.channel_order_id == row.id,
        )
        .order_by(ChannelOrderRevisionRow.id)  # type: ignore[arg-type]
    ).scalars()
    for rev in revisions:
        out.append({"at": clock.iso(rev.at), "kind": "revision", "text": _revision_text(rev)})
    if row.sales_order_id is not None:
        view = sales_api.order_view(ctx.db, row.workspace_id, row.sales_order_id)
        for s in view.shipments if view is not None else []:
            shipping = " ".join(x for x in (s.carrier, s.tracking_no) if x)
            voided = "（已作廢）" if s.status == "voided" else ""
            text = f"出貨單 {s.doc_no}{voided}" + (f"：{shipping}" if shipping else "")
            out.append({"at": s.doc_date.isoformat(), "kind": "shipment", "text": text})
            if s.invoice_no:
                at = (s.invoice_date or s.doc_date).isoformat()
                out.append({"at": at, "kind": "invoice", "text": f"發票 {s.invoice_no}"})
    for fn in list(_TIMELINE):
        out.extend(fn(ctx, row))
    out.sort(key=lambda e: str(e["at"]))
    return out


def covered_hint(row: ChannelOrderRow, account: ChannelAccountRow | None) -> dict[str, str] | None:
    """被目前的待處理蓋住、之後還會再提醒的發票資訊問題（三段說明）；沒有時 None。"""
    params = row.attention_params or {}
    code = params.get(ingest.HINT_KEY)
    if row.attention is None or row.attention == sync.HINT_INVALID or not isinstance(code, str):
        return None
    kind = account.kind if account is not None else None
    platform = platform_name(kind, account.display_name if account is not None else None)
    adapter = find_adapter(kind) if kind is not None else None
    return explain(sync.HINT_INVALID, {"code": code}, adapter, platform=platform).out()


def order_detail(ctx: CommandContext, channel_order_id: object) -> dict[str, Any]:
    row = load_order(ctx, channel_order_id)
    account = _accounts(ctx, {row.channel_account_id}).get(row.channel_account_id)
    doc_no = None
    if row.sales_order_id is not None:
        doc_no = _doc_nos(ctx, {row.sales_order_id}).get(row.sales_order_id)
    shortages = accepted_shortages(ctx.db, row.workspace_id, {row.id}).get(row.id)
    out = _summary(row, account, doc_no, shortages)
    full = permissions.has(ctx.roles, FULL_PII)
    if mask.is_restricted(ctx, row.__tablename__, row.id):
        # 停止利用而依法保留（子專案 6 Task 20）：沒有老闆、會計、記帳士角色時買方個資為 null
        unified = privacy_source.restricted_unified(row.unified)
        out[mask.RESTRICTED_KEY] = True
    elif not full:
        unified = masked_unified(row.unified)
    else:
        # 有 `channels:write` 的角色（老闆、業務、倉管）要依收件人出貨：這是工作輸出，不遮罩
        unified = row.unified
    out.update(
        {
            "status_raw": row.status_raw,
            "attention_params": row.attention_params or {},
            "covered_hint": covered_hint(row, account),
            "unified": unified,
            "timeline": _timeline(ctx, row),
            "row_version": row.row_version,
        }
    )
    return out


def attention_count(ctx: CommandContext) -> dict[str, Any]:
    rows = ctx.db.execute(
        select(ChannelOrderRow.channel_account_id, func.count())
        .where(
            ChannelOrderRow.workspace_id == ctx.require_workspace().id,
            ChannelOrderRow.attention.is_not(None),  # type: ignore[union-attr]
        )
        .group_by(ChannelOrderRow.channel_account_id)
    ).all()
    by_account = {str(account_id): int(n) for account_id, n in rows}
    return {"total": sum(by_account.values()), "by_account": by_account}
