"""開發者頁的 HTTP（子專案 5 Task 5）：API 金鑰、webhook 端點、投遞紀錄與連線摘要。

兩種模式同一組路徑，由 `app.py` 在兩種模式都掛上（裁定 R-17）：
- 正式模式：模組 `developer`，讀取與寫入都要 `developer:manage`（只有 owner）。
- 模擬模式（沙盒）：開發者頁是平台功能，不經工作區模組閘；以工作階段讀寫，命令走
  `mutate(..., needs_workspace=False)`，handler 自己確認有工作區（409 workspace_missing），
  不寫 history（裁定 R-20）。

讀取：
- `GET /api/v1/developer/options` → `{scopes: [{value, label, default}], webhook_events:
  [{value, label}], channel_accounts: [{id, display_name}], rotation_note}`（裁定 R-25；
  `channel_accounts` 是建立金鑰時可以綁定的官網通路帳號，沙盒為空清單；`rotation_note` 是輪換
  密鑰前的說明）
- `GET /api/v1/developer/summary` → `{orders_24h, failures_24h, last_order_at, endpoints_active,
  worker_ok}`
- `GET /api/v1/developer/keys` → `{items: [{id, name, prefix, last4, scopes, ip_allowlist,
  return_url_hosts, channel_account_id, expires_at, last_used_at, revoked_at, created_at}]}`
- `GET /api/v1/developer/webhooks` → `{items: [{id, url, events, status, status_label,
  disabled_reason, consecutive_failure_since, previous_expires_at, created_at, row_version,
  actions: {test, rotate_secret, disable, enable}}]}`
- `GET /api/v1/developer/deliveries?endpoint_id=&status=&cursor=&limit=` → `{items: [...],
  next_cursor}`（每筆的 `can_redeliver` 與手動重送的規則相同）

寫入（回應是 `MutationResponse`；建立金鑰、新增端點與輪換密鑰第一次執行時帶 `reveal`）：
- `POST /keys {name, scopes?, ip_allowlist?, expires_at?, return_url_hosts?,
  channel_account_id?}`、`POST /keys/{id}/revoke {}`
- `POST /webhooks {url, events}`、`PATCH /webhooks/{id} {url?, events?}`、
  `POST /webhooks/{id}/rotate-secret|disable|enable|test {}`
- `POST /deliveries/{id}/redeliver {}`
"""

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, Request

from src.modules.developer import common, delivery, keys, webhooks
from src.modules.developer.common import MANAGE, MODULE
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

API_KEY_CREATE = "api_key.create"
API_KEY_REVOKE = "api_key.revoke"
ENDPOINT_CREATE = "webhook_endpoint.create"
ENDPOINT_UPDATE = "webhook_endpoint.update"
ENDPOINT_ROTATE = "webhook_endpoint.rotate_secret"
ENDPOINT_DISABLE = "webhook_endpoint.disable"
ENDPOINT_ENABLE = "webhook_endpoint.enable"
ENDPOINT_TEST = "webhook_endpoint.send_test"
REDELIVER = "webhook_delivery.redeliver"

commands.register_production(
    MODULE,
    Command(API_KEY_CREATE, MANAGE, "create", label="建立 API 金鑰"),
    Command(API_KEY_REVOKE, MANAGE, "transition", label="撤銷 API 金鑰"),
    Command(ENDPOINT_CREATE, MANAGE, "create", label="新增 webhook 端點"),
    Command(ENDPOINT_UPDATE, MANAGE, "update", label="修改 webhook 端點"),
    Command(ENDPOINT_ROTATE, MANAGE, "transition", label="輪換 webhook 密鑰"),
    Command(ENDPOINT_DISABLE, MANAGE, "transition", label="停用 webhook 端點"),
    Command(ENDPOINT_ENABLE, MANAGE, "transition", label="重新啟用 webhook 端點"),
    Command(ENDPOINT_TEST, MANAGE, "create", label="傳送測試事件"),
    Command(REDELIVER, MANAGE, "transition", label="手動重送通知"),
    Command(
        delivery.AUTO_DISABLE, MANAGE, "system", label="自動停用 webhook 端點", allow_system=True
    ),
)

router = APIRouter(prefix="/api/v1/developer", dependencies=[Depends(commands.available(MODULE))])
_read = company_read(MANAGE)


# --- 讀取 ---------------------------------------------------------------------------------


@router.get("/options")
def read_options(ctx: CommandContext = Depends(_read)) -> dict[str, Any]:
    common.require(ctx)
    return {
        "scopes": keys.scope_options(),
        "webhook_events": webhooks.event_options(),
        "channel_accounts": keys.website_accounts(ctx),
        "rotation_note": webhooks.ROTATION_NOTE,
    }


@router.get("/summary")
def read_summary(ctx: CommandContext = Depends(_read)) -> dict[str, Any]:
    return delivery.summary(ctx)


@router.get("/keys")
def list_keys(ctx: CommandContext = Depends(_read)) -> dict[str, Any]:
    return keys.list_keys(ctx)


@router.get("/webhooks")
def list_webhooks(ctx: CommandContext = Depends(_read)) -> dict[str, Any]:
    return webhooks.list_endpoints(ctx)


@router.get("/deliveries")
def list_deliveries(
    endpoint_id: str | None = None,
    status: str | None = None,
    cursor: str | None = None,
    limit: int | None = None,
    ctx: CommandContext = Depends(_read),
) -> dict[str, Any]:
    return delivery.list_deliveries(
        ctx, endpoint_id=endpoint_id, status=status, cursor=cursor, limit=limit
    )


# --- 命令 ---------------------------------------------------------------------------------

Fn = Callable[[CommandContext, object, dict[str, Any]], str]


def _add(path: str, method: str, action: str, fn: Fn) -> None:
    def endpoint(
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        rid = request.path_params.get("rid")

        def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
            return fn(ctx, rid, body)

        if request.app.state.settings.app.mode == "production":
            return pipeline.mutate(request, raw, action=action, handler=handler, module=MODULE)
        # 沙盒：平台功能，不經模組閘、不寫 history（裁定 R-20）
        return pipeline.mutate(request, raw, action=action, handler=handler, needs_workspace=False)

    router.add_api_route(path, endpoint, methods=[method], name=action)


_add("/keys", "POST", API_KEY_CREATE, keys.create)
_add("/keys/{rid}/revoke", "POST", API_KEY_REVOKE, keys.revoke)
_add("/webhooks", "POST", ENDPOINT_CREATE, webhooks.create)
_add("/webhooks/{rid}", "PATCH", ENDPOINT_UPDATE, webhooks.update)
_add("/webhooks/{rid}/rotate-secret", "POST", ENDPOINT_ROTATE, webhooks.rotate_secret)
_add("/webhooks/{rid}/disable", "POST", ENDPOINT_DISABLE, webhooks.disable)
_add("/webhooks/{rid}/enable", "POST", ENDPOINT_ENABLE, webhooks.enable)
_add("/webhooks/{rid}/test", "POST", ENDPOINT_TEST, webhooks.send_test)
_add("/deliveries/{rid}/redeliver", "POST", REDELIVER, delivery.redeliver)
