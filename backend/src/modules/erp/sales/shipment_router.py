"""出貨與銷貨退回的 HTTP（子專案 2 §5.8），只在正式模式掛上（模組 `sales`，讀取 `sales:read`）。

單據（`routes.mount`，形狀見 `common.routes`）：
- 出貨單 `/api/v1/sales/shipments`：`shipment.create|update|void|set_tracking`（`sales:write`）、
  `shipment.post`（`sales:ship`，「確認出貨」，倉管也可以）
- 銷貨退回單 `/api/v1/sales/returns`：`sales_return.create|update|post|void`（`sales:write`）

發票請求的回呼命令 `sales.invoice_issued|invoice_voided|invoice_adjusted`（`sales:write`、
`allow_system=True`）沒有 HTTP 路由，只由子專案 4 以系統身分執行（handler 見 `callbacks`）。
"""

from typing import Any

from fastapi import APIRouter

from src.modules.erp.common import routes
from src.modules.erp.sales import returns, shipments
from src.modules.erp.sales.shipment_entity import ReturnRow, ShipmentRow
from src.platform import commands
from src.platform.commands import Command

MODULE = "sales"
WRITE = "sales:write"
SHIP = shipments.PREFIX
RETURN = returns.PREFIX

commands.register_production(
    MODULE,
    Command(f"{SHIP}.create", WRITE, "create", label="新增出貨單"),
    Command(f"{SHIP}.update", WRITE, "update", label="修改出貨單"),
    Command(f"{SHIP}.post", "sales:ship", "transition", label="確認出貨"),
    Command(f"{SHIP}.void", WRITE, "transition", label="作廢出貨單"),
    Command(f"{SHIP}.set_tracking", WRITE, "update", label="填寫物流單號"),
    Command(f"{RETURN}.create", WRITE, "create", label="新增銷貨退回單"),
    Command(f"{RETURN}.update", WRITE, "update", label="修改銷貨退回單"),
    Command(f"{RETURN}.post", WRITE, "transition", label="過帳銷貨退回單"),
    Command(f"{RETURN}.void", WRITE, "transition", label="作廢銷貨退回單"),
    Command(
        "sales.invoice_issued",
        WRITE,
        "update",
        allow_system=True,
        allowed_when_read_only=True,
        label="回填發票號碼",
    ),
    Command(
        "sales.invoice_voided",
        WRITE,
        "update",
        allow_system=True,
        allowed_when_read_only=True,
        label="回填發票作廢",
    ),
    Command(
        "sales.invoice_adjusted",
        WRITE,
        "update",
        allow_system=True,
        allowed_when_read_only=True,
        label="回填折讓結果",
    ),
)

router = APIRouter(prefix="/api/v1/sales")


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


_mount("/shipments", SHIP, ShipmentRow, shipments, ("post", "void", "set_tracking"))
_mount("/returns", RETURN, ReturnRow, returns, ("post", "void"))
