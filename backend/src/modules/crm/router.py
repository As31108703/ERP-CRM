"""crm 模組的 HTTP 路由、命令表與模組登錄。"""

import uuid
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func
from sqlmodel import Session, col, select

from src.core.problem import Problem
from src.modules.catalog.seed import SEED_CRM, register_seeder
from src.modules.crm import invariants, service, snapshot
from src.modules.crm import records as crm_records
from src.modules.crm.entity import CrmRecordRow
from src.modules.crm.personal import TABLE
from src.modules.privacy import mask
from src.platform import audit, commands, limits_counted, records, registry
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    raw_body,
)
from src.platform.records import RECORD_COLLECTIONS, RECORD_VERSION_HEADER, Handler

MODULE = "crm"

# 路徑上的集合 → action 前綴
COLLECTIONS: dict[str, str] = {
    "customers": "customer",
    "contacts": "contact",
    "deals": "deal",
    "cases": "case",
}
# 正式模式開放的集合（與 SPEC.production_collections 相同），有封存與還原；
# 商機自子專案 2 起開放（§5.8）
PRODUCTION_COLLECTIONS = ("customers", "contacts", "deals")
# 正式集合的白話名稱（方案筆數上限的訊息用，見 `limits_counted`）
COLLECTION_LABELS = {"customers": "客戶", "contacts": "聯絡人", "deals": "商機"}

# 集合 → 讀取 API 每一筆額外的欄位（例如銷售模組在商機加上 suggest_deal_lost），由其他模組
# 以 `register_record_extra` 登記，crm 不知道它們的存在
RecordExtra = Callable[[CommandContext, list[CrmRecordRow]], dict[uuid.UUID, dict[str, Any]]]
_RECORD_EXTRAS: dict[str, RecordExtra] = {}


def register_record_extra(collection: str, fn: RecordExtra) -> None:
    """登記 `GET /records?collection=…` 每一筆的額外欄位；同一集合重複登記時取代。"""
    _RECORD_EXTRAS[collection] = fn


def _generic(action: str, collection: str) -> Handler:
    fn = crm_records.generic_create if action.endswith(".create") else crm_records.generic_update

    def handler(ctx: CommandContext, p: dict) -> str:
        return fn(ctx, collection, p)

    return records.command(action, handler)


HANDLERS: dict[str, Handler] = {
    **{
        f"{prefix}.{verb}": _generic(f"{prefix}.{verb}", collection)
        for collection, prefix in COLLECTIONS.items()
        for verb in ("create", "update")
    },
    "followup.create": records.command("followup.create", service.create_followup),
    "quote.create": records.command("quote.create", service.create_quote),
    "quote.issue": records.command("quote.issue", service.issue_quote),
    "quote.confirm": records.command("quote.confirm", service.confirm_quote),
}

SPEC = registry.ModuleSpec(
    name=MODULE,
    snapshot=snapshot.snapshot,
    restore=snapshot.restore,
    invariants=(
        invariants.check_record_limits,
        invariants.check_references,
        invariants.check_deals,
        invariants.check_quotes,
    ),
    # 通用紀錄（含 projects 的 tasks、milestones）由 crm 的快照輸出
    id_paths=(*RECORD_COLLECTIONS, "deals.followups", "quotes"),
    # 正式模式開放客戶、聯絡人與商機（含跟進）；案件與模擬報價是模擬幣流程，正式模式不提供
    production_ready=True,
    production_collections=PRODUCTION_COLLECTIONS,
    label="客戶",
    description="客戶、聯絡人與商機。",
)
registry.register(SPEC)
commands.register(
    MODULE,
    *(
        Command(f"{prefix}.{verb}", "crm:write", verb)
        for prefix in COLLECTIONS.values()
        for verb in ("create", "update")
    ),
    Command("followup.create", "crm:write", "create"),
    Command("quote.create", "crm:write", "create"),
    Command("quote.issue", "crm:write", "transition", label="開立報價"),
    Command("quote.confirm", "crm:write", "transition", label="確認報價"),
    # 正式模式的封存與還原（不提供刪除）；模擬模式沒有這兩個路由。
    # PRODUCTION_COLLECTIONS 新增集合時一併宣告（未宣告的命令在正式模式一律 404）
    Command("customer.archive", "crm:write", "transition", label="封存客戶"),
    Command("customer.restore", "crm:write", "transition", label="還原客戶"),
    Command("contact.archive", "crm:write", "transition", label="封存聯絡人"),
    Command("contact.restore", "crm:write", "transition", label="還原聯絡人"),
    Command("deal.archive", "crm:write", "transition", label="封存商機"),
    Command("deal.restore", "crm:write", "transition", label="還原商機"),
)
audit.register_target("deal", "商機")


def _record_counter(collection: str) -> Callable[[Session, uuid.UUID], int]:
    def count(db: Session, company_id: uuid.UUID) -> int:
        stmt = select(func.count()).where(
            CrmRecordRow.workspace_id == company_id, CrmRecordRow.collection == collection
        )
        return int(db.exec(stmt).one())

    return count


def _record_counter_many(collection: str) -> limits_counted.CountMany:
    def count_many(db: Session, company_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
        stmt = (
            select(CrmRecordRow.workspace_id, func.count())
            .where(
                col(CrmRecordRow.workspace_id).in_(company_ids),
                CrmRecordRow.collection == collection,
            )
            .group_by(CrmRecordRow.workspace_id)
        )
        return {row[0]: int(row[1]) for row in db.exec(stmt)}

    return count_many


for _collection in PRODUCTION_COLLECTIONS:
    limits_counted.register_counted(
        limits_counted.collection_key(CrmRecordRow.__tablename__, _collection),
        COLLECTION_LABELS[_collection],
        _record_counter(_collection),
        count_many=_record_counter_many(_collection),
    )
register_seeder(MODULE, service.seed_crm, order=SEED_CRM)

router = APIRouter(prefix="/api/v1/crm")
Pipeline = Depends(get_pipeline)
Raw = Depends(raw_body)


def _mutate(
    action: str, request: Request, raw: bytes, pipeline: CommandPipeline, **params: str
) -> MutationResponse:
    handler = records.with_path(HANDLERS[action], **params) if params else HANDLERS[action]
    return pipeline.mutate(request, raw, action=action, handler=handler, module=MODULE)


def _add_record_routes(collection: str, prefix: str) -> None:
    def create(
        request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
    ) -> MutationResponse:
        return _mutate(f"{prefix}.create", request, raw, pipeline)

    def update(
        record_id: str, request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
    ) -> MutationResponse:
        # 正式模式的 If-Match-Record 在 handler 內解析（身分、權限等檢查之後）
        action = f"{prefix}.update"
        version = request.headers.get(RECORD_VERSION_HEADER)

        def handler(ctx: CommandContext, p: dict) -> str:
            return crm_records.generic_update(ctx, collection, p, record_version=version)

        checked = records.command(action, handler, id=record_id)
        return pipeline.mutate(request, raw, action=action, handler=checked, module=MODULE)

    router.add_api_route(f"/{collection}", create, methods=["POST"], name=f"create_{prefix}")
    router.add_api_route(
        f"/{collection}/{{record_id}}", update, methods=["PATCH"], name=f"update_{prefix}"
    )


for _collection, _prefix in COLLECTIONS.items():
    _add_record_routes(_collection, _prefix)


ProductionOnly = Depends(commands.production_only)


def _add_archive_routes(collection: str, prefix: str) -> None:
    """`POST /{collection}/{id}/archive`、`/restore`：只在正式模式提供，需要 If-Match-Record。"""

    def route(verb: str) -> Callable[..., MutationResponse]:
        archived = verb == "archive"
        action = f"{prefix}.{verb}"

        def endpoint(
            record_id: str,
            request: Request,
            raw: bytes = Raw,
            pipeline: CommandPipeline = Pipeline,
        ) -> MutationResponse:
            version = request.headers.get(RECORD_VERSION_HEADER)

            def handler(ctx: CommandContext, p: dict) -> str:
                return crm_records.set_archived(
                    ctx, collection, p, archived=archived, record_version=version
                )

            checked = records.command(action, handler, id=record_id)
            return pipeline.mutate(request, raw, action=action, handler=checked, module=MODULE)

        return endpoint

    for verb in ("archive", "restore"):
        router.add_api_route(
            f"/{collection}/{{record_id}}/{verb}",
            route(verb),
            methods=["POST"],
            name=f"{verb}_{prefix}",
            dependencies=[ProductionOnly],
        )


for _collection in PRODUCTION_COLLECTIONS:
    _add_archive_routes(_collection, COLLECTIONS[_collection])


def _records_available(request: Request) -> None:
    """`GET /records`：模擬模式 404 not_found（模擬模式沿用 view）；正式模式只開放
    `PRODUCTION_COLLECTIONS`，其他集合 404 not_available_in_production。在身分檢查之前執行。"""
    commands.production_only(request)
    if request.query_params.get("collection") not in PRODUCTION_COLLECTIONS:
        raise commands.not_available()


def record_item(row: CrmRecordRow) -> dict[str, Any]:
    """讀取 API 的一筆：快照欄位，加上 collection、row_version、archived_at。"""
    return {
        **snapshot.record_out(row),
        "collection": row.collection,
        "row_version": row.row_version,
        "archived_at": snapshot.iso_or_none(row.archived_at),
    }


@router.get("/records", dependencies=[Depends(_records_available)])
def list_records(
    collection: str,
    q: str = "",
    include_archived: bool = False,
    cursor: str | None = None,
    limit: int = service.PAGE_DEFAULT,
    ctx: CommandContext = Depends(company_read("crm:read")),
) -> dict[str, Any]:
    """正式模式的客戶、聯絡人分頁：`{items, next_cursor}`，範圍是 X-Company-Id 的公司。
    `q` 以不分大小寫的「包含」比對名稱；`limit` 限制在 1–200。

    依 (updated_at DESC, id) 排序：翻頁期間被修改的紀錄會移到最前面（第一頁），
    繼續往後翻不會再出現它，要重新從第一頁讀取才看得到。"""
    q = q.strip()
    # NUL 字元無法傳給 PostgreSQL 的文字參數
    if len(q) > service.QUERY_MAX or "\x00" in q:
        raise Problem(422, "query_invalid", "搜尋文字過長")
    rows, next_cursor = service.page_records(
        ctx.db,
        ctx.require_workspace().id,
        collection,
        q=q,
        include_archived=include_archived,
        cursor=cursor or None,
        limit=limit,
    )
    extra = _RECORD_EXTRAS.get(collection)
    extras = extra(ctx, rows) if extra is not None else {}
    items = [
        mask.mask_personal(ctx, TABLE, {**record_item(r), **extras.get(r.id, {})}, r) for r in rows
    ]
    return {"items": items, "next_cursor": next_cursor}


def _production_only(request: Request) -> None:
    commands.production_only(request)


@router.get("/records/{record_id}", dependencies=[Depends(_production_only)])
def read_record(
    record_id: str, ctx: CommandContext = Depends(company_read("crm:read"))
) -> dict[str, Any]:
    """正式模式的一筆客戶或聯絡人（含已封存，帶 `collection`；遮罩規則同清單）。個資請求的
    「更正」連到 `/m/crm?record={id}`，畫面以這裡讀到的紀錄打開修改表單。"""
    missing = Problem(404, "record_missing", "找不到這筆資料")
    try:
        rid = uuid.UUID(record_id)
    except ValueError:
        raise missing from None
    row = ctx.db.get(CrmRecordRow, (ctx.require_workspace().id, rid))
    if row is None or row.collection not in PRODUCTION_COLLECTIONS:
        raise missing
    extra = _RECORD_EXTRAS.get(row.collection)
    extras = extra(ctx, [row]) if extra is not None else {}
    return mask.mask_personal(ctx, TABLE, {**record_item(row), **extras.get(row.id, {})}, row)


@router.post("/deals/{deal_id}/followups")
def create_followup(
    deal_id: str, request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> MutationResponse:
    return _mutate("followup.create", request, raw, pipeline, deal_id=deal_id)


@router.post("/quotes")
def create_quote(
    request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> MutationResponse:
    return _mutate("quote.create", request, raw, pipeline)


@router.post("/quotes/{quote_id}/issue")
def issue_quote(
    quote_id: str, request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> MutationResponse:
    return _mutate("quote.issue", request, raw, pipeline, id=quote_id)


@router.post("/quotes/{quote_id}/confirm")
def confirm_quote(
    quote_id: str, request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> MutationResponse:
    return _mutate("quote.confirm", request, raw, pipeline, id=quote_id)
