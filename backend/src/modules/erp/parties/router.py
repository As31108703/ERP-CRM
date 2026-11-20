"""供應商與客戶交易資料的 HTTP 路由，只在正式模式掛上（子專案 2 §5.3）。

- 供應商（模組 `purchasing`）：`GET|POST /api/v1/purchasing/suppliers`、
  `GET|PATCH …/{id}`（`If-Match-Record` 是 crm 紀錄的 `row_version`）、`POST …/{id}/archive|restore`
- 客戶清單（模組 `crm`）：`GET /api/v1/crm/customers?q=&limit=&cursor=&include_archived=`
  （同供應商清單：`q` 比對名稱、編號、統一編號，`{items: [{...紀錄, profile}], next_cursor}`）
- 客戶交易資料（模組 `crm`）：`GET|PATCH /api/v1/crm/customers/{id}/profile`
  （`If-Match-Record` 是交易資料的 `row_version`）、
  `GET /api/v1/crm/customers/duplicates?email=&phone=`
- 客戶清單匯出（模組 `crm`）：`GET /api/v1/crm/customers/export`（CSV，含個資，匯出稽核）
"""

from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import Response

from src.modules.erp.common import master
from src.modules.erp.parties import service
from src.modules.privacy import listexport
from src.platform import commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import company_read

PURCHASING = "purchasing"
CRM = "crm"

commands.register_production(
    PURCHASING,
    Command("supplier.create", "purchasing:write", "create", label="新增供應商"),
    Command("supplier.update", "purchasing:write", "update", label="修改供應商"),
    Command("supplier.archive", "purchasing:write", "transition", label="封存供應商"),
    Command("supplier.restore", "purchasing:write", "transition", label="還原供應商"),
)
commands.register(
    CRM, Command("customer_profile.update", "crm:write", "update", label="修改客戶交易資料")
)

router = APIRouter(prefix="/api/v1")


def _add(path: str, method: str, action: str, module: str, fn: master.CommandFn, versioned: bool):
    master.add_command(
        router, path, method=method, action=action, module=module, fn=fn, versioned=versioned
    )


_add("/purchasing/suppliers", "POST", "supplier.create", PURCHASING, service.create_supplier, False)
_add(
    "/purchasing/suppliers/{rid}",
    "PATCH",
    "supplier.update",
    PURCHASING,
    service.update_supplier,
    True,
)
_add(
    "/purchasing/suppliers/{rid}/archive",
    "POST",
    "supplier.archive",
    PURCHASING,
    service.archive_supplier,
    True,
)
_add(
    "/purchasing/suppliers/{rid}/restore",
    "POST",
    "supplier.restore",
    PURCHASING,
    service.restore_supplier,
    True,
)
_add(
    "/crm/customers/{rid}/profile",
    "PATCH",
    "customer_profile.update",
    CRM,
    service.update_customer_profile,
    True,
)

PurchasingGate = Depends(commands.available(PURCHASING))
CrmGate = Depends(commands.available(CRM))


@router.get("/purchasing/suppliers", dependencies=[PurchasingGate])
def list_suppliers(
    ctx: CommandContext = Depends(company_read("purchasing:read")),
    q: str | None = None,
    include_archived: bool = False,
    cursor: str | None = None,
    limit: str | None = None,
) -> dict[str, Any]:
    master.require_module(ctx, PURCHASING)
    return service.list_suppliers(
        ctx, q=q, include_archived=include_archived, cursor=cursor, limit=limit
    )


@router.get("/purchasing/suppliers/{rid}", dependencies=[PurchasingGate])
def read_supplier(
    rid: str, ctx: CommandContext = Depends(company_read("purchasing:read"))
) -> dict[str, Any]:
    master.require_module(ctx, PURCHASING)
    return service.read_supplier(ctx, rid)


@router.get("/crm/customers", dependencies=[CrmGate])
def list_customers(
    ctx: CommandContext = Depends(company_read("crm:read")),
    q: str | None = None,
    include_archived: bool = False,
    cursor: str | None = None,
    limit: str | None = None,
) -> dict[str, Any]:
    """客戶清單（含交易資料）：單據的客戶選擇器以 `q` 搜尋名稱、編號、統一編號。"""
    master.require_module(ctx, CRM)
    return service.list_customers(
        ctx, q=q, include_archived=include_archived, cursor=cursor, limit=limit
    )


@router.get("/crm/customers/export", dependencies=[CrmGate])
def export_customers(ctx: CommandContext = Depends(company_read("crm:read"))) -> Response:
    """客戶清單 CSV（未封存的客戶與交易資料；業務、倉管的電話與地址是遮罩值）。下載寫匯出稽核
    （子專案 6 Task 20）。"""
    master.require_module(ctx, CRM)
    header, rows = service.customer_export_rows(ctx, listexport.LIST_EXPORT_MAX + 1)
    return listexport.csv_response("客戶.csv", header, rows, personal=True)


@router.get("/crm/customers/duplicates", dependencies=[CrmGate])
def customer_duplicates(
    ctx: CommandContext = Depends(company_read("crm:read")),
    email: str | None = None,
    phone: str | None = None,
) -> dict[str, Any]:
    master.require_module(ctx, CRM)
    ids = service.possible_duplicates(
        ctx.db, ctx.require_workspace().id, "customers", email=email, phone=phone
    )
    return {"ids": [str(i) for i in ids]}


@router.get("/crm/customers/{rid}/profile", dependencies=[CrmGate])
def read_customer_profile(
    rid: str, ctx: CommandContext = Depends(company_read("crm:read"))
) -> dict[str, Any]:
    master.require_module(ctx, CRM)
    return service.read_customer_profile(ctx, rid)
