"""開放 API 子應用（子專案 5 §5.11、裁定 R-22、R-25）：`create_open_api(settings, engine)` 掛在
主應用的 `/api/open/v1`（兩種模式都掛）。路由經 `backend_for` 依模式選後端：正式是
`ProductionBackend`，模擬模式是沙盒的 `SandboxBackend`；沙盒專用的路由（模擬事件、模擬選店，
`sandbox_router`）只在模擬模式掛上，正式模式是 404 `not_found`。

- 子應用自己的 `state.settings`、`state.engine`（命令管線讀 `request.app.state`，而掛載後
  `request.app` 是子應用）與錯誤處理器（主應用的處理器不會處理子應用的例外），錯誤另帶
  `doc_url`（`errors.register_doc_handlers`）。主應用的安全標頭 middleware 照樣套用；
  工作階段 middleware 只處理 `/api/v1/`，開放 API 不讀也不發 cookie。
- `openapi_url="/openapi.json"`（OpenAPI 3.1），不提供 `/docs` 與 `/redoc`。每個需要金鑰的
  路由在 `security` 列出它的權限範圍（`[{"ApiKey": ["orders:write"]}]`，公開文件頁讀這一欄）；
  建立訂單的本文是 `OpenOrderIn`；錯誤代碼表另以 `x-error-codes` 附上。
- 身分一律是 API 金鑰：寫入經 `pipeline.run_api_key`（Idempotency-Key 必填、收據 24 小時），
  讀取經 `pipeline.api_key_read`；兩者在正式模式都檢查 `channels` 模組。
- 公開（不需要金鑰）：`GET /openapi.json`、`GET /errors`（錯誤代碼表，裁定 R-25）。
"""

from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from sqlalchemy import Engine

from src.config.settings import Settings
from src.modules.developer.open_api import errors, sandbox_router
from src.modules.developer.open_api.backends import backend_for
from src.modules.developer.open_api.models import (
    CancelIn,
    CvsMapSessionOut,
    ErrorCodeOut,
    EventPage,
    InventoryPage,
    OpenOrderIn,
    OrderOut,
    OrderPage,
    ProductPage,
    parse_cancel_in,
    parse_order_in,
    validation_problem,
)
from src.modules.developer.open_api.orders import (
    CANCEL,
    CREATE,
    MODULE,
    body_digest,
    open_cvs_map_session,
)
from src.modules.developer.open_api.sandbox_router import CvsMapSessionIn
from src.modules.logistics import map_sessions
from src.platform import commands, pipeline
from src.platform.context import CommandContext

PREFIX = "/api/open/v1"
TITLE = "星軌 ERP-CRM 開放 API"
VERSION = "1"
DESCRIPTION = (
    "官網以 API 金鑰（Authorization: Bearer <金鑰>）建立訂單、查詢出貨與發票、讀取商品與可賣量。"
    "寫入請求一定要帶 Idempotency-Key。金額：品項單價是整數「分」，其他金額是新臺幣整數「元」。"
    "訂單的查詢、清單、取消與補查事件只涵蓋這把金鑰綁定的官網；webhook 端點則是公司層級，"
    "一家公司有多個官網時，每個端點都會收到所有官網的事件，請以 data.order.external_order_id 過濾。"
)
SECURITY = "ApiKey"
# 建立訂單的本文上限（最多 200 個品項）；其他寫入用命令管線的預設上限
ORDER_BODY_LIMIT = 256 * 1024
_IDEMPOTENCY_PARAM = {
    "name": "Idempotency-Key",
    "in": "header",
    "required": True,
    "description": "1–100 字元的英數字或 _ . : -；重送同一個請求時用同一個值",
    "schema": {"type": "string", "pattern": "^[A-Za-z0-9_.:-]{1,100}$"},
}


def _security(scope: str) -> dict[str, Any]:
    return {"security": [{SECURITY: [scope]}]}


def _write(scope: str, body_model: type | None) -> dict[str, Any]:
    extra: dict[str, Any] = {**_security(scope), "parameters": [_IDEMPOTENCY_PARAM]}
    if body_model is not None:
        extra["requestBody"] = {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"$ref": f"#/components/schemas/{body_model.__name__}"}
                }
            },
        }
    return extra


def _read(scope: str) -> Any:
    return Depends(pipeline.api_key_read(scope, module=MODULE))


router = APIRouter(dependencies=[Depends(commands.available(MODULE))])
# 正式模式的選店（綠界電子地圖）；模擬模式同一個路徑是沙盒的模擬選店（`sandbox_router`）
production = APIRouter(dependencies=[Depends(commands.available(map_sessions.MODULE))])
public = APIRouter()


@router.post(
    "/orders",
    summary="建立訂單",
    status_code=201,
    responses={
        201: {"model": OrderOut, "description": "已建立"},
        200: {"model": OrderOut, "description": "同一編號、同一內容的重送：回傳既有訂單"},
    },
    openapi_extra=_write("orders:write", OpenOrderIn),
)
def create_order(request: Request, raw: bytes = Depends(pipeline.raw_body)) -> JSONResponse:
    """建立一張官網訂單（本文見 OpenOrderIn）。品項以本系統的商品編號指定，對不上回 422
    product_unknown；金額對不起來回 422 amount_mismatch；庫存不足照收，`backorder` 為 true。"""
    backend = backend_for(request.app.state.settings)

    def handler(ctx: CommandContext, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return backend.create(ctx, parse_order_in(body), body_digest(body))

    return pipeline.run_api_key(
        request,
        raw,
        action=CREATE,
        scope="orders:write",
        handler=handler,
        body_limit=ORDER_BODY_LIMIT,
    )


@router.get(
    "/orders/{external_order_id}",
    summary="查詢訂單",
    responses={200: {"model": OrderOut}},
    openapi_extra=_security("orders:read"),
)
def get_order(external_order_id: str, ctx: CommandContext = _read("orders:read")) -> dict[str, Any]:
    """訂單狀態、出貨（物流業者、單號）、發票（號碼、日期）與 `version`。找不到、或不是這把金鑰的
    官網的訂單一律 404 order_missing。"""
    return backend_for(ctx.settings).get(ctx, external_order_id)


@router.get(
    "/orders",
    summary="訂單清單",
    responses={200: {"model": OrderPage}},
    openapi_extra=_security("orders:read"),
)
def list_orders(
    updated_since: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
    ctx: CommandContext = _read("orders:read"),
) -> dict[str, Any]:
    """依更新時間由舊到新分頁（`updated_since` 是帶時區的時間；`limit` 1–100，預設 50）。
    下一頁把回應的 `next_cursor` 原樣放進 `cursor`。"""
    items, next_cursor = backend_for(ctx.settings).list(ctx, updated_since, cursor, limit)
    return {"items": items, "next_cursor": next_cursor}


@router.post(
    "/orders/{external_order_id}/cancel",
    summary="取消訂單",
    responses={200: {"model": OrderOut}},
    openapi_extra=_write("orders:write", CancelIn),
)
def cancel_order(
    external_order_id: str, request: Request, raw: bytes = Depends(pipeline.raw_body)
) -> JSONResponse:
    """出貨前取消訂單（本文 `{reason?}`）；已出貨回 409 already_shipped。
    已經取消的訂單再取消時回傳原訂單。"""
    backend = backend_for(request.app.state.settings)

    def handler(ctx: CommandContext, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 200, backend.cancel(ctx, external_order_id, parse_cancel_in(body).reason)

    return pipeline.run_api_key(request, raw, action=CANCEL, scope="orders:write", handler=handler)


@router.get(
    "/products",
    summary="商品清單",
    responses={200: {"model": ProductPage}},
    openapi_extra=_security("products:read"),
)
def list_products(
    code: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
    ctx: CommandContext = _read("products:read"),
) -> dict[str, Any]:
    """啟用中的商品（已封存的不列）；`code` 指定單一商品編號。運費不是商品，
    請填在訂單的 `amounts.shipping_fee_buyer`。"""
    return backend_for(ctx.settings).products(ctx, code, cursor, limit)


@router.get(
    "/inventory",
    summary="可賣量",
    responses={200: {"model": InventoryPage}},
    openapi_extra=_security("inventory:read"),
)
def read_inventory(
    code: str | None = None,
    warehouse_code: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
    ctx: CommandContext = _read("inventory:read"),
) -> dict[str, Any]:
    """可賣量（現有庫存扣掉已承諾給訂單的數量），十進位字串；可以指定商品編號與倉庫代號。
    依商品分頁（`limit` 1–100，預設 50）；勞務不列，所以一頁可能少於 `limit` 筆，
    `next_cursor` 是 null 才表示結束。"""
    return backend_for(ctx.settings).inventory(ctx, code, warehouse_code, cursor, limit)


@router.get(
    "/events",
    summary="補查通知事件",
    responses={200: {"model": EventPage}},
    openapi_extra=_security("events:read"),
)
def list_events(
    since: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
    ctx: CommandContext = _read("events:read"),
) -> dict[str, Any]:
    """最近 30 天的通知事件，內容與 webhook 相同；給漏收 webhook 的官網補查。
    只列這把金鑰綁定的官網的訂單事件（webhook 端點是公司層級，會收到同一家公司所有官網的事件）。
    剛發生的事件要等 60 秒後才列出（確保游標之前的事件都已提交，不會因為晚提交而被跳過）；
    webhook 照常即時送出。"""
    return backend_for(ctx.settings).events(ctx, since, cursor, limit)


@production.post(
    "/cvs-map-sessions",
    summary="建立超商選店連結",
    status_code=201,
    responses={201: {"model": CvsMapSessionOut}},
    openapi_extra=_write("logistics:cvs_map", CvsMapSessionIn),
)
def create_cvs_map_session(
    request: Request, raw: bytes = Depends(pipeline.raw_body)
) -> JSONResponse:
    """一次性、30 分鐘的選店網址（綠界電子地圖）。把消費者整頁導過去（不能放在 iframe），選好門市
    後帶著 `store_id`、`store_name`、`store_address`、`brand`（綠界的物流子類型）、`session`
    導回 `return_url`。`return_url` 的網域必須登記在金鑰的選店導回網域，否則 422
    return_url_not_allowed；店家沒有設定綠界物流帳號時 409 logistics_not_configured；
    連結過期或已用過時是 410 cvs_session_expired 頁。"""

    def handler(ctx: CommandContext, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            data = CvsMapSessionIn.model_validate(body)
        except ValidationError as exc:
            raise validation_problem(exc) from None
        return 201, open_cvs_map_session(ctx, data.sub_type, data.return_url)

    return pipeline.run_api_key(
        request, raw, action=map_sessions.ACTION, scope="logistics:cvs_map", handler=handler
    )


@public.get(
    "/errors",
    summary="錯誤代碼表",
    responses={200: {"model": list[ErrorCodeOut]}},
)
def list_errors() -> list[dict[str, object]]:
    """開放 API 的錯誤代碼、狀態碼、標題與修正方式（不需要金鑰）。"""
    return errors.catalogue()


def _openapi(app: FastAPI) -> dict[str, Any]:
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(
        title=TITLE,
        version=VERSION,
        openapi_version=app.openapi_version,
        description=DESCRIPTION,
        routes=app.routes,
        servers=app.servers,
    )
    components = schema.setdefault("components", {})
    schemas = components.setdefault("schemas", {})
    bodies: list[type[BaseModel]] = [OpenOrderIn, CancelIn, CvsMapSessionIn]
    if app.state.settings.app.mode != "production":
        bodies += [sandbox_router.SimulateIn]
    for model in bodies:
        body = model.model_json_schema(ref_template="#/components/schemas/{model}")
        for name, sub in body.pop("$defs", {}).items():
            schemas.setdefault(name, sub)
        schemas[model.__name__] = body
    components["securitySchemes"] = {
        SECURITY: {
            "type": "http",
            "scheme": "bearer",
            "description": "開發者頁建立的 API 金鑰（erp_live_ 正式、erp_test_ 沙盒）",
        }
    }
    schema["x-error-codes"] = errors.catalogue()
    app.openapi_schema = schema
    return schema


def create_open_api(settings: Settings, engine: Engine) -> FastAPI:
    sub = FastAPI(
        title=TITLE,
        version=VERSION,
        description=DESCRIPTION,
        openapi_url="/openapi.json",
        docs_url=None,
        redoc_url=None,
    )
    sub.state.settings = settings
    sub.state.engine = engine
    errors.register_doc_handlers(sub)
    sub.include_router(router)
    if settings.app.mode != "production":
        sub.include_router(sandbox_router.build(_write))
    else:
        sub.include_router(production)
    sub.include_router(public)
    sub.openapi = lambda: _openapi(sub)  # type: ignore[method-assign]
    return sub
