"""製造單據的 HTTP（子專案 2 §5.9），只在正式模式掛上（模組 `manufacturing`）。

單據（`routes.mount`，形狀見 `common.routes`；讀取 `manufacturing:read`，
寫入 `manufacturing:write`）：
- 工單 `/api/v1/manufacturing/work-orders`（`work_order.*`：`release`、`complete`、`close`、`void`）
- 領料單 `/api/v1/manufacturing/issues`（`material_issue.*`：`post`、`void`）
- 退料單 `/api/v1/manufacturing/returns`（`material_return.*`：`post`、`void`）
- 完工入庫單 `/api/v1/manufacturing/fg-receipts`（`fg_receipt.*`：`post`、`void`、
  `set_subcontract_fee`；補填委外加工費要 `purchasing:write`）

模擬版有同路徑的 `POST /work-orders` 與 `POST /work-orders/{id}/complete`：正式模式的 router
先掛（`app.create_app`），所以正式模式由這裡處理；模擬版其餘的工單路由在正式模式照舊 404。
"""

from typing import Any

from fastapi import APIRouter

from src.modules.erp.common import routes
from src.modules.erp.manufacturing import fg_receipts, issues, material_returns, work_orders
from src.modules.erp.manufacturing.wo_entity import (
    FgReceiptRow,
    IssueRow,
    MaterialReturnRow,
    WorkOrderRow,
)
from src.platform import commands
from src.platform.commands import Command

MODULE = "manufacturing"
WRITE = "manufacturing:write"

commands.register_production(
    MODULE,
    Command("work_order.create", WRITE, "create", label="新增工單"),
    Command("work_order.update", WRITE, "update", label="修改工單"),
    Command("work_order.release", WRITE, "transition", label="下達工單"),
    Command("work_order.complete", WRITE, "transition", label="工單完工"),
    Command("work_order.close", WRITE, "transition", label="工單結案"),
    Command("work_order.void", WRITE, "transition", label="作廢工單"),
    Command("material_issue.create", WRITE, "create", label="新增領料單"),
    Command("material_issue.update", WRITE, "update", label="修改領料單"),
    Command("material_issue.post", WRITE, "transition", label="過帳領料單"),
    Command("material_issue.void", WRITE, "transition", label="作廢領料單"),
    Command("material_return.create", WRITE, "create", label="新增退料單"),
    Command("material_return.update", WRITE, "update", label="修改退料單"),
    Command("material_return.post", WRITE, "transition", label="過帳退料單"),
    Command("material_return.void", WRITE, "transition", label="作廢退料單"),
    Command("fg_receipt.create", WRITE, "create", label="新增完工入庫單"),
    Command("fg_receipt.update", WRITE, "update", label="修改完工入庫單"),
    Command("fg_receipt.post", WRITE, "transition", label="確認完工入庫"),
    Command("fg_receipt.void", WRITE, "transition", label="作廢完工入庫單"),
    # 加工費是應付帳款的來源：由有採購寫入權限的身分填寫（倉管、會計）
    Command(
        "fg_receipt.set_subcontract_fee",
        "purchasing:write",
        "update",
        label=fg_receipts.FEE_LABEL,
    ),
)

router = APIRouter(prefix="/api/v1/manufacturing")


def _mount(path: str, prefix: str, model: type[Any], mod: Any, verbs: tuple[str, ...]) -> None:
    routes.mount(
        router,
        routes.DocResource(
            base=path,
            action_prefix=prefix,
            module=MODULE,
            read_permission="manufacturing:read",
            model=model,
            create=mod.create,
            update=mod.update,
            verbs={verb: (f"{prefix}.{verb}", getattr(mod, verb)) for verb in verbs},
            out=mod.out,
            summary=mod.summary,
        ),
    )


_mount(
    "/work-orders",
    work_orders.PREFIX,
    WorkOrderRow,
    work_orders,
    ("release", "complete", "close", "void"),
)
_mount("/issues", issues.PREFIX, IssueRow, issues, ("post", "void"))
_mount("/returns", material_returns.PREFIX, MaterialReturnRow, material_returns, ("post", "void"))
_mount(
    "/fg-receipts",
    fg_receipts.PREFIX,
    FgReceiptRow,
    fg_receipts,
    ("post", "void", "set_subcontract_fee"),
)
