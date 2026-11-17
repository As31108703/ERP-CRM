"""月結的 HTTP 路由，只在正式模式掛上（模組 `accounting`）。

讀取（`accounting:read`）：
- `GET /api/v1/accounting/closing` → `[{period, period_label, status, status_label, locked_at,
  locked_by_label}]`（陣列，新的月份在前；`locked_at` 是 ISO 8601 UTC）；
- `GET …/closing/{yyyymm}` → 上面的欄位加上 `steps`（WorkflowStep：`StepView` 加
  `status_label`、`reasons: [{text, link}]`、`fix: {label, to} | null`、`ack: {label,
  acknowledged, allowed} | null`）、`ready`、`actions: [{verb: "lock"|"reopen", label, hint?}]`。
  不認得的月份（格式不對或在開帳月之前）404 `record_missing`。`ack.allowed` = 可以執行
  `period.ack`（`accounting:close`）且月份還沒結帳；`lock` 需要 `accounting:close` 且月份未結帳，
  還不能結帳時帶 `hint`；`reopen` 需要 `accounting:reopen` 且是最近一個已結帳的月份。

寫入（沒有 `If-Match-Record`）：
- `POST …/closing/{yyyymm}/ack {step}`（`period.ack`，`accounting:close`）；
- `POST …/closing/{yyyymm}/lock {acknowledge_drafts}`（`period.lock`，`accounting:close`）；
- `POST …/closing/{yyyymm}/reopen {reason, acknowledge}`（`period.reopen`，`accounting:reopen`）。
回應 `{result: yyyymm}`。
"""

from typing import Any

from fastapi import APIRouter, Depends, Request

from src.core import clock
from src.core.problem import Problem
from src.modules.erp.accounting.closing import month
from src.modules.erp.accounting.voucher import periods
from src.modules.erp.common import master, routes
from src.platform import commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    raw_body,
)

MODULE = "accounting"
LOCK = "period.lock"
REOPEN = "period.reopen"
ACK = "period.ack"

commands.register_production(
    MODULE,
    Command(LOCK, "accounting:close", "transition", label="月結結帳"),
    Command(REOPEN, "accounting:reopen", "transition", label="重新開啟月份"),
    Command(ACK, "accounting:close", "update", label="勾選日後處理"),
)

router = APIRouter(prefix="/api/v1/accounting/closing")
Gate = Depends(commands.available(MODULE))


def _invalid(message: str = "欄位不正確") -> Problem:
    return Problem(422, "payload_invalid", message)


# --- 命令 -------------------------------------------------------------------------------------


def ack(ctx: CommandContext, body: dict[str, Any], yyyymm: str) -> str:
    step = body.get("step")
    if set(body) != {"step"} or not isinstance(step, str) or not step:
        raise _invalid("請指定要勾選「日後處理」的步驟")
    month.acknowledge(ctx, yyyymm, step=step)
    return yyyymm


def lock(ctx: CommandContext, body: dict[str, Any], yyyymm: str) -> str:
    if not set(body) <= {"acknowledge_drafts"}:
        raise _invalid()
    drafts = body.get("acknowledge_drafts", False)
    if not isinstance(drafts, bool):
        raise _invalid("acknowledge_drafts 必須是 true 或 false")
    month.lock(ctx, yyyymm, acknowledge_drafts=drafts)
    return yyyymm


def reopen(ctx: CommandContext, body: dict[str, Any], yyyymm: str) -> str:
    if not set(body) <= {"reason", "acknowledge"}:
        raise _invalid()
    acknowledge = body.get("acknowledge", False)
    if not isinstance(acknowledge, bool):
        raise _invalid("acknowledge 必須是 true 或 false")
    month.reopen(ctx, yyyymm, reason=body.get("reason"), acknowledge=acknowledge)
    return yyyymm


def _add(verb: str, action: str, fn: Any) -> None:
    def endpoint(
        yyyymm: str,
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
            master.require_module(ctx, MODULE)
            return fn(ctx, body, yyyymm)

        return pipeline.mutate(request, raw, action=action, handler=handler, module=MODULE)

    router.add_api_route(f"/{{yyyymm}}/{verb}", endpoint, methods=["POST"], name=action)


_add("ack", ACK, ack)
_add("lock", LOCK, lock)
_add("reopen", REOPEN, reopen)


# --- 讀取 -------------------------------------------------------------------------------------


@router.get("", dependencies=[Gate])
def list_closing(
    ctx: CommandContext = Depends(company_read("accounting:read")),
) -> list[dict[str, Any]]:
    master.require_module(ctx, MODULE)
    today = periods.period_of(clock.utcnow().astimezone(clock.TAIPEI).date())
    return month.list_periods(ctx.db, ctx.require_workspace().id, today)


def _actions(
    ctx: CommandContext, data: dict[str, Any], views: list[month.StepView]
) -> list[dict[str, Any]]:
    company_id = ctx.require_workspace().id
    period = data["period"]
    out: list[dict[str, Any]] = []
    if not views:
        return out  # 決算調整期由年結處理
    if data["status"] == periods.OPEN and routes.may_run(ctx, LOCK):
        action: dict[str, Any] = {"verb": "lock", "label": month.LOCK_LABEL}
        hint = month.lock_hint(views)
        if hint is not None:
            action["hint"] = hint
        out.append(action)
    if (
        data["status"] == periods.LOCKED
        and routes.may_run(ctx, REOPEN)
        and month.latest_locked(ctx.db, company_id) == period
    ):
        out.append({"verb": "reopen", "label": month.REOPEN_LABEL})
    return out


@router.get("/{yyyymm}", dependencies=[Gate])
def read_month(
    yyyymm: str, ctx: CommandContext = Depends(company_read("accounting:read"))
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    data = month.month_out(ctx.db, ctx.require_workspace().id, yyyymm)
    views: list[month.StepView] = data.pop("views")
    may_ack = data["status"] == periods.OPEN and routes.may_run(ctx, ACK)
    steps = []
    for view in views:
        out = view.out()
        if out["ack"] is not None:
            out["ack"] = {**out["ack"], "allowed": may_ack}
        steps.append(out)
    data["steps"] = steps
    data["actions"] = _actions(ctx, data, views)
    return data
