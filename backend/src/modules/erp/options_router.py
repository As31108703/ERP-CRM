"""選項清單（`GET /api/v1/erp/options`，`company:read`），只在正式模式掛上。

前端的下拉選單與顯示名稱都取自後端自己的定義，不在前端另存對照表：
`{"item_types": [{value, label}], "channel_kinds": [{value, label}]}`。
商品種類的半成品、製成品只有啟用製造模組的公司才列出。
"""

from typing import Any

from fastapi import APIRouter, Depends

from src.modules.erp.inventory import items
from src.modules.erp.sales import channels
from src.platform.context import CommandContext
from src.platform.pipeline import company_read

MANUFACTURING = "manufacturing"

router = APIRouter(prefix="/api/v1/erp")


@router.get("/options")
def read_options(ctx: CommandContext = Depends(company_read("company:read"))) -> dict[str, Any]:
    company = ctx.require_workspace()
    making = MANUFACTURING in company.modules
    return {
        "item_types": [
            {"value": value, "label": label}
            for value, label in items.ITEM_TYPE_LABELS.items()
            if making or value not in items.MANUFACTURING_TYPES
        ],
        "channel_kinds": [
            {"value": value, "label": label} for value, label in channels.KIND_LABELS.items()
        ],
    }
