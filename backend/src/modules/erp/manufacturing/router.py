"""製造的 HTTP 路由（子專案 2 §5.9），只在正式模式掛上（模組 `manufacturing`）。

- `GET /api/v1/manufacturing/boms?item_id=&status=&cursor=&limit=` → `{items, next_cursor}`
- `GET …/boms/explode?item_id=&qty=` → `{root, totals}`（見 `explode`）
- `GET …/boms/{id}`（含 `lines`、主件與元件的編號、名稱、單位，以及依身分過濾的動作）
- `POST …/boms`、`PATCH …/boms/{id}`、`POST …/boms/{id}/activate|deactivate|copy`
  （後四者需要 `If-Match-Record`）
- `GET …/daily-report?from=&to=&format=json|xlsx` → 生產日報表（見 `daily_report`；區間最多
  92 天，否則 422 `payload_invalid`；`format=xlsx` 下載試算表）
- `GET …/wip-ledger?from=YYYYMM&to=YYYYMM&work_order_id=&format=json|xlsx` → 在製品明細帳
  （見 `wip_ledger`；只列已結算月份；讀取需要 `cost:read`）

讀取需要 `manufacturing:read`，寫入需要 `manufacturing:write`。模擬版的路徑
`POST /api/v1/manufacturing/boms` 相同：正式模式的 router 先掛（`app.create_app`），所以
正式模式由這裡處理；模擬版的 `bom.create`、`workOrder.*` 命令在正式模式一律 404。
"""

from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Query, Response

from src.core.problem import Problem
from src.modules.erp.common import master, routes
from src.modules.erp.costing import compute, reports
from src.modules.erp.manufacturing import boms, daily_report, explode, wip_ledger
from src.platform import commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import company_read
from src.platform.records import parse_id

MODULE = "manufacturing"
WRITE = "manufacturing:write"

commands.register_production(
    MODULE,
    Command("mfg_bom.create", WRITE, "create", label="新增 BOM"),
    Command("mfg_bom.update", WRITE, "update", label="修改 BOM 草稿"),
    Command("mfg_bom.activate", WRITE, "transition", label="啟用 BOM"),
    Command("mfg_bom.deactivate", WRITE, "transition", label="停用 BOM"),
    Command("mfg_bom.copy", WRITE, "create", label="複製 BOM 成新版本"),
)

router = APIRouter(prefix="/api/v1/manufacturing")
Gate = Depends(commands.available(MODULE))
Read = Depends(company_read("manufacturing:read"))
CostRead = Depends(company_read("cost:read"))


def _add(path: str, method: str, action: str, fn: master.CommandFn, *, versioned: bool) -> None:
    master.add_command(
        router, path, method=method, action=action, module=MODULE, fn=fn, versioned=versioned
    )


@router.get("/boms", dependencies=[Gate])
def list_boms(
    ctx: CommandContext = Read,
    item_id: str | None = None,
    status: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return boms.list_boms(ctx, item_id=item_id, status=status, cursor=cursor, limit=limit)


# 固定路徑排在 `/boms/{rid}` 之前
@router.get("/boms/explode", dependencies=[Gate])
def explode_bom(
    ctx: CommandContext = Read, item_id: str | None = None, qty: str | None = None
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return explode.explode(ctx, item_id, qty)


@router.get("/boms/{rid}", dependencies=[Gate])
def read_bom(rid: str, ctx: CommandContext = Read) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return boms.bom_out(ctx, boms.get_bom(ctx, rid))


_add("/boms", "POST", "mfg_bom.create", boms.create_bom, versioned=False)
_add("/boms/{rid}", "PATCH", "mfg_bom.update", boms.update_bom, versioned=True)
_add("/boms/{rid}/activate", "POST", "mfg_bom.activate", boms.activate_bom, versioned=True)
_add("/boms/{rid}/deactivate", "POST", "mfg_bom.deactivate", boms.deactivate_bom, versioned=True)
_add("/boms/{rid}/copy", "POST", "mfg_bom.copy", boms.copy_bom, versioned=True)


def _report_date(value: str | None) -> date:
    if value is None or value == "":
        raise Problem(422, "query_invalid", "請選擇日期區間")
    return routes.parse_date(value, "query_invalid", "查詢條件不正確")


@router.get("/daily-report", dependencies=[Gate], response_model=None)
def read_daily_report(
    ctx: CommandContext = Read,
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    format: str | None = None,
) -> dict[str, Any] | Response:
    master.require_module(ctx, MODULE)
    kind = reports.report_format(format)
    data = daily_report.report(ctx, _report_date(from_), _report_date(to))
    if kind == "xlsx":
        name = f"生產日報表_{data['from']}_{data['to']}.xlsx"
        return reports.download(daily_report.xlsx(data), "daily-report.xlsx", name)
    return data


def _report_month(value: str | None) -> str:
    if value is None or value == "":
        raise Problem(422, "query_invalid", "請選擇月份區間")
    return compute.parse_month(value)


@router.get("/wip-ledger", dependencies=[Gate], response_model=None)
def read_wip_ledger(
    ctx: CommandContext = CostRead,
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    work_order_id: str | None = None,
    format: str | None = None,
) -> dict[str, Any] | Response:
    master.require_module(ctx, MODULE)
    kind = reports.report_format(format)
    wo = parse_id(work_order_id) if work_order_id else None
    if work_order_id and wo is None:
        raise Problem(422, "query_invalid", "查詢條件不正確")
    data = wip_ledger.ledger(ctx, _report_month(from_), _report_month(to), wo)
    if kind == "xlsx":
        name = f"在製品明細帳_{data['from']}_{data['to']}.xlsx"
        return reports.download(wip_ledger.xlsx(data), "wip-ledger.xlsx", name)
    return data
