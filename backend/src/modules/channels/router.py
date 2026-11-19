"""通路的 HTTP（子專案 5 Task 3；只在正式模式掛上，模組 `channels`）。

讀取（`channels:read`）：
- `GET /api/v1/channels/accounts` → `{items: [{channel_account_id, kind, kind_label, platform_name,
  display_name, external_shop_id, connection, connection_label, status, status_label,
  status_notice, ingest_failures: {count, last_external_order_id, last_code} | null,
  capabilities, file_kinds: [{kind, label}],
  credential: {configured, last4} | null, credential_fields: [{key, label}] | null,
  actions: {pause, resume, set_credentials}, last_synced_at, last_import_at, attention_count,
  row_version}]}`（`status_notice` 是卡片要提醒的狀態句，一切正常時 null；`actions` 依角色
  能執行的命令與連線狀態）（裁定 R-9：種類名稱是子專案 2 的 `kind_label`，句子用 `platform_name`）。
- `GET /api/v1/channels/platforms` → `[{kind, kind_label, platform_name, capabilities,
  connections: [{value, label}], shop_id_required, file_kinds: [{kind, label}], credential_fields:
  [{key, label}] | null}]`（裁定 R-25；`connections` 依轉接器能力，`shop_id_required` 是子專案 2
  建立通路帳號的規則）。
- `GET /api/v1/channels/environment` → `{egress_ip, callback_base_url, push_reachable, stubs,
  logistics_stub, webhook_stub}`。
- `GET /api/v1/channels/orders?channel_account_id=&status=&attention=&q=&cursor=&limit=`、
  `GET /api/v1/channels/orders/{id}`、`GET /api/v1/channels/attention/count`（Task 6，見 `views`）。

寫入（`channels:manage`，見 `connections`）：
- `PATCH /api/v1/channels/accounts/{id}/connection {connection}`（`channel_connection.update`，
  `If-Match-Record` 是讀取時的 `row_version`；還沒有連線附表時是 0）
- `POST …/{id}/pause {}`、`POST …/{id}/resume {}`（`channel_connection.pause|resume`）
- `PUT …/{id}/credentials {values}`（`channel_connection.set_credentials`）

平台訂單（`channels:write`，Task 6，見 `ingest`；`If-Match-Record` 是訂單的 `row_version`）：
- `POST /api/v1/channels/orders/{id}/rematch {}`（`channel_order.rematch`）
- `POST /api/v1/channels/orders/{id}/resolve {note, attention?}`（`channel_order.resolve`；
  `attention` 與目前的待處理不同時 409 `record_stale`）
"""

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from src.modules.channels import connections, ingest, views
from src.modules.erp.common import master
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

MODULE = "channels"
READ = "channels:read"
MANAGE = "channels:manage"

UPDATE = connections.UPDATE_ACTION
PAUSE = connections.PAUSE_ACTION
RESUME = connections.RESUME_ACTION
SET_CREDENTIALS = connections.SET_CREDENTIALS_ACTION

commands.register_production(
    MODULE,
    Command(UPDATE, MANAGE, "update", label="修改通路連線方式"),
    Command(PAUSE, MANAGE, "transition", label="暫停通路同步"),
    Command(RESUME, MANAGE, "transition", label="恢復通路同步"),
    Command(SET_CREDENTIALS, MANAGE, "update", label="設定通路憑證"),
)

router = APIRouter(prefix="/api/v1/channels", dependencies=[Depends(commands.available(MODULE))])
ACCOUNT = "/accounts/{rid}"
ORDER = "/orders/{rid}"


# --- 讀取 ---------------------------------------------------------------------------------


@router.get("/accounts")
def list_accounts(ctx: CommandContext = Depends(company_read(READ))) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return connections.list_accounts(ctx)


@router.get("/platforms")
def list_platforms(ctx: CommandContext = Depends(company_read(READ))) -> list[dict[str, Any]]:
    master.require_module(ctx, MODULE)
    return connections.platforms()


@router.get("/environment")
def read_environment(ctx: CommandContext = Depends(company_read(READ))) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return connections.environment(ctx.settings)


@router.get("/orders")
def list_orders(
    channel_account_id: str | None = Query(default=None),
    status: str | None = Query(default=None),
    attention: str | None = Query(default=None),
    q: str | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: str | None = Query(default=None),
    ctx: CommandContext = Depends(company_read(READ)),
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return views.list_orders(
        ctx,
        channel_account_id=channel_account_id,
        status=status,
        attention=attention,
        q=q,
        cursor=cursor,
        limit=limit,
    )


@router.get(ORDER)
def read_order(rid: str, ctx: CommandContext = Depends(company_read(READ))) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return views.order_detail(ctx, rid)


@router.get("/attention/count")
def read_attention_count(ctx: CommandContext = Depends(company_read(READ))) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return views.attention_count(ctx)


# --- 命令 ---------------------------------------------------------------------------------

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

    router.add_api_route(path, endpoint, methods=[method], name=action)


_add(f"{ACCOUNT}/connection", "PATCH", UPDATE, connections.update_connection, versioned=True)
_add(f"{ACCOUNT}/pause", "POST", PAUSE, connections.pause)
_add(f"{ACCOUNT}/resume", "POST", RESUME, connections.resume)
_add(f"{ACCOUNT}/credentials", "PUT", SET_CREDENTIALS, connections.set_credentials)
_add(f"{ORDER}/rematch", "POST", ingest.REMATCH, ingest.rematch, versioned=True)
_add(f"{ORDER}/resolve", "POST", ingest.RESOLVE, ingest.resolve, versioned=True)
