"""物流的 HTTP（子專案 5 Task 11；只在正式模式掛上，模組 `logistics`）。

讀取（`logistics:read`）：
- `GET /api/v1/logistics/accounts` → `{items: [...]}`（`accounts.account_out`）
- `GET /api/v1/logistics/to-ship?group=cvs|home|platform` → `{items: [{channel_order_id,
  external_order_id, account_label, group, recipient_name, cvs_store, cod_amount, sales_order:
  {id, doc_no}}]}`
- `GET /api/v1/logistics/consignments?status=&group=&cursor=` → `{items, next_cursor}`
- `GET /api/v1/logistics/carriers` → `[{carrier, label, tracking_url}]`

物流帳號（`logistics:manage`）：
- `POST /api/v1/logistics/accounts`（`logistics_account.create`）
- `PATCH /api/v1/logistics/accounts/{id}`（`logistics_account.update`，`If-Match-Record`）
- `POST …/{id}/pause`、`POST …/{id}/resume`
- `PUT …/{id}/credentials {values}`（`logistics_account.set_credentials`）

託運單（`logistics:write`）：
- `POST /api/v1/logistics/consignments/attach {order_ref, carrier, tracking_number}`
- `POST /api/v1/logistics/scan {order_barcode, tracking_barcode, carrier}`（同上）
- `POST /api/v1/logistics/consignments/{id}/void {}`（`If-Match-Record`）
"""

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from src.modules.erp.common import master
from src.modules.logistics import accounts, consignments, labels
from src.modules.logistics import platform_sync as _platform_sync  # noqa: F401  (登記進件後處理)
from src.modules.logistics import tracking_import as _tracking_import  # noqa: F401  (匯入種類)
from src.modules.logistics.entity import MODULE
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
