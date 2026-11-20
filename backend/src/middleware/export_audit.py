"""匯出稽核（子專案 6 Task 20）：正式模式下，回應是 CSV 或 XLSX 的 GET 成功時寫一筆公司稽核
`data.exported`：`changes={"route": 路由樣板, "rows": 筆數, "personal": 是否含個資}`（超過上限
只匯出前面的筆數時另有 `"truncated": true`）。

- 筆數與是否含個資由各匯出路由以回應標頭 `X-Export-Rows`、`X-Export-Personal: 1` 告知；
  沒有標頭時 `rows` 為 null、`personal` 為 false；
- 公司與帳號取自請求日誌記下的身分（`request_log.identity`：確認是成員之後才有公司）；沒有公司
  的回應不寫。不是帳號的身分照 `request_log.note_actor` 記下的寫：平台支援人員記
  `actor_kind="platform_operator"` 與營運人員、支援授權（與子專案 6 Task 12 的稽核相同），
  API 金鑰記 `api_key_id`；
- 稽核在送出回應之前寫入並提交：寫不進去時回 500，不交出沒有留下紀錄的匯出檔；
- 不記網址、查詢字串或檔案內容。
"""

from typing import Any

import anyio
from sqlalchemy import insert
from sqlmodel import Session
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.core import clock
from src.middleware import request_log
from src.platform.audit import USER_AGENT_MAX, AuditLogRow

EVENT = "data.exported"
ROWS_HEADER = "x-export-rows"
PERSONAL_HEADER = "x-export-personal"
TRUNCATED_HEADER = "x-export-truncated"
_EXPORT_TYPES = ("text/csv", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def is_export(content_type: str) -> bool:
    media = content_type.split(";", 1)[0].strip().casefold()
    return media in _EXPORT_TYPES


def _rows(value: str | None) -> int | None:
    if value is None or not value.isascii() or not value.isdigit() or len(value) > 12:
        return None
    return int(value)


_ACTOR_IDS = ("platform_operator_id", "support_grant_id", "api_key_id")


def _actor(found: dict[str, object]) -> dict[str, object]:
    """稽核列的身分欄位：`actor_kind` 與它的 id（只取稽核表有的欄位）。"""
    out: dict[str, object] = {"actor_kind": str(found.get("actor_kind") or "account")}
    for name in _ACTOR_IDS:
        if found.get(name) is not None:
            out[name] = found[name]
    return out


def _write(engine: Any, values: dict[str, Any]) -> None:
    with Session(engine) as db:
        db.execute(insert(AuditLogRow.__table__).values(**values))  # type: ignore[attr-defined]
        db.commit()


class ExportAuditMiddleware:
    """純 ASGI middleware；只在正式模式加上（`app.py`），放在請求日誌裡面一層。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") != "GET":
            await self.app(scope, receive, send)
            return
        root_path = str(scope.get("root_path", ""))

        async def audited(message: Message) -> None:
            if message["type"] == "http.response.start" and 200 <= message["status"] < 300:
                headers = Headers(raw=message.get("headers", []))
                company_id, account_id = request_log.identity(scope)
                if is_export(headers.get("content-type", "")) and company_id is not None:
                    request_headers = Headers(scope=scope)
                    client = scope.get("client")
                    values = {
                        "company_id": company_id,
                        "account_id": account_id,
                        "event": EVENT,
                        "changes": {
                            "route": request_log.route_template(scope, root_path),
                            "rows": _rows(headers.get(ROWS_HEADER)),
                            "personal": headers.get(PERSONAL_HEADER) == "1",
                            # 超過一次的上限、只匯出前面的筆數（`listexport`）時才記
                            **({"truncated": True} if headers.get(TRUNCATED_HEADER) == "1" else {}),
                        },
                        "ip": client[0] if client else None,
                        "user_agent": request_headers.get("user-agent", "")[:USER_AGENT_MAX]
                        or None,
                        "at": clock.utcnow(),
                        **_actor(request_log.actor(scope)),
                    }
                    engine = scope["app"].state.engine
                    await anyio.to_thread.run_sync(_write, engine, values)
            await send(message)

        await self.app(scope, receive, audited)
