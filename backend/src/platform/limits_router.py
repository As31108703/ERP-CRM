"""`GET /api/v1/limits`：公司目前的限制，給畫面的唯讀橫幅與用量提醒（preflight R-42）。

任何成員都能讀（`company:read`），兩種部署都在正式模式掛上：雲端版的說明由 `billing` 登記，
自架版由授權（Task 15）登記（`limits.register_describer`）。

回應 `{write_allowed, read_only_reason, message, days_left, plan_name, warnings, seats}`：
- `warnings`：筆數達上限 80% 以上的集合 `[{collection, label, count, limit}]`（沒有上限時空清單）；
- `seats`：`{used, limit}`（`limit` 為 null 表示不限）。
"""

from typing import Any

from fastapi import APIRouter, Depends

from src.platform import limits, limits_counted
from src.platform.context import CommandContext
from src.platform.pipeline import READ_PERMISSION, company_read

# 用量達上限的這個比例（百分比）以上就提醒
WARN_PERCENT = 80

router = APIRouter(prefix="/api/v1/limits")


def warnings(ctx: CommandContext, record_limit: int | None) -> list[dict[str, Any]]:
    if record_limit is None:
        return []
    company_id = ctx.require_workspace().id
    out = []
    for counted in limits_counted.counted_collections():
        count = counted.count(ctx.db, company_id)
        if count * 100 >= record_limit * WARN_PERCENT:
            out.append(
                {
                    "collection": counted.name,
                    "label": counted.label,
                    "count": count,
                    "limit": record_limit,
                }
            )
    return out


@router.get("")
def read_limits(ctx: CommandContext = Depends(company_read(READ_PERMISSION))) -> dict[str, Any]:
    company_id = ctx.require_workspace().id
    found = limits.for_company(ctx)
    described = limits.describe(ctx.db, ctx.settings, company_id, ctx.now, found)
    return {
        "write_allowed": found.write_allowed,
        "read_only_reason": found.read_only_reason,
        "message": described.message,
        "days_left": described.days_left,
        "plan_name": described.plan_name,
        "warnings": warnings(ctx, found.record_limit),
        "seats": {"used": limits.seats_used(ctx.db, company_id), "limit": found.seats},
    }
