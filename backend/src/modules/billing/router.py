"""「方案與帳單」的 HTTP（細部設計 §5.5.5），只在雲端正式模式掛上（自架版 404）。

- `GET /api/v1/billing`（`billing:manage`，只有 owner）
  → `{subscription, plan, plans, usage, seats}`：
  - `subscription`：目前的訂閱（`subscription_out`）；沒有訂閱資料（訂閱未啟用）時 null；
  - `plan`：目前的方案；`plans`：可以選擇的方案（有效、不含試用，依 `sort`）；
  - `usage`：各集合的筆數與上限 `[{collection, label, count, limit}]`；`seats`：`{used, limit}`。
- `POST /api/v1/billing/choose-plan {plan_code, cycle, extra_seats}`（命令 `billing.choose_plan`，
  唯讀時也可以執行）。
"""

from typing import Any

from fastapi import APIRouter, Depends, Request

from src.core.problem import ensure
from src.modules.billing import plans, subscription
from src.modules.billing.entity import SubscriptionRow
from src.platform import limits, limits_counted
from src.platform.context import CommandContext
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    raw_body,
)

router = APIRouter(prefix="/api/v1/billing")


def usage_out(ctx: CommandContext, record_limit: int | None) -> list[dict[str, Any]]:
    company_id = ctx.require_workspace().id
    return [
        {
            "collection": c.name,
            "label": c.label,
            "count": c.count(ctx.db, company_id),
            "limit": record_limit,
        }
        for c in limits_counted.counted_collections()
    ]


def seats_out(ctx: CommandContext, found: limits.Limits) -> dict[str, int | None]:
    return {"used": limits.seats_used(ctx.db, ctx.require_workspace().id), "limit": found.seats}


@router.get("")
def read_billing(
    ctx: CommandContext = Depends(company_read(subscription.MANAGE)),
) -> dict[str, Any]:
    company_id = ctx.require_workspace().id
    found = limits.for_company(ctx)
    row = ctx.db.get(SubscriptionRow, company_id)
    plan = plans.get(ctx.db, row.plan_code) if row is not None else None
    return {
        "subscription": subscription.subscription_out(row) if row is not None else None,
        "plan": plans.plan_out(plan) if plan is not None else None,
        "plans": [plans.plan_out(p) for p in plans.choosable(ctx.db)],
        "usage": usage_out(ctx, found.record_limit),
        "seats": seats_out(ctx, found),
    }


@router.post("/choose-plan")
def choose_plan(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        ensure(
            set(body) == {"plan_code", "cycle", "extra_seats"}, 422, "payload_invalid", "參數不符"
        )
        return subscription.choose_plan(ctx, body["plan_code"], body["cycle"], body["extra_seats"])

    return pipeline.mutate(
        request, raw, action=subscription.CHOOSE_PLAN, handler=handler, module=None
    )
