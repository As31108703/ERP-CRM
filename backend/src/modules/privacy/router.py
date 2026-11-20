"""個資保護的 HTTP 與命令（子專案 6 Task 20；只在正式模式掛上，平台功能 `privacy`）。

寫入（命令管線；全部 `allowed_when_read_only=True`）：
- `POST /api/v1/privacy/requests`：`privacy.request_create`（「建立個資請求」，`privacy:manage`）；
- `POST /api/v1/privacy/requests/{request_id}/close`：`privacy.request_close`（「結案個資請求」）；
- `POST /api/v1/privacy/export`：`privacy.export_subject`（「匯出當事人資料」），回應的
  `reveal.download_token` 只出現一次；
- `POST /api/v1/privacy/erase`：`privacy.erase_subject`（類型 `pii_erase`，「停止利用並遮蔽」）；
- `POST /api/v1/privacy/reveal {target_kind, target_id, field}`：`pii.reveal`（「顯示完整個資」，
  `system` 類型）：需要該清單的讀取權限（例如客戶 `crm:read`），完整值放在回應的 `reveal.value`
  （不寫入收據與 history），稽核 `pii.revealed`（`changes={"field": field}`，不記值）。限制顯示的
  單據，沒有老闆、會計、記帳士角色時 403 `pii_restricted`。
- 系統命令 `privacy.retention_clear`（「保存期滿清除個資」，`retention.py`）。

讀取（`privacy:manage`）：`GET /requests`、`POST /lookup {key_kind, key_value}`（讀取，不是命令：
查找鍵放在 body，不進網址與存取日誌；檢查 Origin 與 CSRF；每個帳號每小時有次數上限；寫稽核
`privacy.lookup`）、`GET /options`（查找鍵與請求種類的白話名稱與固定說明，畫面照登，
preflight R-29）、`GET /exports/{token}`（下載 xlsx，回應標頭 `X-Export-Rows`、
`X-Export-Personal: 1`，由匯出稽核中介層寫 `data.exported`）。
"""

from typing import Any
from urllib.parse import quote as url_quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from src.core.problem import Problem, ensure
from src.modules.privacy import erase, export, mask, requests, retention, sources
from src.platform import audit, commands, permissions
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    check_csrf,
    check_origin,
    company_read,
    get_pipeline,
    parse_body,
    raw_body,
    support_read_only,
)

MODULE = "privacy"
PERMISSION = requests.PERMISSION
REVEAL = "pii.reveal"
REVEALED = "pii.revealed"
EXPORTED = "data.exported"
FIELD_MAX = 100
TARGET_ID_MAX = 100
# 「個資請求」頁固定的說明（畫面照登）
EXPLAIN = "帳務單據依法要保存，系統會保留單據但遮蔽並限制個人資料，保存期滿自動清除。"
STOP_USE_EXPLAIN = (
    "停止利用並遮蔽：客戶、聯絡人、會員的姓名、電話、email、地址與載具立即改成"
    f"「{retention.ERASED}」並封存；訂單、出貨單、發票等帳務單據依法保留，"
    "只有老闆、會計、記帳士查帳時看得到，保存期滿自動清除。"
    "稽核紀錄中舊的客戶名稱不會改寫。"
)

commands.register_production(
    MODULE,
    Command(
        requests.CREATE, PERMISSION, "create", label="建立個資請求", allowed_when_read_only=True
    ),
    Command(
        requests.CLOSE, PERMISSION, "transition", label="結案個資請求", allowed_when_read_only=True
    ),
    Command(
        export.EXPORT, PERMISSION, "create", label="匯出當事人資料", allowed_when_read_only=True
    ),
    Command(
        erase.ERASE, PERMISSION, "pii_erase", label="停止利用並遮蔽", allowed_when_read_only=True
    ),
    Command(REVEAL, "company:read", "system", label="顯示完整個資", allowed_when_read_only=True),
    Command(
        retention.CLEAR,
        PERMISSION,
        "system",
        label="保存期滿清除個資",
        allow_system=True,
        allowed_when_read_only=True,
        module_exempt=True,
    ),
)
audit.register_target(requests.TARGET, "個資請求")
audit.register_target(export.TARGET, "當事人資料匯出")
audit.register_event(REVEALED, MODULE, "顯示完整個資")
audit.register_event(requests.LOOKUP, MODULE, "查找當事人資料")
audit.register_event(EXPORTED, MODULE, "下載匯出檔")

router = APIRouter(prefix="/api/v1/privacy")
Pipeline = Depends(get_pipeline)
Raw = Depends(raw_body)
Manage = Depends(company_read(PERMISSION))


def _mutate(
    request: Request, raw: bytes, pipeline: CommandPipeline, action: str, handler: Any
) -> MutationResponse:
    return pipeline.mutate(request, raw, action=action, handler=handler, module=None)


@router.post("/requests")
def create_request(
    request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> MutationResponse:
    return _mutate(request, raw, pipeline, requests.CREATE, requests.create_request)


@router.post("/requests/{request_id}/close")
def close_request(
    request_id: str, request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        return requests.close_request(ctx, request_id, body)

    return _mutate(request, raw, pipeline, requests.CLOSE, handler)


@router.post("/export")
def export_subject(
    request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> MutationResponse:
    return _mutate(request, raw, pipeline, export.EXPORT, export.export_subject)


@router.post("/erase")
def erase_subject(
    request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> MutationResponse:
    return _mutate(request, raw, pipeline, erase.ERASE, erase.erase_subject)


@router.get("/requests")
def list_requests(ctx: CommandContext = Manage) -> dict[str, Any]:
    return {"explain": EXPLAIN, "items": requests.list_requests(ctx)}


@router.get("/options")
def options(ctx: CommandContext = Manage) -> dict[str, Any]:
    del ctx
    return {
        "key_kinds": [{"value": k, "label": v} for k, v in sources.KEY_KINDS.items()],
        "request_kinds": [{"value": k, "label": v} for k, v in requests.KINDS.items()],
        "close_statuses": [
            {"value": k, "label": requests.STATUSES[k]} for k in requests.CLOSE_STATUSES
        ],
        "due_days": requests.DUE_DAYS,
        "explain": EXPLAIN,
        "stop_use_explain": STOP_USE_EXPLAIN,
        "export_note": export.download_note(),
    }


@router.post("/lookup")
def lookup(request: Request, raw: bytes = Raw, ctx: CommandContext = Manage) -> dict[str, Any]:
    """讀取（不是命令，不寫收據）：查找鍵放在 body，不會出現在網址與任何存取日誌。
    POST 照寫入檢查 Origin 與 CSRF（跨站表單不能用掉次數上限或寫稽核）。"""
    if ctx.auth_session is None:
        raise support_read_only()
    check_origin(request, ctx.settings)
    check_csrf(request, ctx.auth_session.csrf)
    body = parse_body(raw)
    ensure(set(body) == requests.LOOKUP_KEYS, 422, "payload_invalid", "參數不符")
    requests.throttle_lookup(request.app.state.engine, ctx)
    out = requests.lookup(ctx, body)
    requests.record_lookup(
        request.app.state.engine, ctx, str(body["key_kind"]), len(out["hits"]), request
    )
    return out


@router.get("/exports/{token}")
def download(token: str, ctx: CommandContext = Manage) -> Response:
    row = export.load_download(ctx, token)
    name = "當事人資料.xlsx"
    disposition = f"attachment; filename=\"subject.xlsx\"; filename*=UTF-8''{url_quote(name)}"
    return Response(
        row.file_data or b"",
        media_type=export.XLSX,
        headers={
            "Content-Disposition": disposition,
            "Cache-Control": "no-store",
            "X-Export-Rows": str(row.row_count),
            "X-Export-Personal": "1",
        },
    )


# --- 顯示完整個資 --------------------------------------------------------------------------------


def _reveal_invalid() -> Problem:
    return Problem(422, "reveal_invalid", "沒有這個可以顯示的欄位")


def reveal(ctx: CommandContext, body: dict[str, Any]) -> str:
    ensure(set(body) == {"target_kind", "target_id", "field"}, 422, "payload_invalid", "參數不符")
    target = mask.reveal_target(body["target_kind"])
    target_id, field = body["target_id"], body["field"]
    if (
        target is None
        or not isinstance(target_id, str)
        or not 0 < len(target_id) <= TARGET_ID_MAX
        or not isinstance(field, str)
        or not 0 < len(field) <= FIELD_MAX
    ):
        raise _reveal_invalid()
    if not permissions.has(ctx.roles, target.permission):
        raise Problem(403, "permission_denied", "沒有權限執行這項操作")
    company_id = ctx.require_workspace().id
    row = sources.fetch_row(
        ctx.db, target.table, target.id_column, target.company_column, company_id, target_id
    )
    if row is None:
        raise Problem(404, "reveal_missing", "找不到這筆資料")
    column, *path = field.split(".")
    personal = audit.personal_columns(target.table, _RowView(row))
    if column not in personal or column.endswith("_enc") or column not in row:
        raise _reveal_invalid()
    if mask.is_restricted(ctx, target.table, target_id):
        raise Problem(
            403, "pii_restricted", "這筆資料已依當事人請求限制顯示，只有老闆、會計、記帳士看得到"
        )
    value: Any = row[column]
    for part in path:
        value = value.get(part) if isinstance(value, dict) else None
    ctx.reveal = {"value": value if isinstance(value, str) else ""}
    audit.note(
        ctx,
        event=REVEALED,
        target_kind=target.kind,
        target_id=target_id,
        changes={"field": field},
    )
    return target_id


class _RowView:
    """讓依資料列決定的個資宣告（例如聯絡人的姓名）讀得到欄位。"""

    def __init__(self, row: dict[str, Any]) -> None:
        self._row = row

    def __getattr__(self, name: str) -> Any:
        return self._row.get(name)


@router.post("/reveal")
def reveal_route(
    request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> MutationResponse:
    return _mutate(request, raw, pipeline, REVEAL, reveal)
