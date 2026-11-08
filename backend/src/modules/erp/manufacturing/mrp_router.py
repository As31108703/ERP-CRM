"""物料需求規劃的 HTTP（子專案 2 §5.9），只在正式模式掛上（模組 `manufacturing`）。

- `POST /api/v1/manufacturing/mrp/runs`（`mrp.run`，body `{}`）→ 命令結果是 run id
- `GET /api/v1/manufacturing/mrp/runs/latest`（`manufacturing:read`）→ `{run: null}` 或
  `{run: {id, run_at, run_by_name, stale, lines: [{id, kind, kind_label, item_id, code, name,
  unit, qty, due_date, release_date, late, supplier_id, supplier_name, reason,
  drafts: [{kind, doc_no}], converted: {kind, id, doc_no} | null}]}}`
- `POST /api/v1/manufacturing/mrp/runs/{id}/convert`（`mrp.convert`，`{line_ids}`）→ 命令結果是
  第一張建立的單據 id；錯誤見 `mrp_convert`

寫入需要 `manufacturing:write`。
"""

from typing import Any

from fastapi import APIRouter, Depends

from src.modules.erp.common import master
from src.modules.erp.manufacturing import mrp_convert
from src.platform import audit, commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import company_read

MODULE = "manufacturing"
WRITE = "manufacturing:write"

commands.register_production(
    MODULE,
    Command("mrp.run", WRITE, "create", label="執行物料需求規劃"),
    Command("mrp.convert", WRITE, "create", label="MRP 建議轉單"),
)
audit.register_target("mrp", "物料需求規劃")

router = APIRouter(prefix="/api/v1/manufacturing")
Gate = Depends(commands.available(MODULE))
Read = Depends(company_read("manufacturing:read"))


@router.get("/mrp/runs/latest", dependencies=[Gate])
def read_latest(ctx: CommandContext = Read) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return mrp_convert.latest(ctx)


master.add_command(
    router,
    "/mrp/runs",
    method="POST",
    action="mrp.run",
    module=MODULE,
    fn=mrp_convert.run,
    versioned=False,
)
master.add_command(
    router,
    "/mrp/runs/{rid}/convert",
    method="POST",
    action="mrp.convert",
    module=MODULE,
    fn=mrp_convert.convert,
    versioned=False,
)
