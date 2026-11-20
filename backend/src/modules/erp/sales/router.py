"""銷售單據的 HTTP（子專案 2 §5.8），只在正式模式掛上（模組 `sales`）。

單據（`routes.mount`，形狀見 `common.routes`，寫入需 `sales:write`、讀取需 `sales:read`）：
- 報價單 `/api/v1/sales/quotes`（`sales_quote.*`）：動作 `send`、`accept`、`decline`、`revise`、
  `to_order`、`void`（`revise`、`to_order` 的結果是新單據的 id）
- 訂單 `/api/v1/sales/sales-orders`（`sales_order.*`；模擬版占用 `/api/v1/sales/orders`）：
  動作 `confirm`、`close`、`void`、`set_deposit`、`create_customer`；
  `GET …/sales-orders/export`：訂單清單 CSV（含個資，匯出稽核）
"""

from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import Response

from src.modules.erp.common import master, routes
from src.modules.erp.sales import orders, quotes
from src.modules.erp.sales.entity import QuoteRow, SalesOrderRow
from src.modules.privacy import listexport
from src.platform import commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import company_read

MODULE = "sales"
QUOTE = quotes.PREFIX
ORDER = orders.PREFIX

commands.register_production(
    MODULE,
    Command(f"{QUOTE}.create", "sales:write", "create", label="新增報價單"),
    Command(f"{QUOTE}.update", "sales:write", "update", label="修改報價單"),
    Command(f"{QUOTE}.send", "sales:write", "transition", label="送出報價單"),
    Command(f"{QUOTE}.accept", "sales:write", "transition", label="客戶接受報價"),
    Command(f"{QUOTE}.decline", "sales:write", "transition", label="客戶拒絕報價"),
    Command(f"{QUOTE}.revise", "sales:write", "create", label="報價另存新版"),
    Command(f"{QUOTE}.void", "sales:write", "transition", label="作廢報價單"),
    Command(f"{QUOTE}.to_order", "sales:write", "create", label="報價轉訂單"),
    Command(f"{ORDER}.create", "sales:write", "create", label="新增訂單"),
    Command(f"{ORDER}.update", "sales:write", "update", label="修改訂單"),
    Command(f"{ORDER}.confirm", "sales:write", "transition", label="確認訂單"),
    Command(f"{ORDER}.close", "sales:write", "transition", label="結案訂單"),
    Command(f"{ORDER}.void", "sales:write", "transition", label="作廢訂單"),
    Command(f"{ORDER}.set_deposit", "sales:write", "update", label="登記訂金"),
    Command(f"{ORDER}.create_customer", "sales:write", "create", label="訂單買方建立為客戶"),
)

router = APIRouter(prefix="/api/v1/sales")
Gate = Depends(commands.available(MODULE))


# 掛在單據路由（`/sales-orders/{id}`）之前，`export` 才不會被當成單據 id
@router.get("/sales-orders/export", dependencies=[Gate])
def export_orders(ctx: CommandContext = Depends(company_read("sales:read"))) -> Response:
    """訂單清單 CSV（新的在前；業務、倉管的買方電話與地址是遮罩值，停止利用的訂單買方欄位為空）。
    下載寫匯出稽核（子專案 6 Task 20）。"""
    master.require_module(ctx, MODULE)
    header, rows = orders.export_rows(ctx, listexport.LIST_EXPORT_MAX + 1)
    return listexport.csv_response("訂單.csv", header, rows, personal=True)


def _mount(base: str, prefix: str, model: type[Any], mod: Any, verbs: tuple[str, ...]) -> None:
    routes.mount(
        router,
        routes.DocResource(
            base=base,
            action_prefix=prefix,
            module=MODULE,
            read_permission="sales:read",
            model=model,
            create=mod.create,
            update=mod.update,
            verbs={verb: (f"{prefix}.{verb}", getattr(mod, verb)) for verb in verbs},
            out=mod.out,
            summary=mod.summary,
            prefetch=getattr(mod, "prefetch", None),
        ),
    )


_mount(
    "/quotes", QUOTE, QuoteRow, quotes, ("send", "accept", "decline", "revise", "to_order", "void")
)
_mount(
    "/sales-orders",
    ORDER,
    SalesOrderRow,
    orders,
    ("confirm", "close", "void", "set_deposit", "create_customer"),
)
