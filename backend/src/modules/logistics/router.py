"""物流的 HTTP（子專案 5 Task 11；只在正式模式掛上，模組 `logistics`）。

讀取（`logistics:read`）：
- `GET /api/v1/logistics/accounts` → `{items: [...]}`（`accounts.account_out`；每列的
  `actions: {pause, resume, set_credentials}` 依角色能執行的命令與帳號狀態，`poll_note` 是排程
  查詢貨態的說明句）
- `GET /api/v1/logistics/to-ship?group=cvs|home|platform` → `{items: [{channel_order_id,
  external_order_id, account_label, group, recipient_name, cvs_store, cod_amount, sales_order:
  {id, doc_no}}]}`
- `GET /api/v1/logistics/consignments?status=&group=&cursor=` → `{items, next_cursor}`
- `GET /api/v1/logistics/carriers` → `[{carrier, label, tracking_url, attachable, tracking_file}]`
- `GET /api/v1/logistics/providers` → `[{provider, label, capabilities, services, connections,
  credential_fields: [{name, label, hint}]}]`（`accounts.providers`）

物流帳號（`logistics:manage`）：
- `POST /api/v1/logistics/accounts`（`logistics_account.create`）
- `PATCH /api/v1/logistics/accounts/{id}`（`logistics_account.update`，`If-Match-Record`）
- `POST …/{id}/pause`、`POST …/{id}/resume`
- `PUT …/{id}/credentials {values}`（`logistics_account.set_credentials`）

託運單（`logistics:write`）：
- `POST /api/v1/logistics/consignments/attach {order_ref, carrier, tracking_number}`
- `POST /api/v1/logistics/scan {order_barcode, tracking_barcode, carrier}`（同上）
- `POST /api/v1/logistics/consignments/{id}/void {}`（`If-Match-Record`）
- `POST /api/v1/logistics/consignments/batch {channel_order_ids, logistics_account_id, service,
  sub_type?}`（`consignment.create_batch`，見 `ecpay_flows`）→ 命令回應加上 `consignment_ids`
- `POST /api/v1/logistics/consignments/print {ids}`（`consignment.print`）→ 綠界的列印頁（HTML，
  `Content-Security-Policy: sandbox`），寫 `label_printed_at`

綠界的選店網址、貨態通知與貨態查詢見 `map_sessions`、`hooks`、`poll`（匯入時登記）。
"""

import json
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from starlette.responses import Response

from src.modules.erp.common import master
from src.modules.logistics import accounts, consignments, ecpay_flows, labels
from src.modules.logistics import hooks as _hooks  # noqa: F401  (登記綠界貨態通知)
from src.modules.logistics import map_sessions as _map_sessions  # noqa: F401  (選店命令)
from src.modules.logistics import platform_sync as _platform_sync  # noqa: F401  (登記進件後處理)
from src.modules.logistics import poll as _poll  # noqa: F401  (貨態查詢排程)
from src.modules.logistics import tracking_import as _tracking_import  # noqa: F401  (匯入種類)
from src.modules.logistics.entity import MODULE
from src.platform import commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_header,
    company_read,
    get_pipeline,
    raw_body,
)
from src.platform.records import RECORD_VERSION_HEADER

READ = "logistics:read"
MANAGE = accounts.MANAGE

commands.register_production(
    MODULE,
    Command(accounts.CREATE, MANAGE, "create", label="新增物流帳號"),
    Command(accounts.UPDATE, MANAGE, "update", label="修改物流帳號"),
    Command(accounts.PAUSE, MANAGE, "transition", label="暫停物流帳號"),
    Command(accounts.RESUME, MANAGE, "transition", label="恢復物流帳號"),
    Command(accounts.SET_CREDENTIALS, MANAGE, "update", label="設定物流憑證"),
)

router = APIRouter(prefix="/api/v1/logistics", dependencies=[Depends(commands.available(MODULE))])
ACCOUNT = "/accounts/{rid}"


@router.get("/accounts")
def list_accounts(ctx: CommandContext = Depends(company_read(READ))) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return accounts.list_accounts(ctx)


@router.get("/to-ship")
def list_to_ship(
    group: str | None = Query(default=None),
    ctx: CommandContext = Depends(company_read(READ)),
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return consignments.to_ship(ctx, group)


@router.get("/consignments")
def list_consignments(
    status: str | None = Query(default=None),
    group: str | None = Query(default=None),
    cursor: str | None = Query(default=None),
    ctx: CommandContext = Depends(company_read(READ)),
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return consignments.list_consignments(ctx, status=status, group=group, cursor=cursor)


@router.get("/providers")
def list_providers(ctx: CommandContext = Depends(company_read(READ))) -> list[dict[str, Any]]:
    master.require_module(ctx, MODULE)
    return accounts.providers()


@router.get("/carriers")
def list_carriers(ctx: CommandContext = Depends(company_read(READ))) -> list[dict[str, Any]]:
    master.require_module(ctx, MODULE)
    return labels.carriers()


Fn = Callable[..., str]


def _add(path: str, method: str, action: str, fn: Fn, *, versioned: bool = False) -> None:
    """`versioned` 時把 `If-Match-Record` 原字串交給 `fn`（在 handler 內解析，未登入先回 401）。"""

    def endpoint(
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        rid = request.path_params.get("rid")
        header = request.headers.get(RECORD_VERSION_HEADER)

        def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
            if versioned:
                return fn(ctx, rid, body, header)
            return fn(ctx, rid, body)

        return pipeline.mutate(request, raw, action=action, handler=handler, module=MODULE)

    router.add_api_route(path, endpoint, methods=[method], name=f"{action}:{path}")


_add("/accounts", "POST", accounts.CREATE, accounts.create)
_add(ACCOUNT, "PATCH", accounts.UPDATE, accounts.update, versioned=True)
_add(f"{ACCOUNT}/pause", "POST", accounts.PAUSE, accounts.pause)
_add(f"{ACCOUNT}/resume", "POST", accounts.RESUME, accounts.resume)
_add(f"{ACCOUNT}/credentials", "PUT", accounts.SET_CREDENTIALS, accounts.set_credentials)
_add("/consignments/attach", "POST", consignments.ATTACH, consignments.attach)
_add("/scan", "POST", consignments.ATTACH, consignments.scan)
_add("/consignments/{rid}/void", "POST", consignments.VOID, consignments.void, versioned=True)


@router.post("/consignments/batch")
def create_batch(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> dict[str, Any]:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        return ecpay_flows.create_batch(ctx, None, body)

    out = pipeline.mutate(
        request, raw, action=ecpay_flows.CREATE_BATCH, handler=handler, module=MODULE
    )
    result = out.get("result") or ""
    return {**out, "consignment_ids": [i for i in result.split(",") if i]}


@router.post("/consignments/print")
def print_labels(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> Response:
    """先向綠界取列印頁（取得公司鎖之前、交易外），再在命令內寫 `label_printed_at`。"""
    settings = request.app.state.settings
    engine = request.app.state.engine
    labels_doc: list[Any] = []

    def before_lock(company_id: Any) -> None:
        ids = ecpay_flows.print_ids(_json(raw))
        labels_doc.append(ecpay_flows.fetch_labels(engine, settings, company_id, ids))

    pipeline.mutate(
        request,
        raw,
        action=ecpay_flows.PRINT,
        handler=lambda ctx, body: ecpay_flows.mark_printed(ctx, None, body),
        module=MODULE,
        before_lock=before_lock,
    )
    if labels_doc:
        doc = labels_doc[0]
    else:
        # 同一個 Idempotency-Key 重送（命令沒有再執行）：再向綠界取一次
        ids = ecpay_flows.print_ids(_json(raw))
        doc = ecpay_flows.fetch_labels(engine, settings, company_header(request), ids)
    return Response(doc.body, media_type=doc.media_type, headers=ecpay_flows.PRINT_HEADERS)


def _json(raw: bytes) -> Any:
    try:
        return json.loads(raw or b"{}")
    except ValueError:
        return None
