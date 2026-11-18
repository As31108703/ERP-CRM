"""沙盒專用的開放 API 路由（子專案 5 §5.14、計畫裁定 12）：只在模擬模式掛上，正式模式與不存在的
路徑相同（404 `not_found`）。

- `POST /sandbox/orders/{external_order_id}/simulate {event, carrier?, tracking_number?}`
  （scope `orders:write`，命令 `sandbox_order.simulate`「沙盒模擬」）：模擬出貨、送達、退回、
  開立發票，觸發與正式相同格式的 webhook（見 `sandbox_backend.simulate`）。
- `POST /cvs-map-sessions {sub_type, return_url}`（scope `logistics:cvs_map`，命令
  `sandbox_cvs_map_session.create`「建立沙盒選店連結」）→ 201 `{url, expires_at}`。路徑與正式
  相同（正式模式由綠界物流流程提供，計畫 Task 15）。
- `GET`／`POST /sandbox/cvs-map/{token}`：模擬選店頁（不需要金鑰，不列入 OpenAPI 文件）。

兩個命令都經 `pipeline.run_api_key`（Idempotency-Key、收據、沙盒的 session 鎖與版本），只宣告
在模擬模式（`simulation_only`），不寫 history。
"""

from collections.abc import Callable
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.responses import Response

from src.modules.channels.unified import Carrier
from src.modules.developer.common import MANAGE, MODULE
from src.modules.developer.open_api import sandbox_backend, sandbox_cvs_page
from src.modules.developer.open_api.models import CvsMapSessionOut, OrderOut, validation_problem
from src.platform import commands, pipeline
from src.platform.commands import Command
from src.platform.context import CommandContext

SIMULATE = "sandbox_order.simulate"
CVS_MAP_CREATE = "sandbox_cvs_map_session.create"
# 綠界電子地圖的超商子類型（LogisticsSubType，外部格式的值）
CVS_SUB_TYPES = (
    "FAMI",
    "UNIMART",
    "UNIMARTFREEZE",
    "HILIFE",
    "OKMART",
    "FAMIC2C",
    "UNIMARTC2C",
    "HILIFEC2C",
    "OKMARTC2C",
)

commands.register(
    MODULE,
    Command(SIMULATE, MANAGE, "transition", simulation_only=True, label="沙盒模擬"),
    Command(CVS_MAP_CREATE, MANAGE, "create", simulation_only=True, label="建立沙盒選店連結"),
)


class SimulateIn(BaseModel):
    """沙盒模擬事件。`shipped` 可以指定物流業者與單號（不指定時是 tcat 與 SBX 加 10 位數字）。"""

    model_config = ConfigDict(extra="forbid")

    event: Literal["shipped", "delivered", "returned", "invoice_issued"] = Field(
        description="shipped：出貨；delivered：送達；returned：退回；invoice_issued：開立發票"
    )
    carrier: Carrier | None = Field(default=None, description="物流業者代碼（只用於 shipped）")
    tracking_number: str | None = Field(
        default=None, min_length=1, max_length=50, description="物流單號（只用於 shipped）"
    )


class CvsMapSessionIn(BaseModel):
    """建立超商選店連結。"""

    model_config = ConfigDict(extra="forbid")

    sub_type: Literal[CVS_SUB_TYPES] = Field(  # type: ignore[valid-type]
        description="超商類型（綠界的 LogisticsSubType，例如 UNIMARTC2C、FAMIC2C）"
    )
    return_url: str = Field(
        min_length=1,
        max_length=sandbox_cvs_page.RETURN_URL_MAX,
        description="選好門市後導回的網址；網域必須登記在金鑰的選店導回網域",
    )


def _parse[T: BaseModel](model: type[T], body: dict[str, Any]) -> T:
    try:
        return model.model_validate(body)
    except ValidationError as exc:
        raise validation_problem(exc) from None


def _base_url(request: Request) -> str:
    """選店連結的開頭：`APP__PUBLIC_URL`；沒有設定時用這個請求的網址。"""
    public_url = request.app.state.settings.app.public_url
    return public_url or f"{request.url.scheme}://{request.url.netloc}"


WriteExtra = Callable[[str, type | None], dict[str, Any]]


def build(write: WriteExtra) -> APIRouter:
    """沙盒路由（`write` 產生寫入路由的 OpenAPI 片段：權限範圍、Idempotency-Key 與本文）。"""
    router = APIRouter()

    @router.post(
        "/sandbox/orders/{external_order_id}/simulate",
        summary="沙盒：模擬出貨、送達、退回與開立發票",
        responses={200: {"model": OrderOut}},
        openapi_extra=write("orders:write", SimulateIn),
    )
    def simulate(
        external_order_id: str, request: Request, raw: bytes = Depends(pipeline.raw_body)
    ) -> JSONResponse:
        """只有沙盒（erp_test_ 金鑰）有這個端點。出貨要已接單；送達、退回要已出貨；開立發票要
        未取消且只能一次，不符時 409 sandbox_transition（說明目前狀態與可以模擬的事件）。
        每次 `version` 加 1，並送出與正式相同格式的 webhook；模擬的發票號碼是 ZZ 加 8 位數，
        `data.invoice.simulated` 為 true。"""

        def handler(ctx: CommandContext, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            data = _parse(SimulateIn, body)
            out = sandbox_backend.simulate(
                ctx, external_order_id, data.event, data.carrier, data.tracking_number
            )
            return 200, out

        return pipeline.run_api_key(
            request, raw, action=SIMULATE, scope="orders:write", handler=handler
        )

    @router.post(
        "/cvs-map-sessions",
        summary="建立超商選店連結",
        status_code=201,
        responses={201: {"model": CvsMapSessionOut}},
        openapi_extra=write("logistics:cvs_map", CvsMapSessionIn),
    )
    def create_cvs_map_session(
        request: Request, raw: bytes = Depends(pipeline.raw_body)
    ) -> JSONResponse:
        """一次性、30 分鐘的選店網址。把消費者導過去，選好門市後帶著
        `store_id`、`store_name`、`store_address`、`brand`、`session` 導回 `return_url`。
        `return_url` 的網域必須登記在金鑰的選店導回網域，否則 422 return_url_not_allowed；
        連結過期或已用過時是 410 cvs_session_expired 頁。沙盒的選店頁是本系統的模擬頁
        （三家「沙盒測試門市」）。"""
        base_url = _base_url(request)

        def handler(ctx: CommandContext, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            data = _parse(CvsMapSessionIn, body)
            out = sandbox_cvs_page.open_session(
                ctx, sub_type=data.sub_type, return_url=data.return_url, base_url=base_url
            )
            return 201, out

        return pipeline.run_api_key(
            request, raw, action=CVS_MAP_CREATE, scope="logistics:cvs_map", handler=handler
        )

    @router.get("/sandbox/cvs-map/{token}", include_in_schema=False)
    def cvs_map_page(token: str, request: Request) -> Response:
        return sandbox_cvs_page.page(request.app.state.engine, token)

    @router.post("/sandbox/cvs-map/{token}", include_in_schema=False)
    def cvs_map_choose(
        token: str, request: Request, raw: bytes = Depends(pipeline.raw_body)
    ) -> Response:
        return sandbox_cvs_page.choose(request.app.state.engine, token, raw)

    return router
