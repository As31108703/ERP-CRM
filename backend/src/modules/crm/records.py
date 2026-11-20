"""CRM 通用紀錄（customers、contacts、deals、cases、tasks、milestones）的建立、更新與查找
（B§3.2）。crm 與 projects 的命令共用；services 等模組以 `find_record(ctx, "cases", id)` 取得案件。

欄位、長度與集合等常數放在 `platform/records`，供快照與一致性檢查共用。

正式模式（`ctx.mode == "production"`）另外：
- 更新、封存、還原必須帶 `If-Match-Record`（紀錄的 `row_version`），成功後 `row_version + 1`；
- 已封存的紀錄不能更新（409 record_archived）；新建或改指向已封存的客戶也是 409 record_archived；
- 一致性檢查只檢查這次寫入的紀錄的參照，由 Session 的 flush 事件自動收集
  （見 `invariants.check_references`），不載入整家公司的紀錄。
模擬模式的行為不變（不讀寫 row_version、archived_at）。
"""

import json
import uuid
from collections.abc import Callable
from typing import Any

from src.core.money import check_int
from src.core.problem import Problem, ensure
from src.modules.crm.entity import CrmRecordRow
from src.modules.crm.personal import TABLE
from src.modules.privacy import mask
from src.platform.context import CommandContext
from src.platform.records import (
    LOST,
    RECORD_COLLECTIONS,
    RECORD_FIELDS,
    RECORD_REF_FIELDS,
    RECORD_TEXT_FIELDS,
    TEXT_LIMIT,
    crm_record_missing,
    js_length,
    parse_id,
    parse_loose_instant,
    parse_record_version,
    scoped_get,
)

# 只在正式模式存在的集合（模擬模式看不到）：不放進 RECORD_COLLECTIONS，快照與備份格式不變
PRODUCTION_ONLY_COLLECTIONS = ("suppliers",)

# 集合 → 正式模式建立紀錄後（同一個交易）呼叫的掛鉤，例如客戶的交易資料
CreateHook = Callable[[CommandContext, CrmRecordRow], None]
_PRODUCTION_CREATE_HOOKS: dict[str, CreateHook] = {}


def register_production_create_hook(collection: str, hook: CreateHook) -> None:
    """登記正式模式建立 `collection` 紀錄後的掛鉤（`generic_create` 在新增並 flush 之後呼叫）。
    同一集合重複登記時取代原本的設定；模擬模式不呼叫。"""
    _PRODUCTION_CREATE_HOOKS[collection] = hook


def _fields_invalid() -> Problem:
    return Problem(422, "fields_invalid", "欄位不符")


def find_record(
    ctx: CommandContext, collection: str, record_id: object, *, expect_version: int | None = None
) -> CrmRecordRow:
    """工作區內指定集合的紀錄；不存在（或屬於其他集合）時 404 record_missing。

    `expect_version`（正式模式的寫入）：以 `SELECT … FOR UPDATE` 鎖住這一列再比對
    `row_version`，不同時 409 record_stale（見 `scoped_get`）。公司列鎖已讓同公司的寫入依序
    執行，列鎖是額外的保障：即使日後有不經公司列鎖的寫入路徑，版本比對與加 1 也不會交錯。"""
    row = scoped_get(ctx.db, CrmRecordRow, ctx.workspace_id, record_id)
    if row is None or row.collection != collection:
        raise crm_record_missing()
    if expect_version is not None:
        # 先確認集合再比對版本：其他集合的紀錄一律 404，不回報版本
        scoped_get(
            ctx.db,
            CrmRecordRow,
            ctx.workspace_id,
            row.id,
            lock=True,
            expect_version=expect_version,
        )
    return row


def _archived() -> Problem:
    return Problem(409, "record_archived", "這筆資料已封存")


def _check_customer_active(
    ctx: CommandContext, row: CrmRecordRow, before: uuid.UUID | None
) -> None:
    """正式模式：新建或改指向的客戶已封存時 409 record_archived。參照沒有改變時不檢查，
    已指向某客戶的聯絡人在該客戶封存後仍可修改其他欄位。客戶不存在由一致性檢查回 404。"""
    if row.collection == "customers" or row.customer_id is None or row.customer_id == before:
        return
    target = scoped_get(ctx.db, CrmRecordRow, ctx.workspace_id, row.customer_id)
    if target is not None and target.collection == "customers" and target.archived_at is not None:
        raise _archived()


def _check_record_payload(p: dict[str, Any]) -> None:
    ensure(all(k in RECORD_FIELDS for k in p), 422, "fields_invalid", "欄位不符")
    text = json.dumps(p, ensure_ascii=False, separators=(",", ":"))
    ensure(js_length(text) <= TEXT_LIMIT, 422, "text_limit", "文字過長")
    if p.get("status") == LOST:
        reason = p.get("lost_reason")
        ensure(
            isinstance(reason, str) and reason.strip() != "",
            422,
            "lost_reason_required",
            "請填失單原因",
        )


def _apply(row: CrmRecordRow, p: dict[str, Any]) -> None:
    """把 payload 合併進紀錄；id 不採用。參照是否存在由一致性檢查負責（404 record_missing）。"""
    for key in RECORD_TEXT_FIELDS:
        if key in p:
            value = p[key]
            if value is not None and not isinstance(value, str):
                raise _fields_invalid()
            setattr(row, key, value)
    for key in RECORD_REF_FIELDS:
        if key in p:
            value = p[key]
            if value is None or value == "":
                setattr(row, key, None)
                continue
            if not isinstance(value, str):
                raise _fields_invalid()
            parsed = parse_id(value)
            if parsed is None:
                # 不是 UUID 的參照不可能指向任何紀錄
                raise crm_record_missing()
            setattr(row, key, parsed)
    if "due_at" in p:
        due = p["due_at"]
        if due is None:
            row.due_at = None
        else:
            parsed_due = parse_loose_instant(due)
            if parsed_due is None:
                raise _fields_invalid()
            row.due_at = parsed_due
    if "amount_minor" in p:
        # precheck 已檢查並正規化（5.0 → 5）；這裡再檢查一次，直接呼叫時也不會存入非整數
        row.amount_minor = check_int(p["amount_minor"], min_=1)


def _check_collection(ctx: CommandContext, collection: str) -> None:
    """通用集合，或正式模式才有的集合（模擬模式一律不認得）。"""
    if collection in RECORD_COLLECTIONS:
        return
    if collection in PRODUCTION_ONLY_COLLECTIONS and ctx.mode == "production":
        return
    raise ValueError(f"未知的通用紀錄集合：{collection}")


def _new_row(ctx: CommandContext, collection: str, payload: dict[str, Any]) -> CrmRecordRow:
    _check_record_payload(payload)
    row = CrmRecordRow(
        workspace_id=uuid.UUID(ctx.workspace_id),
        collection=collection,
        created_at=ctx.now,
        updated_at=ctx.now,
    )
    _apply(row, payload)
    if ctx.mode == "production":
        _check_customer_active(ctx, row, None)
    ctx.db.add(row)
    ctx.db.flush()
    return row


def generic_create(ctx: CommandContext, collection: str, payload: dict[str, Any]) -> str:
    """`<x>.create`：檢查欄位、長度與失單原因後新增紀錄；payload 的 id 不採用，回傳新 id。
    正式模式建立後呼叫該集合登記的掛鉤（同一個交易）。"""
    if collection not in RECORD_COLLECTIONS:
        raise ValueError(f"未知的通用紀錄集合：{collection}")
    row = _new_row(ctx, collection, payload)
    hook = _PRODUCTION_CREATE_HOOKS.get(collection)
    if ctx.mode == "production" and hook is not None:
        hook(ctx, row)
        ctx.db.flush()
    return str(row.id)


def new_record(ctx: CommandContext, collection: str, payload: dict[str, Any]) -> CrmRecordRow:
    """通用集合的建立（欄位檢查同 `generic_create`），**不**呼叫建立掛鉤：呼叫端在同一個交易
    自己建立掛鉤原本會建立的資料（例如 `parties.create_customer` 帶指定編號的交易資料）。"""
    if collection not in RECORD_COLLECTIONS:
        raise ValueError(f"未知的通用紀錄集合：{collection}")
    return _new_row(ctx, collection, payload)


def create_production_record(
    ctx: CommandContext, collection: str, payload: dict[str, Any]
) -> CrmRecordRow:
    """只在正式模式才有的集合（例如供應商）的建立：欄位檢查同 `generic_create`，回傳新紀錄。
    模擬模式或其他集合拋出 ValueError，所以模擬模式永遠建立不出這類紀錄。"""
    if ctx.mode != "production" or collection not in PRODUCTION_ONLY_COLLECTIONS:
        raise ValueError(f"不是正式模式專用的集合：{collection}")
    return _new_row(ctx, collection, payload)


def generic_update(
    ctx: CommandContext,
    collection: str,
    payload: dict[str, Any],
    *,
    record_version: str | None = None,
) -> str:
    """`<x>.update {id, ...}`：找不到 404 record_missing；合併欄位並更新 updated_at。

    正式模式：`record_version` 是 `If-Match-Record` 標頭的原始值，缺少或格式不對 428
    record_version_required，版本不符 409 record_stale，已封存 409 record_archived；
    成功後 `row_version + 1`。"""
    _check_collection(ctx, collection)
    _check_record_payload(payload)
    if ctx.mode != "production":
        row = find_record(ctx, collection, payload.get("id"))
        _apply(row, payload)
        row.updated_at = ctx.now
        ctx.db.flush()
        return str(row.id)
    expect = parse_record_version(record_version)
    row = find_record(ctx, collection, payload.get("id"), expect_version=expect)
    if row.archived_at is not None:
        raise _archived()
    before = row.customer_id
    # 業務、倉管看到的是遮罩值（子專案 6 Task 20）：原樣存回時不改
    payload = mask.keep_unmasked(payload, TABLE, row)
    _apply(row, payload)
    _check_customer_active(ctx, row, before)
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.flush()
    return str(row.id)


def set_archived(
    ctx: CommandContext,
    collection: str,
    payload: dict[str, Any],
    *,
    archived: bool,
    record_version: str | None,
) -> str:
    """正式模式的 `<x>.archive`／`<x>.restore {id}`（body 只能是空物件）。

    依序檢查：欄位（422 fields_invalid）→ `If-Match-Record`（428）→ 紀錄（404）→ 版本（409
    record_stale）→ 狀態：封存已封存的紀錄 409 record_archived，還原未封存的紀錄 409
    record_not_archived。成功後 `row_version + 1` 並更新 updated_at。
    封存客戶不影響指向它的聯絡人；之後新建或改指向該客戶時 409 record_archived。"""
    _check_collection(ctx, collection)
    if ctx.mode != "production":
        # 路由只在正式模式開放；直接呼叫時也不改變模擬模式的資料
        raise Problem(404, "not_found", "找不到指定的 API")
    ensure(set(payload) <= {"id"}, 422, "fields_invalid", "欄位不符")
    expect = parse_record_version(record_version)
    row = find_record(ctx, collection, payload.get("id"), expect_version=expect)
    if archived:
        if row.archived_at is not None:
            raise _archived()
        row.archived_at = ctx.now
    else:
        ensure(row.archived_at is not None, 409, "record_not_archived", "這筆資料沒有封存")
        row.archived_at = None
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.flush()
    return str(row.id)
