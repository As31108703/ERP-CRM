"""成本欄位的可見性（子專案 2 §5.14）：沒有 `cost:read` 的人，後端回應直接不帶成本、毛利、
存貨金額與最近進價欄位（不只是前端隱藏）。"""

from typing import Any

from src.platform import permissions
from src.platform.context import CommandContext

COST_PERMISSION = "cost:read"


def can_see_cost(ctx: CommandContext) -> bool:
    return permissions.has(ctx.roles, COST_PERMISSION)


def without_cost(ctx: CommandContext, data: dict[str, Any], *keys: str) -> dict[str, Any]:
    """沒有 `cost:read` 時去掉 `keys` 這些欄位（回傳新的 dict）；有權限時原樣回傳。"""
    if can_see_cost(ctx):
        return data
    return {k: v for k, v in data.items() if k not in keys}
