"""每個 HTTP 請求一行日誌與監控計數（子專案 6 Task 17，preflight R-32）。

日誌一行：`{method, route, status, duration_ms, company_id, account_id, request_id}`。
- `route` 是比對到的路由樣板（例如 `/api/v1/crm/customers/{record_id}`），沒有比對到時為
  `unmatched`；不記實際網址、查詢字串、body、cookie 或任何標頭的值；
- `company_id`、`account_id` 由身分檢查通過的地方以 `note(...)` 填入（帳號工作階段、確認是成員
  之後的公司、API 金鑰所屬的公司），沒有時為 null；不記 `X-Company-Id` 標頭的原文；
- `request_id` 每個請求新產生一個（標準寫法的 UUID），也放在回應標頭 `X-Request-Id`（含未預期
  錯誤的 500，見 `errors._handle_unexpected`），方便對照客戶回報的問題。

處理中拋出例外（沒有送出回應）時記為 500，並以 error 等級記下例外（類型、遮蔽後的訊息與堆疊，
見 `core/logs`），之後伺服器再記同一個例外時略過。
"""

import time
import uuid
from typing import Any

from loguru import logger
from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.routing import Mount
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.core import logs
from src.platform import metrics

REQUEST_ID_HEADER = "X-Request-Id"
# 請求的身分（帳號、公司），放在 ASGI scope 裡，身分檢查的地方填入
_SCOPE_KEY = "erpcrm.request_log"


def note(request: Request, *, company_id: object = None, account_id: object = None) -> None:
    """記下這個請求的公司與帳號 id（只在 `RequestLogMiddleware` 底下有效，其他情況不做事）。"""
    info = request.scope.get(_SCOPE_KEY)
    if not isinstance(info, dict):
        return
    if company_id is not None:
        info["company_id"] = str(company_id)
    if account_id is not None:
        info["account_id"] = str(account_id)


def note_actor(request: Request, actor_kind: str, **ids: object) -> None:
    """記下不是帳號的身分（例如平台支援人員：`actor_kind="platform_operator"`、
    `platform_operator_id`、`support_grant_id`；API 金鑰：`api_key_id`），給匯出稽核寫進
    稽核紀錄。不寫進請求日誌那一行。"""
    info = request.scope.get(_SCOPE_KEY)
    if not isinstance(info, dict):
        return
    info["actor"] = {"actor_kind": actor_kind, **ids}


def actor(scope: Scope) -> dict[str, object]:
    """`note_actor` 記下的身分；沒有時是一般帳號 `{"actor_kind": "account"}`。"""
    info = scope.get(_SCOPE_KEY)
    found = info.get("actor") if isinstance(info, dict) else None
    return dict(found) if isinstance(found, dict) else {"actor_kind": "account"}


def request_id(scope: Scope) -> str | None:
    """這個請求的 request_id（不在 `RequestLogMiddleware` 底下時為 None）。"""
    info = scope.get(_SCOPE_KEY)
    return info.get("request_id") if isinstance(info, dict) else None


def identity(scope: Scope) -> tuple[str | None, str | None]:
    """這個請求記下的（公司 id, 帳號 id）；不在 `RequestLogMiddleware` 底下時都是 None。"""
    info = scope.get(_SCOPE_KEY)
    if not isinstance(info, dict):
        return None, None
    return info.get("company_id"), info.get("account_id")


def route_template(scope: Scope, root_path: str) -> str:
    """比對到的路由樣板；子應用（`app.mount`）的路由加上掛載的前綴。沒有比對到時為 `unmatched`。"""
    route = scope.get("route")
    path = getattr(route, "path", None)
    if route is None or isinstance(route, Mount) or not isinstance(path, str):
        return metrics.UNMATCHED
    # 子應用的 root_path 是掛載點（固定字串）；最外層的 root_path（反向代理的前綴）不算
    prefix = str(scope.get("root_path", ""))
    if prefix.startswith(root_path):
        prefix = prefix[len(root_path) :]
    return prefix + path


class RequestLogMiddleware:
    """純 ASGI middleware，加在最外層（安全標頭、session 與平台入口檢查的外面）。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()
        request_id = str(uuid.uuid4())
        info: dict[str, Any] = {"company_id": None, "account_id": None, "request_id": request_id}
        scope[_SCOPE_KEY] = info
        root_path = str(scope.get("root_path", ""))
        status = 500

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
                MutableHeaders(scope=message).append(REQUEST_ID_HEADER, request_id)
            await send(message)

        failure: BaseException | None = None
        try:
            await self.app(scope, receive, send_with_id)
        except BaseException as exc:
            failure = exc
            raise
        finally:
            seconds = time.perf_counter() - started
            route = route_template(scope, root_path)
            method = str(scope.get("method", ""))
            metrics.observe_request(route, method, status, seconds)
            bound = logger.bind(
                event="request",
                method=metrics.method_label(method),
                route=route,
                status=status,
                duration_ms=round(seconds * 1000, 1),
                company_id=info["company_id"],
                account_id=info["account_id"],
                request_id=request_id,
            )
            if failure is not None and isinstance(failure, Exception):
                bound.opt(exception=failure).error("request failed")
                logs.mark_logged(failure)
            else:
                bound.info("request")
