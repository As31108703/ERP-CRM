"""平台訂單報表的匯入種類（計畫裁定 5：沿用子專案 2 的檔案匯入框架）。

每個轉接器的每個 `FileKind(kind="orders")` 登記一個 `ImportKind`：
`kind=f"channel_orders_{adapter_kind}"`、模組 `channels`、`channels:write`／`channels:read`、
`max_rows=100000`，欄位是轉接器的 `fields(file_kind)`（`FieldDef.label` 就是平台欄名，框架的表頭
完全相符自動對上；使用者改過的欄位位置存在 `imp_format`）。上傳參數 `{channel_account_id}`：
不屬於本公司或種類不符 404 `record_missing`。

**預檢**（只讀，不寫任何訂單）：依 `order_id` 欄分組後交給轉接器的 `parse_orders`，每張訂單的
第一列帶訂單層級的結果，其他列是 `same_order`（訂單有錯時同樣是 error，要略過就整張略過）：

| 結果 | 等級 | 說明 |
|---|---|---|
| `new_order` | ok | 新訂單 |
| `status_update` / `content_update` | ok | 已存在，狀態（或內容）有更新 |
| `unchanged` / `older_skipped` | existing | 已存在，內容相同／是較舊的資料（不會倒退） |
| `sku_missing` / `sku_unknown` / `unknown_status` | warning | 會匯入，但會進「待處理」 |
| `RowError` 的代碼、`record_archived` | error | 這張訂單不能匯入 |

warning 的 `params.existing` 記下它是不是已存在的訂單、`params.status_changed` 記下狀態有沒有更新。
預檢的結果只依檔案內容、上傳時間（`imp_batch.created_at`）與資料庫現況而定，確認時重跑結果相同
（框架以此判斷 `batch_changed`）。

**確認**（`commit`，在確認命令的交易內）：沒有略過、沒有錯誤列的訂單寫進 `channel_import_order`
（`seq` 依檔案順序、`row_no` 是第一列、`unified` 是統一格式，`status='pending'`）；有任何一列被
略過或有錯的訂單整張不匯入（略過一列就是略過整張訂單，不會只匯入一部分商品）。寫一列
`channel_import_progress`（`status='queued'`），排入 `channels.import_commit {batch_id}`
（`dedup_key=f"import_commit:{batch_id}"`），結果是批次 id。

**摘要**（`summary_out`）：`GET /api/v1/channels/imports/{batch_id}/summary` 的內容，見 `router`。
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from sqlmodel import col, select

from src.core.problem import Problem
from src.modules.channels import matching, sync
from src.modules.channels.adapters.base import (
    ChannelAdapter,
    FileKind,
    Row,
    all_adapters,
    get_adapter,
)
from src.modules.channels.attention import AttentionText, explain
from src.modules.channels.connections import load_account, record_missing
from src.modules.channels.entity import ChannelOrderRow
from src.modules.channels.imports.commit_job import (
    JOB_KIND,
    ChannelImportOrderRow,
    ChannelImportProgressRow,
    dedup_key,
)
from src.modules.channels.imports.detect import MAX_ROWS
from src.modules.channels.ingest import decide
from src.modules.channels.unified import RowError, UnifiedOrder
from src.modules.einvoice.platforms import platform_name
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.platform import jobs
from src.platform.context import CommandContext
from src.platform.fileimport import service
from src.platform.fileimport.entity import ImpBatchRow, ImpRowRow
from src.platform.fileimport.kinds import (
    CommitResult,
    ImportKind,
    NormalizedRow,
    RowResult,
    get_kind,
    message,
    register_kind,
)

MODULE = "channels"
WRITE = "channels:write"
READ = "channels:read"
KIND_PREFIX = "channel_orders_"
# 每種訂單報表都有這個欄位鍵：平台訂單編號（分組用）
ORDER_ID = "order_id"
# 報表有賣場編號欄時的欄位鍵（多個賣場時用來決定是哪一個）
SHOP_ID = "shop_id"
SAME_ORDER = "same_order"
WARNINGS = frozenset({"sku_missing", "sku_unknown", "unknown_status"})

MESSAGES: dict[str, str] = {
    "new_order": "新訂單 {external_order_id}",
    "status_update": "訂單 {external_order_id} 已存在，狀態有更新",
    "content_update": "訂單 {external_order_id} 已存在，內容有更新",
    "unchanged": "訂單 {external_order_id} 已存在，內容相同",
    "older_skipped": "訂單 {external_order_id} 已有較新的資料，這份報表的內容較舊，不會更新",
    "same_order": "與第 {first_row} 列是同一張訂單",
    "sku_missing": "訂單 {external_order_id} 的商品「{name}」沒有填貨號，匯入後會進待處理",
    "sku_unknown": (
        "訂單 {external_order_id} 的商品「{name}」的貨號「{sku}」在本系統找不到商品，"
        "匯入後會進待處理"
    ),
    "unknown_status": "訂單 {external_order_id} 的狀態「{status_raw}」系統認不得，匯入後會進待處理",
    "record_archived": "這個通路帳號已封存，不再接收訂單",
    "amount_invalid": "第 {row_no} 列的「{field_label}」不是金額，看到的是「{value}」",
    "amount_not_integer": (
        "第 {row_no} 列的金額是 {value}，平台訂單金額應該是整數元。"
        "請確認下載的報表是否為『訂單報表』而不是『商品報表』"
    ),
    "quantity_invalid": "第 {row_no} 列的數量應該是大於 0 的數字，看到的是「{value}」",
    "time_invalid": "第 {row_no} 列的「{field_label}」不是看得懂的日期時間",
    "order_rows_inconsistent": (
        "第 {row_no} 列的「{field_label}」與同一張訂單的第 {first_row} 列不同，請確認報表沒有被改過"
    ),
    "order_id_missing": "第 {row_no} 列沒有訂單編號",
    "order_invalid": "這張訂單的資料不完整或格式不符（{field}），請確認報表沒有被改過",
}
ERROR_REASON = "這張訂單的資料沒辦法轉成訂單，系統不會自己猜。"
ERROR_FIX = "請確認下載的是平台後台的訂單報表、而且沒有改過內容，重新下載後再上傳，或略過這張訂單。"


@dataclass
class OrderPlan:
    """一張訂單的預檢結果。"""

    row_nos: list[int]
    external_order_id: str
    level: str
    code: str
    params: dict[str, Any]
    order: UnifiedOrder | None


def import_kind_of(adapter_kind: str) -> str:
    return f"{KIND_PREFIX}{adapter_kind}"


def _orders_file_kind(k: ImportKind) -> tuple[ChannelAdapter, FileKind]:
    adapter = get_adapter(k.kind.removeprefix(KIND_PREFIX))
    found = next(f for f in adapter.file_kinds() if f.import_kind == k.kind)
    return adapter, found


def _rows(rows: list[NormalizedRow]) -> list[Row]:
    return [
        (r.row_no, {key: (v if isinstance(v, str) else "") for key, v in r.values.items()})
        for r in rows
    ]


def _group(rows: list[Row]) -> dict[str, list[Row]]:
    groups: dict[str, list[Row]] = {}
    for row in rows:
        groups.setdefault(row[1].get(ORDER_ID, "").strip(), []).append(row)
    return groups


def _parse(
    adapter: ChannelAdapter, account: ChannelAccountRow, group: list[Row], observed_at: Any
) -> UnifiedOrder | RowError:
    results = list(adapter.parse_orders(group, account, observed_at=observed_at))
    error = next((r for r in results if isinstance(r, RowError)), None)
    if error is not None or not results:
        return error or RowError(group[0][0], None, "order_invalid", {"field": None})
    return results[0]


def _error_params(exc: RowError, external_order_id: str) -> dict[str, Any]:
    return {
        "row_no": exc.row_no,
        "field": exc.field,
        **exc.params,
        "external_order_id": external_order_id,
    }


def plan_orders(
    ctx: CommandContext, k: ImportKind, batch: ImpBatchRow, rows: list[NormalizedRow]
) -> list[OrderPlan]:
    adapter, _fk = _orders_file_kind(k)
    company_id = ctx.require_workspace().id
    account = load_account(ctx.db, company_id, batch.params.get("channel_account_id"))
    groups = _group(_rows(rows))
    existing = (
        {
            row.external_order_id: row
            for row in ctx.db.exec(
                select(ChannelOrderRow).where(
                    ChannelOrderRow.workspace_id == company_id,
                    ChannelOrderRow.channel_account_id == account.id,
                    col(ChannelOrderRow.external_order_id).in_(list(groups)),
                )
            ).all()
        }
        if groups
        else {}
    )
    parsed_orders = {
        order_id: _parse(adapter, account, group, batch.created_at)
        for order_id, group in groups.items()
    }
    # 整份檔案的貨號一次查完（預檢在公司列鎖內，不逐張查）
    skus: set[str] = set()
    for parsed in parsed_orders.values():
        if isinstance(parsed, UnifiedOrder):
            skus |= matching.skus_of(parsed)
    found = matching.find_items(ctx, skus)
    plans: list[OrderPlan] = []
    for order_id, group in groups.items():
        row_nos = [r[0] for r in group]
        parsed = parsed_orders[order_id]
        if isinstance(parsed, RowError):
            plans.append(
                OrderPlan(
                    row_nos, order_id, "error", parsed.code, _error_params(parsed, order_id), None
                )
            )
            continue
        base = {"external_order_id": order_id, "row_no": row_nos[0]}
        if account.archived_at is not None:
            plans.append(OrderPlan(row_nos, order_id, "error", "record_archived", base, None))
            continue
        plans.append(_classify(row_nos, order_id, parsed, existing.get(order_id), base, found))
    return plans


def _classify(
    row_nos: list[int],
    order_id: str,
    order: UnifiedOrder,
    row: ChannelOrderRow | None,
    base: dict[str, Any],
    found: dict[str, Any],
) -> OrderPlan:
    if row is not None:
        decided = decide(row, order)
        if decided in ("unchanged", "older_skipped"):
            return OrderPlan(row_nos, order_id, "existing", decided, base, order)
        status_changed = row.status != order.status
        creating = row.sales_order_id is None and order.status in sync.CREATE_ON
        ok_code = "status_update" if status_changed else "content_update"
    else:
        status_changed = True
        creating = order.status in sync.CREATE_ON
        ok_code = "new_order"
    flags = {"existing": row is not None, "status_changed": status_changed}
    if order.status == "unknown" and status_changed:
        params = {**base, **flags, "status_raw": order.status_raw or ""}
        return OrderPlan(row_nos, order_id, "warning", "unknown_status", params, order)
    problems = matching.problems_of(order, found) if creating else []
    if problems:
        first = problems[0]
        params = {**base, **flags, "sku": None, "name": "", **first.params}
        if len(problems) > 1:
            params["others"] = len(problems) - 1
        return OrderPlan(row_nos, order_id, "warning", first.code, params, order)
    return OrderPlan(row_nos, order_id, "ok", ok_code, base, order)


def _precheck(
    k: ImportKind,
) -> Callable[[CommandContext, ImpBatchRow, list[NormalizedRow]], list[RowResult]]:
    def precheck(
        ctx: CommandContext, batch: ImpBatchRow, rows: list[NormalizedRow]
    ) -> list[RowResult]:
        out: list[RowResult] = []
        for plan in plan_orders(ctx, k, batch, rows):
            first, *others = plan.row_nos
            out.append(RowResult(first, plan.level, plan.code, plan.params))  # type: ignore[arg-type]
            other_level = "error" if plan.level == "error" else "ok"
            for row_no in others:
                params = {"first_row": first, "external_order_id": plan.external_order_id}
                out.append(RowResult(row_no, other_level, SAME_ORDER, params))  # type: ignore[arg-type]
        return out

    return precheck


def _blocked_orders(ctx: CommandContext, batch: ImpBatchRow) -> set[str]:
    """有任何一列被略過或有錯的訂單編號（整張不匯入）。"""
    rows = ctx.db.exec(select(ImpRowRow).where(ImpRowRow.batch_id == batch.id)).all()
    return {
        str((r.values or {}).get(ORDER_ID) or "").strip()
        for r in rows
        if r.skipped or r.level == "error"
    }


def _commit(
    k: ImportKind,
) -> Callable[[CommandContext, ImpBatchRow, list[ImpRowRow]], CommitResult]:
    def commit(ctx: CommandContext, batch: ImpBatchRow, rows: list[ImpRowRow]) -> CommitResult:
        adapter, _fk = _orders_file_kind(k)
        company_id = ctx.require_workspace().id
        account = load_account(ctx.db, company_id, batch.params.get("channel_account_id"))
        blocked = _blocked_orders(ctx, batch)
        normalized = [NormalizedRow(r.row_no, dict(r.values), list(r.raw)) for r in rows]
        groups = _group(_rows(normalized))
        staged: list[tuple[int, str, UnifiedOrder]] = []
        for order_id, group in groups.items():
            if order_id in blocked or not order_id:
                continue
            parsed = _parse(adapter, account, group, batch.created_at)
            if isinstance(parsed, UnifiedOrder):
                staged.append((group[0][0], order_id, parsed))
        ctx.db.add(
            ChannelImportProgressRow(
                batch_id=batch.id,
                workspace_id=company_id,
                channel_account_id=account.id,
                total=len(staged),
                uploaded_by=batch.created_by,
                created_at=ctx.now,
                updated_at=ctx.now,
            )
        )
        ctx.db.flush()
        for seq, (row_no, order_id, order) in enumerate(staged, start=1):
            ctx.db.add(
                ChannelImportOrderRow(
                    batch_id=batch.id,
                    seq=seq,
                    row_no=row_no,
                    external_order_id=order_id,
                    unified=order.model_dump(mode="json"),
                    updated_at=ctx.now,
                )
            )
        ctx.db.flush()
        jobs.enqueue(ctx, JOB_KIND, {"batch_id": str(batch.id)}, dedup_key=dedup_key(batch.id))
        return CommitResult(str(batch.id), {"orders": len(staged)})

    return commit


def _params(adapter_kind: str) -> Callable[[CommandContext, dict[str, Any]], dict[str, Any]]:
    def params(ctx: CommandContext, body: dict[str, Any]) -> dict[str, Any]:
        if set(body) != {"channel_account_id"} or not isinstance(body["channel_account_id"], str):
            raise Problem(422, "payload_invalid", "請指定這份報表是哪個通路帳號的")
        account = load_account(ctx.db, ctx.require_workspace().id, body["channel_account_id"])
        if account.kind != adapter_kind:
            raise record_missing()
        return {"channel_account_id": str(account.id)}

    return params


def register_orders(adapter: ChannelAdapter) -> None:
    """登記轉接器的訂單報表（同名重複登記時取代）。"""
    for fk in adapter.file_kinds():
        if fk.kind != "orders":
            continue
        fields = adapter.fields(fk)
        if fk.import_kind != import_kind_of(adapter.kind) or not any(
            f.key == ORDER_ID for f in fields
        ):
            raise ValueError(f"通路 {adapter.kind} 的訂單報表設定不符")
        k = ImportKind(
            kind=fk.import_kind,
            module=MODULE,
            permission=WRITE,
            read_permission=READ,
            label=fk.label,
            fields=fields,
            max_rows=MAX_ROWS,
            params=_params(adapter.kind),
            precheck=lambda *_a: [],
            commit=lambda *_a: "",
            messages=MESSAGES,
        )
        register_kind(replace(k, precheck=_precheck(k), commit=_commit(k)))


def orders_kind(kind: str) -> ImportKind | None:
    """匯入種類名稱 → 平台訂單報表的匯入種類；不是訂單報表時 None。"""
    k = get_kind(kind)
    return k if k is not None and k.kind.startswith(KIND_PREFIX) else None


# --- 摘要 ---------------------------------------------------------------------------------


def _text(
    k: ImportKind, code: str, params: dict[str, Any], account: ChannelAccountRow
) -> AttentionText:
    adapter = get_adapter(account.kind)
    platform = platform_name(account.kind, account.display_name)
    if code in WARNINGS or code == "amount_not_integer":
        return explain(code, params, adapter, platform=platform)
    return AttentionText(message(k, code, params), ERROR_REASON, ERROR_FIX)


def _order_id(r: ImpRowRow) -> str:
    params = r.params or {}
    return str((r.values or {}).get(ORDER_ID) or params.get("external_order_id") or "").strip()


def summary_out(ctx: CommandContext, k: ImportKind, batch: ImpBatchRow) -> dict[str, Any]:
    _adapter, fk = _orders_file_kind(k)
    account = load_account(ctx.db, batch.company_id, batch.params.get("channel_account_id"))
    rows = list(
        ctx.db.exec(
            select(ImpRowRow).where(ImpRowRow.batch_id == batch.id).order_by(col(ImpRowRow.row_no))
        ).all()
    )
    counts = dict.fromkeys(
        ("total", "new", "existing", "status_update", "older_skipped", "attention", "skipped"), 0
    )
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    # 任何一列被略過的訂單：確認時整張不匯入，不算新增、已存在或需要處理
    skipped = {_order_id(r) for r in rows if r.skipped and _order_id(r)}
    for r in rows:
        params = r.params or {}
        order_id = _order_id(r)
        if r.code == SAME_ORDER or r.level is None:
            continue
        if order_id and order_id in seen:
            continue
        seen.add(order_id)
        counts["total"] += 1
        if r.skipped or (order_id and order_id in skipped):
            counts["skipped"] += 1
            continue
        existing = (
            r.level == "existing"
            or r.code in ("status_update", "content_update")
            or (r.level == "warning" and bool(params.get("existing")))
        )
        if r.level in ("ok", "warning") and not existing:
            counts["new"] += 1
        if existing:
            counts["existing"] += 1
        if r.code == "status_update" or (
            r.level == "warning" and params.get("existing") and params.get("status_changed")
        ):
            counts["status_update"] += 1
        if r.code == "older_skipped":
            counts["older_skipped"] += 1
        if r.level in ("warning", "error"):
            counts["attention"] += 1
            code = r.code or "order_invalid"
            items.append(
                {
                    "row_no": r.row_no,
                    "external_order_id": order_id or None,
                    # warning：會匯入但進待處理；error：這張訂單不能匯入，要修正檔案或略過
                    "level": r.level,
                    "code": code,
                    "text": _text(k, code, params, account).out(),
                }
            )
    headline = (
        f"這是{fk.label}，共 {counts['total']} 筆：新訂單 {counts['new']} 筆、"
        f"已存在 {counts['existing']} 筆（其中 {counts['status_update']} 筆狀態有更新）"
    )
    sentence = f"會新增 {counts['new']} 筆訂單，{counts['attention']} 筆需要你處理"
    progress = ctx.db.get(ChannelImportProgressRow, batch.id, populate_existing=True)
    return {
        "batch_id": str(batch.id),
        "import_kind": batch.kind,
        "status": batch.status,
        "label": fk.label,
        "channel_account": {"id": str(account.id), "display_name": account.display_name},
        "headline": headline,
        "sentence": sentence,
        "orders": {key: counts[key] for key in counts if key != "total"}
        | {"total": counts["total"]},
        "unparsable_rows": sum(1 for r in rows if r.level == "error" and not r.skipped),
        "attention_items": items,
        "previous_upload": service.previous_upload(ctx.db, batch),
        "progress": (
            {
                "status": progress.status,
                "total": progress.total,
                "done": progress.done,
                "failed": progress.failed,
            }
            if progress is not None
            else None
        ),
    }


for _adapter in all_adapters():
    register_orders(_adapter)
