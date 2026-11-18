"""平台訂單進件（細部設計 §5.6）：所有來源最後都經 `ingest(ctx, order)`，一次一張訂單。

1. **鎖定這張訂單**：`INSERT … ON CONFLICT (workspace_id, channel_account_id, external_order_id)
   DO NOTHING` 後 `SELECT … FOR UPDATE`（並行的兩個來源在這裡排隊）。通路帳號不屬於本公司 404
   `record_missing`。
2. **要不要採用**（`raw_digest` 一律由內容重算，不採用外部帶來的值）：
   - 內容雜湊相同 → `unchanged`，不寫任何東西；
   - `origin` 是 `api`／`push`／`open_api` 而 `observed_at` 比現存早 → `older_skipped`；
   - `origin == "file"` 而 `STATUS_RANK[新] < STATUS_RANK[現存]` → `older_skipped`（舊檔不讓狀態
     倒退）；
   - 否則採用並寫一列 `channel_order_revision`。
3. **比對商品**（`matching.match_lines`）：只在要建立銷售訂單時執行（細部設計 §5.7）；有問題 →
   設 `attention`，停在這裡。已有銷售訂單的取消、出貨不比對（只用銷售訂單的明細）。
4. **同步子專案 2**（`sync.apply`；子專案 2／4 的 4xx 錯誤在 SAVEPOINT 內轉成待處理）。沒有問題時
   清除先前的 `attention`；`STATUS_FACTS`（退貨、出貨後取消、認不得的狀態、銷售訂單已不能出貨）
   只在狀態改變的那次設定，標記已處理後不再出現。`invoice_hint_invalid`（建立時丟掉了不合法的
   發票資訊）有自己的生命週期：被其他待處理蓋過時記在 `attention_params.invoice_hint_invalid`，
   其他待處理清除後還原，只有對它本身「標記已處理」才清除。
   內容雜湊相同但有 `RETRYABLE` 的待處理時，照樣重跑第 3–6 步（不寫修訂，結果仍是 `unchanged`）。
   已封存的通路帳號 409 `record_archived`。
5. **事件**：建立銷售訂單時 `channel_order.accepted {schema, channel_order_id, channel_account_id,
   external_order_id, sales_order_id, origin, backorder, shortages: [{item_id, code, shortfall}]}`
   （裁定 R-30：`backorder = bool(shortages)`，`code` 由 `item_id` 查出）；狀態改變時
   `channel_order.status_changed {schema, channel_order_id, channel_account_id, external_order_id,
   status_before, status_after}`；`doc = DocRef("channel_order", id, external_order_id)`。
6. 依登記順序呼叫 `register_after_ingest` 的處理（Task 11 的平台物流同步）。

命令（模組 `channels`）：
- `channels.ingest_order`（`channels:write`，`allow_system=True`）：呼叫端以閉包傳入 handler
  （內含已解析的 `UnifiedOrder`，最後呼叫 `ingest`）；`payload` 只放識別用的鍵（見
  `api.ingest_payload`）。
- `channel_order.rematch {}`：以存著的 `unified` 重跑第 3–6 步。
- `channel_order.resolve {note, attention?}`：`attention` 是畫面看到的待處理代碼（選填）；給了
  而與目前的不同 409 `record_stale`（不把使用者沒看過的問題標記成已處理）。清除 `attention`，
  在修訂寫 `note`（空白 422 `reason_required`）；
  待處理是 `amount_changed_after_accept` 時，同時以目前內容為新的接單金額（使用者已核對過差異，
  之後的狀態更新不再重複提醒）。

稽核：`channel_order` 只記 `status`、`sales_order_id`、`attention` 與「訂單內容已變更」
（`unified` 是個資欄位）。
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from src.core.problem import Problem
from src.modules.channels import matching, sync
from src.modules.channels.adapters.base import find_adapter
from src.modules.channels.attention import explain
from src.modules.channels.connections import load_account, record_missing
from src.modules.channels.entity import ChannelOrderRevisionRow, ChannelOrderRow
from src.modules.channels.unified import (
    STATUS_RANK,
    UnifiedOrder,
    money_digest,
    parse_order,
    raw_digest,
)
from src.modules.einvoice.platforms import platform_name
from src.modules.erp.common import master
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.platform import audit, commands, events
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.records import parse_id, parse_record_version

MODULE = "channels"
WRITE = "channels:write"
INGEST = "channels.ingest_order"
REMATCH = "channel_order.rematch"
RESOLVE = "channel_order.resolve"
AUDIT_TARGET = "channel_order"
ACCEPTED_EVENT = "channel_order.accepted"
STATUS_EVENT = "channel_order.status_changed"
# 依「觀察時間」判斷新舊的來源（檔案沒有可靠的更新時間，改以狀態先後判斷）
TIMED_ORIGINS = frozenset({"api", "push", "open_api"})
NOTE_MAX = 500
# 內容沒變也會在下次同步自動重試的待處理（細部設計 §5.7「下次同步時自動重試」）：外部條件
# （商品編號、庫存、關帳、倉庫）可能已經修好
RETRYABLE = frozenset({"sku_missing", "sku_unknown", "stock_insufficient", "sync_failed"})
# 由平台狀態這個事實引起的待處理：只在狀態改變的那次採用時設定；使用者標記已處理後，
# 狀態沒再改變就不會再出現（重新比對與內容更新都不會讓它回來）
STATUS_FACTS = frozenset(
    {"return_requested", "cancelled_after_shipped", "unknown_status", sync.SO_NOT_OPEN}
)
# 「發票資訊已丟掉」的提醒有自己的生命週期：被其他待處理蓋過時存在 `attention_params` 的這個鍵，
# 其他待處理清除後還原；只有對這個提醒本身按「標記已處理」才清除
HINT_KEY = "invoice_hint_invalid"
AUDIT_FIELDS = ("status", "unified", "sales_order_id", "attention")
PERSONAL = frozenset({"unified"})

commands.register_production(
    MODULE,
    Command(INGEST, WRITE, "system", allow_system=True, label="進件通路訂單"),
    Command(REMATCH, WRITE, "update", label="重新比對"),
    Command(RESOLVE, WRITE, "update", label="標記待處理已處理"),
)
audit.register_table(ChannelOrderRow.__tablename__, AUDIT_FIELDS, personal=PERSONAL)
audit.register_target(AUDIT_TARGET, "平台訂單")

Result = Literal["created", "updated", "unchanged", "older_skipped"]


@dataclass
class IngestOutcome:
    channel_order_id: uuid.UUID
    result: Result
    attention: str | None
    sales_order_id: uuid.UUID | None


AfterIngest = Callable[[CommandContext, ChannelOrderRow, UnifiedOrder], None]
_AFTER_INGEST: list[AfterIngest] = []


def register_after_ingest(fn: AfterIngest) -> None:
    """登記進件（與重新比對）處理完之後要呼叫的函式，依登記順序執行；同一個函式不重複登記。"""
    if fn not in _AFTER_INGEST:
        _AFTER_INGEST.append(fn)


def unregister_after_ingest(fn: AfterIngest) -> None:
    """移除登記（測試用）。"""
    if fn in _AFTER_INGEST:
        _AFTER_INGEST.remove(fn)


# --- 讀取共用 -----------------------------------------------------------------------------


def load_order(
    ctx: CommandContext, channel_order_id: object, *, lock: bool = False
) -> ChannelOrderRow:
    """公司自己的平台訂單；不存在、屬於別家公司或 id 格式錯誤時 404 `record_missing`。"""
    parsed = parse_id(channel_order_id)
    if parsed is None:
        raise _order_missing()
    row = ctx.db.get(
        ChannelOrderRow,
        {"workspace_id": ctx.require_workspace().id, "id": parsed},
        with_for_update=lock or None,
        populate_existing=lock,
    )
    if row is None:
        raise _order_missing()
    return row


def _open_account(ctx: CommandContext, channel_account_id: object) -> ChannelAccountRow:
    """公司自己、未封存的通路帳號：別家公司的 404 `record_missing`；已封存的 409
    `record_archived`（封存的帳號不再接收訂單；檔案匯入在預檢時轉成該列的錯誤）。"""
    account = load_account(ctx.db, ctx.require_workspace().id, channel_account_id)
    if account.archived_at is not None:
        raise Problem(409, "record_archived", "這個通路帳號已封存，不再接收訂單")
    return account


def _order_missing() -> Problem:
    return Problem(404, "record_missing", "找不到這張平台訂單")


def _snapshot(row: ChannelOrderRow | None) -> dict[str, Any]:
    if row is None:
        return {}
    return {name: getattr(row, name) for name in AUDIT_FIELDS}


def _bump(ctx: CommandContext, row: ChannelOrderRow) -> None:
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)


def _revision(
    ctx: CommandContext,
    row: ChannelOrderRow,
    *,
    origin: str,
    digest: str,
    status_before: str | None,
    note: str | None = None,
) -> None:
    ctx.db.add(
        ChannelOrderRevisionRow(
            workspace_id=row.workspace_id,
            channel_order_id=row.id,
            at=ctx.now,
            origin=origin,
            raw_digest=digest,
            status_before=status_before,
            status_after=row.status,
            unified=row.unified,
            note=note,
        )
    )


# --- 第 1、2 步：鎖定與採用 ---------------------------------------------------------------


def _lock_row(
    ctx: CommandContext, account: ChannelAccountRow, order: UnifiedOrder, digest: str
) -> tuple[ChannelOrderRow, bool]:
    """建立（不存在時）並鎖定這張平台訂單；回傳 (資料列, 是否這次新建)。"""
    company_id = ctx.require_workspace().id
    inserted = ctx.db.execute(
        pg_insert(ChannelOrderRow)
        .values(
            workspace_id=company_id,
            id=uuid.uuid4(),
            channel_account_id=account.id,
            external_order_id=order.source.external_order_id,
            status=order.status,
            status_raw=order.status_raw,
            observed_at=order.source.observed_at,
            raw_digest=digest,
            unified=order.model_dump(mode="json"),
            money_digest=money_digest(order),
            attention_params={},
            row_version=1,
            created_at=ctx.now,
            updated_at=ctx.now,
        )
        .on_conflict_do_nothing(
            index_elements=["workspace_id", "channel_account_id", "external_order_id"]
        )
        .returning(ChannelOrderRow.id)  # type: ignore[arg-type]
    ).scalar_one_or_none()
    row = ctx.db.execute(
        select(ChannelOrderRow)
        .where(
            ChannelOrderRow.workspace_id == company_id,
            ChannelOrderRow.channel_account_id == account.id,
            ChannelOrderRow.external_order_id == order.source.external_order_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()
    return row, inserted is not None


def _decide(row: ChannelOrderRow, order: UnifiedOrder, digest: str) -> Result | None:
    """現存的訂單遇到新資料：不採用時回傳結果，採用時回 None。"""
    if digest == row.raw_digest:
        return "unchanged"
    if order.source.origin in TIMED_ORIGINS and order.source.observed_at < row.observed_at:
        return "older_skipped"
    if order.source.origin == "file" and STATUS_RANK[order.status] < STATUS_RANK[row.status]:
        return "older_skipped"
    return None


def decide(row: ChannelOrderRow, order: UnifiedOrder) -> Result | None:
    """`_decide` 的唯讀版本（檔案匯入的預檢用）：雜湊由內容重算。"""
    return _decide(row, order, raw_digest(order))


def _adopt(ctx: CommandContext, row: ChannelOrderRow, order: UnifiedOrder, digest: str) -> None:
    row.status = order.status
    row.status_raw = order.status_raw
    row.observed_at = order.source.observed_at
    row.raw_digest = digest
    row.unified = order.model_dump(mode="json")
    row.money_digest = money_digest(order)


# --- 第 3–6 步 ----------------------------------------------------------------------------


def _shortages(ctx: CommandContext, shortages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """子專案 2 的缺貨 `[{item_id, warehouse_id, shortfall}]` → `[{item_id, code, shortfall}]`
    （裁定 R-30：`code` 由 `item_id` 查出）。"""
    ids = {uuid.UUID(str(s["item_id"])) for s in shortages if s.get("item_id")}
    codes: dict[str, str] = {}
    if ids:
        rows = ctx.db.execute(
            select(ItemRow.id, ItemRow.code).where(
                ItemRow.workspace_id == ctx.require_workspace().id,
                ItemRow.id.in_(ids),  # type: ignore[attr-defined]
            )
        ).all()
        codes = {str(item_id): code for item_id, code in rows}
    out = []
    for s in shortages:
        item_id = str(s["item_id"]) if s.get("item_id") is not None else None
        shortfall = s.get("shortfall")
        out.append(
            {
                "item_id": item_id,
                "code": codes.get(item_id) if item_id is not None else None,
                "shortfall": str(shortfall) if shortfall is not None else None,
            }
        )
    return out


def _doc(row: ChannelOrderRow) -> events.DocRef:
    return events.DocRef("channel_order", row.id, row.external_order_id)


def _process(
    ctx: CommandContext,
    row: ChannelOrderRow,
    order: UnifiedOrder,
    account: ChannelAccountRow,
    *,
    status_changed: bool,
) -> None:
    """第 3–4 步與「建立銷售訂單」的事件、第 6 步；結果寫在 `row`。

    商品比對只在「要建立銷售訂單」時執行（細部設計 §5.7）：已有銷售訂單的取消、出貨與金額檢查
    只用銷售訂單自己的明細，商品之後被封存或改編號也不受影響；還沒接單就取消或未付款的訂單
    不需要比對，先前的比對待處理會被清除。`status_changed` 為假（重新比對、內容沒變的重試、
    狀態沒變的更新）時，`STATUS_FACTS` 的待處理不會重新出現。"""
    prior, prior_params = row.attention, dict(row.attention_params or {})
    hint = pending_hint(prior, prior_params)
    creating = row.sales_order_id is None and order.status in sync.CREATE_ON
    problems = matching.match_lines(ctx, order) if creating else []
    attention: str | None = None
    params: dict[str, Any] = {}
    if problems:
        first = problems[0]
        attention, params = first.code, dict(first.params)
        if len(problems) > 1:
            params["others"] = len(problems) - 1
    else:
        result = sync.apply(ctx, row, order, account)
        attention, params = result.attention, dict(result.params)
        hint = result.hint_invalid or hint
        if result.accepted is not None and row.sales_order_id is not None:
            shortages = _shortages(ctx, result.accepted.shortages)
            events.emit(
                ctx,
                ACCEPTED_EVENT,
                _doc(row),
                {
                    "schema": 1,
                    "channel_order_id": str(row.id),
                    "channel_account_id": str(row.channel_account_id),
                    "external_order_id": row.external_order_id,
                    "sales_order_id": str(row.sales_order_id),
                    "origin": order.source.origin,
                    "backorder": bool(shortages),
                    "shortages": shortages,
                },
            )
    if attention in STATUS_FACTS and not status_changed:
        # 已標記處理（或本來就沒有）就不再出現；還沒處理的照舊保留
        attention, params = (prior, prior_params) if prior == attention else (None, {})
    attention, params = with_hint(attention, params, hint)
    row.attention = attention
    row.attention_params = params
    ctx.db.add(row)
    ctx.db.flush()
    for fn in list(_AFTER_INGEST):
        fn(ctx, row, order)


def pending_hint(attention: str | None, params: dict[str, Any]) -> str | None:
    """還沒處理的「發票資訊已丟掉」提醒（錯誤碼）：正在顯示，或被其他待處理蓋過而記在 params。"""
    if attention == sync.HINT_INVALID:
        return params.get("code")
    value = params.get(HINT_KEY)
    return value if isinstance(value, str) else None


def with_hint(
    attention: str | None, params: dict[str, Any], hint: str | None
) -> tuple[str | None, dict[str, Any]]:
    """把還沒處理的發票資訊提醒放回去：沒有其他待處理時顯示它；有時記在 params，等清除後還原。"""
    params = {k: v for k, v in params.items() if k != HINT_KEY}
    if hint is None or attention == sync.HINT_INVALID:
        return attention, params
    if attention is None:
        return sync.HINT_INVALID, {"code": hint}
    return attention, {**params, HINT_KEY: hint}


def _state(row: ChannelOrderRow) -> dict[str, Any]:
    """決定要不要加 `row_version` 的欄位（稽核欄位以外，再加上待處理參數與雜湊）。"""
    return {
        **_snapshot(row),
        "attention_params": row.attention_params,
        "accepted_money_digest": row.accepted_money_digest,
        "raw_digest": row.raw_digest,
    }


def _finish(
    ctx: CommandContext,
    row: ChannelOrderRow,
    before: dict[str, Any],
    state_before: dict[str, Any] | None,
    *,
    force: bool = False,
) -> None:
    """既有的資料列有變動（或 `force`）時加版本，並寫稽核的目標與變動（訂單內容只記「已變更」）。
    這次新建的資料列（`state_before is None`）版本維持 1。"""
    if force or (state_before is not None and _state(row) != state_before):
        _bump(ctx, row)
    ctx.db.flush()
    changes = audit.diff(before, _snapshot(row), PERSONAL)
    audit.note(ctx, target_kind=AUDIT_TARGET, target_id=str(row.id), changes=changes or None)


def ingest(ctx: CommandContext, order: UnifiedOrder) -> IngestOutcome:
    """進件一張平台訂單（流程見模組說明）。"""
    account = _open_account(ctx, order.source.channel_account_id)
    digest = raw_digest(order)
    row, created = _lock_row(ctx, account, order, digest)
    state_before: dict[str, Any] | None = None
    if created:
        before: dict[str, Any] = {}
        status_before: str | None = None
    else:
        decided = _decide(row, order, digest)
        if decided == "unchanged" and row.attention in RETRYABLE:
            # 內容沒變，但待處理可能已經修好（商品、庫存、關帳）：重試第 3–6 步，不寫修訂
            before, state_before = _snapshot(row), _state(row)
            _process(ctx, row, order, account, status_changed=False)
            _finish(ctx, row, before, state_before)
            return IngestOutcome(row.id, decided, row.attention, row.sales_order_id)
        if decided is not None:
            audit.note(ctx, target_kind=AUDIT_TARGET, target_id=str(row.id), changes=None)
            return IngestOutcome(row.id, decided, row.attention, row.sales_order_id)
        before = _snapshot(row)
        state_before = _state(row)
        status_before = row.status
        _adopt(ctx, row, order, digest)
        ctx.db.add(row)
    _revision(ctx, row, origin=order.source.origin, digest=digest, status_before=status_before)
    if status_before is not None and status_before != row.status:
        events.emit(
            ctx,
            STATUS_EVENT,
            _doc(row),
            {
                "schema": 1,
                "channel_order_id": str(row.id),
                "channel_account_id": str(row.channel_account_id),
                "external_order_id": row.external_order_id,
                "status_before": status_before,
                "status_after": row.status,
            },
        )
    _process(ctx, row, order, account, status_changed=status_before != row.status)
    _finish(ctx, row, before, state_before)
    return IngestOutcome(
        row.id, "created" if created else "updated", row.attention, row.sales_order_id
    )


# --- 命令：重新比對、標記已處理 -----------------------------------------------------------


def stored_order(row: ChannelOrderRow) -> UnifiedOrder:
    """存著的統一訂單（重新驗證，雜湊由內容重算）。"""
    return parse_order(row.unified, row_no=0)


def rematch(ctx: CommandContext, rid: str | None, body: dict[str, Any], header: str | None) -> str:
    """以存著的 `unified` 重跑比對、同步、事件與登記的後續處理。"""
    expected = parse_record_version(header)
    master.only_keys(body, frozenset())
    row = load_order(ctx, rid, lock=True)
    if row.row_version != expected:
        raise master.stale(row.row_version)
    account = _open_account(ctx, row.channel_account_id)
    before, state_before = _snapshot(row), _state(row)
    _process(ctx, row, stored_order(row), account, status_changed=False)
    _finish(ctx, row, before, state_before)
    return str(row.id)


def resolve(ctx: CommandContext, rid: str | None, body: dict[str, Any], header: str | None) -> str:
    """清除待處理並在修訂紀錄寫下處理說明。"""
    expected = parse_record_version(header)
    master.only_keys(body, frozenset({"note", "attention"}))
    note = body.get("note")
    if not isinstance(note, str) or not note.strip():
        raise Problem(422, "reason_required", "請寫下怎麼處理的")
    note = note.strip()
    if len(note) > NOTE_MAX:
        raise Problem(422, "fields_invalid", f"處理說明最多 {NOTE_MAX} 個字")
    seen = body.get("attention")
    if seen is not None and not isinstance(seen, str):
        raise Problem(422, "fields_invalid", "欄位格式不正確", detail={"field": "attention"})
    row = load_order(ctx, rid, lock=True)
    if row.row_version != expected:
        raise master.stale(row.row_version)
    if seen is not None and seen != row.attention:
        # 畫面看到的待處理已經不是目前這一項：不要把沒看過的問題標記成已處理
        raise master.stale(row.row_version)
    before = _snapshot(row)
    if row.attention == "amount_changed_after_accept":
        row.accepted_money_digest = row.money_digest
    # 處理的是目前顯示的那一項；被它蓋住的發票資訊提醒要另外處理，所以還原它
    hint = (
        None
        if row.attention == sync.HINT_INVALID
        else pending_hint(row.attention, row.attention_params or {})
    )
    row.attention, row.attention_params = with_hint(None, {}, hint)
    _revision(
        ctx,
        row,
        origin=str(row.unified.get("source", {}).get("origin", "file")),
        digest=row.raw_digest,
        status_before=row.status,
        note=note,
    )
    _finish(ctx, row, before, None, force=True)
    return str(row.id)


# --- 待處理的白話 -------------------------------------------------------------------------


def attention_text(
    row: ChannelOrderRow, account: ChannelAccountRow | None
) -> dict[str, str] | None:
    """`row.attention` 的三段說明；沒有待處理時 None。"""
    if row.attention is None:
        return None
    kind = account.kind if account is not None else None
    adapter = find_adapter(kind) if kind is not None else None
    platform = platform_name(kind, account.display_name if account is not None else None)
    return explain(row.attention, row.attention_params or {}, adapter, platform=platform).out()


__all__ = [
    "INGEST",
    "IngestOutcome",
    "REMATCH",
    "RESOLVE",
    "attention_text",
    "decide",
    "ingest",
    "load_order",
    "record_missing",
    "register_after_ingest",
    "rematch",
    "resolve",
    "stored_order",
    "unregister_after_ingest",
]
