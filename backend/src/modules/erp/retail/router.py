"""零售的 HTTP（子專案 2 §5.12），只在正式模式掛上（模組 `retail`）。

會員（`retail:write`；讀取 `retail:read`）：
- `GET /api/v1/retail/members?q=&include_archived=&cursor=&limit=` → `{items, next_cursor}`
- `POST …/members`、`PATCH …/members/{id}`、`POST …/members/{id}/archive|restore`
  （紀錄版本 `If-Match-Record`）
- `GET …/members/{id}/history` → `{items: [{kind, kind_label, doc_id, doc_no, doc_date,
  item_name?, qty?}]}`

價格規則：`GET|POST /api/v1/retail/price-rules`（`include_archived`）、`PATCH …/{id}`、
`POST …/{id}/archive`（停用，沒有還原）。

門市銷售單：`GET /api/v1/retail/store-sales`（清單，形狀同其他單據）、`GET …/{id}`、
`POST …/{id}/void {reason}`（`store_sale.void`）；`GET …/store-sales/sample.csv`（範例檔）。
門市銷售單只由匯入（`/api/v1/imports/store_sale/...`）建立。
"""

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request, Response

from src.modules.erp.common import master, routes
from src.modules.erp.retail import members, price_rules, store_sale_import, store_sales
from src.modules.erp.retail.entity import StoreSaleRow
from src.modules.privacy import listexport
from src.platform import commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    raw_body,
)
from src.platform.records import RECORD_VERSION_HEADER, parse_record_version

MODULE = "retail"
BASE = "/api/v1/retail"

commands.register_production(
    MODULE,
    Command("member.create", "retail:write", "create", label="新增會員"),
    Command("member.update", "retail:write", "update", label="修改會員"),
    Command("member.archive", "retail:write", "transition", label="封存會員"),
    Command("member.restore", "retail:write", "transition", label="還原會員"),
    Command("price_rule.create", "retail:write", "create", label="新增價格規則"),
    Command("price_rule.update", "retail:write", "update", label="修改價格規則"),
    Command("price_rule.archive", "retail:write", "transition", label="停用價格規則"),
    Command("store_sale.void", "retail:write", "transition", label="作廢門市銷售單"),
)

router = APIRouter(prefix=BASE)
Gate = Depends(commands.available(MODULE))
Read = Depends(company_read("retail:read"))


def _add(path: str, method: str, action: str, fn: master.CommandFn, *, versioned: bool) -> None:
    master.add_command(
        router, path, method=method, action=action, module=MODULE, fn=fn, versioned=versioned
    )


# --- 會員 -------------------------------------------------------------------------------

_add("/members", "POST", "member.create", members.create_member, versioned=False)
_add("/members/{rid}", "PATCH", "member.update", members.update_member, versioned=True)
_add("/members/{rid}/archive", "POST", "member.archive", members.archive_member, versioned=True)
_add("/members/{rid}/restore", "POST", "member.restore", members.restore_member, versioned=True)


@router.get("/members", dependencies=[Gate])
def list_members(
    ctx: CommandContext = Read,
    q: str | None = None,
    include_archived: bool = False,
    cursor: str | None = None,
    limit: str | None = None,
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return members.list_members(
        ctx, q=q, include_archived=include_archived, cursor=cursor, limit=limit
    )


@router.get("/members/export", dependencies=[Gate])
def export_members(ctx: CommandContext = Read) -> Response:
    """會員清單 CSV（未封存；業務、倉管的電話是遮罩值）。下載寫匯出稽核（子專案 6 Task 20）。"""
    master.require_module(ctx, MODULE)
    header, rows = members.export_rows(ctx, listexport.LIST_EXPORT_MAX + 1)
    return listexport.csv_response("會員.csv", header, rows, personal=True)


@router.get("/members/{rid}/history", dependencies=[Gate])
def member_history(rid: str, ctx: CommandContext = Read) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return members.history(ctx, members.get_member(ctx, rid))


@router.get("/members/{rid}", dependencies=[Gate])
def read_member(rid: str, ctx: CommandContext = Read) -> dict[str, Any]:
    """一位會員（含已封存；業務、倉管的手機是遮罩值）。個資請求的「更正」連到這裡打開的會員。"""
    master.require_module(ctx, MODULE)
    return members.member_out(members.get_member(ctx, rid), ctx)


# --- 價格規則 ---------------------------------------------------------------------------

_add("/price-rules", "POST", "price_rule.create", price_rules.create_rule, versioned=False)
_add("/price-rules/{rid}", "PATCH", "price_rule.update", price_rules.update_rule, versioned=True)
_add(
    "/price-rules/{rid}/archive",
    "POST",
    "price_rule.archive",
    price_rules.archive_rule,
    versioned=True,
)


@router.get("/price-rules", dependencies=[Gate])
def list_price_rules(ctx: CommandContext = Read, include_archived: bool = False) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return price_rules.list_rules(ctx, include_archived=include_archived)


# --- 門市銷售單 -------------------------------------------------------------------------

_SALES = routes.DocResource(
    base="/store-sales",
    action_prefix=store_sales.PREFIX,
    module=MODULE,
    read_permission="retail:read",
    model=StoreSaleRow,
    create=lambda _ctx, _body: "",
    update=lambda _ctx, _body, _id, _version: "",
    verbs={"void": ("store_sale.void", store_sales.void)},
    out=store_sales.out,
    summary=store_sales.summary,
)


@router.get("/store-sales/sample.csv", dependencies=[Gate])
def sample_csv(ctx: CommandContext = Read) -> Response:
    master.require_module(ctx, MODULE)
    name = "門市銷售範例.csv"
    disposition = f"attachment; filename=\"store-sales-sample.csv\"; filename*=UTF-8''{quote(name)}"
    return Response(
        store_sale_import.sample_csv(ctx),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": disposition},
    )


@router.get("/store-sales", dependencies=[Gate])
def list_store_sales(
    ctx: CommandContext = Read,
    status: str | None = None,
    q: str | None = None,
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> dict[str, Any]:
    return routes.list_docs(
        ctx, _SALES, status=status, q=q, start=from_, end=to, cursor=cursor, limit=limit
    )


@router.get("/store-sales/{doc_id}", dependencies=[Gate])
def read_store_sale(doc_id: str, ctx: CommandContext = Read) -> dict[str, Any]:
    return routes.read_doc(ctx, _SALES, doc_id)


@router.post("/store-sales/{doc_id}/void")
def void_store_sale(
    doc_id: str,
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    header = request.headers.get(RECORD_VERSION_HEADER)

    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        return store_sales.void(ctx, body, doc_id, parse_record_version(header))

    return pipeline.mutate(
        request,
        raw,
        action="store_sale.void",
        handler=handler,
        module=MODULE,
        body_limit=routes.DOC_BODY_LIMIT,
    )
