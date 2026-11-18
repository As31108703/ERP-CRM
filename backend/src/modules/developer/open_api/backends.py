"""開放 API 的後端介面（子專案 5 §5.11、§5.14）。

路由只認 `OrderBackend`：正式模式是 `ProductionBackend`（本檔，業務資料在通路與子專案 2／4），
模擬模式（沙盒）是 Task 12 的 `SandboxBackend`（同樣的驗證、錯誤碼與輸出形狀）。
`backend_for(settings)` 依模式選擇；沙盒後端完成之前，模擬模式的開放 API 回 404 `not_found`。
"""

from typing import Any, Protocol

from src.config.settings import Settings
from src.core.problem import Problem
from src.modules.developer.open_api import catalog, events_api, orders
from src.modules.developer.open_api.models import OpenOrderIn
from src.platform.context import CommandContext


class OrderBackend(Protocol):
    def create(
        self, ctx: CommandContext, order_in: OpenOrderIn, body_digest: str
    ) -> tuple[int, dict[str, Any]]: ...

    def get(self, ctx: CommandContext, external_order_id: str) -> dict[str, Any]: ...

    def list(
        self,
        ctx: CommandContext,
        updated_since: str | None,
        cursor: str | None,
        limit: str | None,
    ) -> tuple[list[dict[str, Any]], str | None]: ...

    def cancel(
        self, ctx: CommandContext, external_order_id: str, reason: str | None
    ) -> dict[str, Any]: ...

    def products(
        self, ctx: CommandContext, code: str | None, cursor: str | None, limit: str | None
    ) -> dict[str, Any]: ...

    def inventory(
        self,
        ctx: CommandContext,
        code: str | None,
        warehouse_code: str | None,
        cursor: str | None,
        limit: str | None,
    ) -> dict[str, Any]: ...

    def events(
        self, ctx: CommandContext, since: str | None, cursor: str | None, limit: str | None
    ) -> dict[str, Any]: ...


class ProductionBackend:
    """正式模式：訂單進通路（`channels.ingest`）與子專案 2，商品與可賣量讀子專案 2。"""

    def create(
        self, ctx: CommandContext, order_in: OpenOrderIn, body_digest: str
    ) -> tuple[int, dict[str, Any]]:
        return orders.create(ctx, order_in, body_digest)

    def get(self, ctx: CommandContext, external_order_id: str) -> dict[str, Any]:
        return orders.get(ctx, external_order_id)

    def list(
        self,
        ctx: CommandContext,
        updated_since: str | None,
        cursor: str | None,
        limit: str | None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        return orders.list_orders(ctx, updated_since, cursor, limit)

    def cancel(
        self, ctx: CommandContext, external_order_id: str, reason: str | None
    ) -> dict[str, Any]:
        return orders.cancel(ctx, external_order_id, reason)

    def products(
        self, ctx: CommandContext, code: str | None, cursor: str | None, limit: str | None
    ) -> dict[str, Any]:
        return catalog.products(ctx, code, cursor, limit)

    def inventory(
        self,
        ctx: CommandContext,
        code: str | None,
        warehouse_code: str | None,
        cursor: str | None,
        limit: str | None,
    ) -> dict[str, Any]:
        return catalog.inventory(ctx, code, warehouse_code, cursor, limit)

    def events(
        self, ctx: CommandContext, since: str | None, cursor: str | None, limit: str | None
    ) -> dict[str, Any]:
        return events_api.events(ctx, since, cursor, limit)


_PRODUCTION = ProductionBackend()


def backend_for(settings: Settings) -> OrderBackend:
    if settings.app.mode == "production":
        return _PRODUCTION
    # 沙盒後端在 Task 12；在那之前模擬模式的開放 API 與不存在的路徑相同
    raise Problem(404, "not_found", "找不到指定的 API")
