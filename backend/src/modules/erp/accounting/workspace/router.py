"""記帳士工作畫面的 HTTP 路由，只在正式模式掛上（模組 `accounting`）。

讀取：
- `GET /api/v1/accounting/review?period=YYYYMM`（`accounting:review`）→ `{period, period_label,
  periods: [{value, label}], groups: [{source_group, label, clean_ids, items, warnings}],
  actions: [{verb: "review", label: "整批確認"}]}`（見 `review`）。沒給期間時由後端決定
  （`review.default_period`）；不認得的期間 404 `record_missing`。每張傳票的 `actions` 依身分：
  有警示的 `review`（「確認這張」）、`adjust`（「調整」，連到傳票頁）、`question`（「詢問客戶」）。
- `GET …/questions?status=open`（公司成員都可以呼叫）→ `{items}`（見 `questions.list_out`）；看不到
  詢問的身分（沒有 `expense:write` 也沒有 `accounting:review`）或公司沒有啟用 accounting 時
  `{items: []}`，不回 403。`reply` 動作需要 `question.reply`（`expense:write`）。
- `GET …/reminders`（公司成員都可以呼叫）→ `[{code, label, to?}]`：營業稅截止前 10 天內還沒申報
  （`pending_summary.reminders`）。沒有 `vat:read` 或公司沒有啟用 accounting 時 `[]`，不回 403。
- `GET …/exports/vouchers.csv?from=YYYY-MM-DD&to=YYYY-MM-DD&encoding=utf-8-sig|cp950`
  （`accounting:read`）：傳票明細 CSV（`exports.vouchers_csv`）；`cp950` 時標頭
  `X-Encoding-Replaced` 是換成「？」的字數，字數大於 0 時另有 `X-Encoding-Notice`：給使用者看的
  說明（UTF-8 再以百分比編碼，因為標頭只能放 ASCII；畫面解碼後照登）。
- `GET …/exports/account-balances.xlsx?period_from=YYYYMM&period_to=YYYYMM`（`accounting:read`）：
  科目餘額表 Excel。
查詢條件格式不對時 422 `query_invalid`。

寫入（沒有 `If-Match-Record`）：
- `POST …/review {voucher_ids}`（`voucher.review`，`accounting:review`）→ `{result: 這次實際確認的
  張數（文字，例如 "3"）, warnings}`；
- `POST …/questions {voucher_id, text}` 或 `{owner_kind, owner_id, text}`（`voucher.question`，
  `accounting:review`）→ `{result: 詢問 id}`；
- `POST …/questions/{question_id}/reply {text}`（`question.reply`，`expense:write`）→
  `{result: 回覆 id}`。
"""

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request, Response

from src.core import clock
from src.core.problem import Problem
from src.modules.erp.accounting.closing import month as closing_month
from src.modules.erp.accounting.ledger import common, export
from src.modules.erp.accounting.voucher import periods as gl_periods
from src.modules.erp.accounting.workspace import exports, pending_summary, questions, review
from src.modules.erp.common import master, routes
from src.platform import commands, permissions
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

commands.register_production(
    MODULE,
    Command(review.REVIEW, "accounting:review", "transition", label="確認傳票"),
    Command(questions.ASK, "accounting:review", "create", label="詢問客戶"),
    Command(questions.REPLY, "expense:write", "create", label="回覆記帳士"),
)

router = APIRouter(prefix="/api/v1/accounting")
Gate = Depends(commands.available(MODULE))
Member = Depends(company_read("company:read"))
Raw = Depends(raw_body)
Pipeline = Depends(get_pipeline)
From = Query(None, alias="from")


def _query_invalid() -> Problem:
    return Problem(422, "query_invalid", "查詢條件不正確")


def _has_module(ctx: CommandContext) -> bool:
    return MODULE in ctx.require_workspace().modules


def _today(ctx: CommandContext) -> Any:
    return ctx.now.astimezone(clock.TAIPEI).date()


# --- 傳票確認 ---------------------------------------------------------------------------------


@router.get("/review", dependencies=[Gate])
def read_review(
    period: str | None = None,
    ctx: CommandContext = Depends(company_read("accounting:review")),
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    company_id = ctx.require_workspace().id
    today = _today(ctx)
    if period is None or period == "":
        fallback = gl_periods.first_open_period(ctx.db, company_id)
        period = review.default_period(ctx.db, company_id, fallback)
    elif not closing_month.known_period(ctx.db, company_id, period):
        raise Problem(404, "record_missing", "找不到這個月份")
    groups = review.groups(ctx.db, company_id, period)
    for group in groups:
        for item in group["items"]:
            review.voucher_actions(ctx, item, warned=False)
        for item in group["warnings"]:
            review.voucher_actions(ctx, item, warned=True)
    listed = closing_month.list_periods(ctx.db, company_id, gl_periods.period_of(today))
    choices = [{"value": p["period"], "label": p["period_label"]} for p in listed]
    if period not in {c["value"] for c in choices}:
        choices.insert(0, {"value": period, "label": closing_month.period_label(period)})
    actions = (
        [{"verb": "review", "label": review.BULK_LABEL}]
        if routes.may_run(ctx, review.REVIEW)
        else []
    )
    return {
        "period": period,
        "period_label": closing_month.period_label(period),
        "periods": choices,
        "groups": groups,
        "actions": actions,
    }


def _review(ctx: CommandContext, body: dict[str, Any]) -> str:
    master.require_module(ctx, MODULE)
    return str(review.review(ctx, body))


@router.post("/review", name=review.REVIEW)
def post_review(
    request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> MutationResponse:
    return pipeline.mutate(request, raw, action=review.REVIEW, handler=_review, module=MODULE)


# --- 詢問客戶 ---------------------------------------------------------------------------------


@router.get("/questions", dependencies=[Gate])
def read_questions(status: str | None = None, ctx: CommandContext = Member) -> dict[str, Any]:
    if status not in (None, "", questions.OPEN):
        raise _query_invalid()
    if not _has_module(ctx) or not questions.may_see(ctx):
        return {"items": []}
    return questions.list_out(ctx, status or None)


def _ask(ctx: CommandContext, body: dict[str, Any]) -> str:
    master.require_module(ctx, MODULE)
    return questions.ask(ctx, body)


@router.post("/questions", name=questions.ASK)
def post_question(
    request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> MutationResponse:
    return pipeline.mutate(request, raw, action=questions.ASK, handler=_ask, module=MODULE)


@router.post("/questions/{question_id}/reply", name=questions.REPLY)
def post_reply(
    question_id: str, request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        master.require_module(ctx, MODULE)
        return questions.reply(ctx, question_id, body)

    return pipeline.mutate(request, raw, action=questions.REPLY, handler=handler, module=MODULE)


# --- 首頁提醒 ---------------------------------------------------------------------------------


@router.get("/reminders", dependencies=[Gate])
def read_reminders(ctx: CommandContext = Member) -> list[dict[str, Any]]:
    if not _has_module(ctx) or not permissions.has(ctx.roles, "vat:read"):
        return []
    return pending_summary.reminders(ctx.db, ctx.require_workspace().id, _today(ctx))


# --- 匯出 -------------------------------------------------------------------------------------


def replaced_notice(replaced: int) -> str:
    """Big5 檔案有字被換成「？」時給使用者看的說明。"""
    return (
        f"有 {replaced} 個字 Big5 沒有，檔案裡已換成「？」；需要完整文字請下載 UTF-8 版"
        "（傳票明細 CSV）。"
    )


@router.get("/exports/vouchers.csv", dependencies=[Gate])
def export_vouchers(
    ctx: CommandContext = Depends(company_read("accounting:read")),
    from_: str | None = From,
    to: str | None = None,
    encoding: str | None = None,
) -> Response:
    master.require_module(ctx, MODULE)
    if from_ is None or to is None:
        raise _query_invalid()
    d_from = routes.parse_date(from_, "query_invalid", "查詢條件不正確")
    d_to = routes.parse_date(to, "query_invalid", "查詢條件不正確")
    enc = encoding or exports.UTF8
    if d_from > d_to or enc not in exports.ENCODINGS:
        raise _query_invalid()
    content, replaced = exports.vouchers_csv(ctx.db, ctx.require_workspace().id, d_from, d_to, enc)
    name = f"傳票_{d_from.isoformat()}_{d_to.isoformat()}.csv"
    headers = {
        "Content-Disposition": (
            f"attachment; filename=\"vouchers.csv\"; filename*=UTF-8''{quote(name)}"
        )
    }
    if enc == exports.CP950:
        headers["X-Encoding-Replaced"] = str(replaced)
        if replaced:
            headers["X-Encoding-Notice"] = quote(replaced_notice(replaced))
        media = "text/csv; charset=big5"
    else:
        media = "text/csv; charset=utf-8"
    return Response(content, media_type=media, headers=headers)


@router.get("/exports/account-balances.xlsx", dependencies=[Gate])
def export_account_balances(
    ctx: CommandContext = Depends(company_read("accounting:read")),
    period_from: str | None = None,
    period_to: str | None = None,
) -> Any:
    master.require_module(ctx, MODULE)
    company_id = ctx.require_workspace().id
    if not common.valid_period(period_from) or not common.valid_period(period_to):
        raise _query_invalid()
    assert period_from is not None and period_to is not None
    cal = common.Calendar(ctx.db, company_id)
    if cal.key(period_from) > cal.key(period_to):
        raise _query_invalid()
    out = exports.account_balances(ctx.db, company_id, period_from, period_to)
    return export.respond(ctx, "account-balances", out, export.XLSX)
