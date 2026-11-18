"""通路的 HTTP（子專案 5 Task 3；只在正式模式掛上，模組 `channels`）。

讀取（`channels:read`）：
- `GET /api/v1/channels/accounts` → `{items: [{channel_account_id, kind, kind_label, platform_name,
  display_name, external_shop_id, connection, status, capabilities, file_kinds: [{kind, label}],
  credential: {configured, last4} | null, last_synced_at, last_import_at, attention_count,
  row_version}]}`（裁定 R-9：種類名稱是子專案 2 的 `kind_label`，句子用 `platform_name`）。
- `GET /api/v1/channels/platforms` → `[{kind, kind_label, platform_name, capabilities,
  file_kinds: [{kind, label}], credential_fields: [{key, label}] | null}]`（裁定 R-25）。
- `GET /api/v1/channels/environment` → `{egress_ip, callback_base_url, push_reachable}`。

寫入（`channels:manage`，見 `connections`）：
- `PATCH /api/v1/channels/accounts/{id}/connection {connection}`（`channel_connection.update`）
- `POST …/{id}/pause {}`、`POST …/{id}/resume {}`（`channel_connection.pause|resume`）
- `PUT …/{id}/credentials {values}`（`channel_connection.set_credentials`）
"""

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, Request

from src.modules.channels import connections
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

MODULE = "channels"
READ = "channels:read"
MANAGE = "channels:manage"

UPDATE = "channel_connection.update"
PAUSE = "channel_connection.pause"
RESUME = "channel_connection.resume"
SET_CREDENTIALS = "channel_connection.set_credentials"

commands.register_production(
    MODULE,
    Command(UPDATE, MANAGE, "update", label="修改通路連線方式"),
    Command(PAUSE, MANAGE, "transition", label="暫停通路同步"),
    Command(RESUME, MANAGE, "transition", label="恢復通路同步"),
    Command(SET_CREDENTIALS, MANAGE, "update", label="設定通路憑證"),
)

router = APIRouter(prefix="/api/v1/channels", dependencies=[Depends(commands.available(MODULE))])
ACCOUNT = "/accounts/{rid}"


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


# --- 命令 ---------------------------------------------------------------------------------

Fn = Callable[[CommandContext, str | None, dict[str, Any]], str]


def _add(path: str, method: str, action: str, fn: Fn) -> None:
    def endpoint(
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        rid = request.path_params.get("rid")

        def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
            return fn(ctx, rid, body)

        return pipeline.mutate(request, raw, action=action, handler=handler, module=MODULE)

    router.add_api_route(path, endpoint, methods=[method], name=action)


_add(f"{ACCOUNT}/connection", "PATCH", UPDATE, connections.update_connection)
_add(f"{ACCOUNT}/pause", "POST", PAUSE, connections.pause)
_add(f"{ACCOUNT}/resume", "POST", RESUME, connections.resume)
_add(f"{ACCOUNT}/credentials", "PUT", SET_CREDENTIALS, connections.set_credentials)
