"""入帳待處理的 HTTP 路由（只在正式模式掛上，模組 `accounting`）。

讀取（`accounting:read`）：
- `GET /api/v1/accounting/posting/pending` → `{items: [{event_id, seq, event_type,
  event_type_label, doc_kind, doc_id, doc_no, occurred_on, code, message, attempts, age_days,
  actions: [{verb, label, to?}]}]}`（入帳失敗的事件，依事件順序）。`actions` 依 `code`：
  `period_locked` → `first_open`（「改記在 12 月」）、`reopen_month`（連到月結頁，需要
  `accounting:reopen`）、`retry`；`account_role_missing`／`account_not_postable`／
  `cost_class_missing`（月底成本傳票找不到直接人工或製造費用科目）→ `chart`（連到科目表）、
  `retry`（`cost_class_missing` 另加 `complete_manually`／`open_draft`）；`event_incomplete` →
  `complete_manually`（已經手動建立草稿時改為
  `open_draft`，連到草稿）；其他（含非預期錯誤 `posting_error`）→ `retry` 加上
  `complete_manually`／`open_draft` 當備案（反向事件與沒有規則的型別沒有手動完成）。
  寫入的動作依目前身分過濾（`routes.may_run`）。
  另有 `notices: [{code, message, actions}]`：補上傳票的背景工作放棄（`backfill_dead`）時一筆，
  動作 `backfill_retry`（「重新補傳票」）。
- `GET …/posting/log?event_id=` → `{items: [{event_id, seq, event_type, event_type_label, status,
  status_label, voucher_id, code, message, detail, attempts, created_at, updated_at}]}`（沒有
  `event_id` 時是最近 200 筆）。

寫入（`accounting:write`）：
- `POST …/posting/retry {event_id, post_to: "original"|"first_open"}`（`posting.retry`）→
  `{result: 傳票 id | null}`；這次仍失敗時回應同一個錯誤碼，訊息與「入帳待處理」相同（命令
  回滾，清單仍是上一次自動處理的結果）；
- `POST …/posting/complete-manually {event_id}`（`posting.complete_manually`）→
  `{result: 草稿傳票 id}`；
- `POST …/posting/backfill-retry {}`（`posting.backfill_retry`「重新補傳票」）：補上傳票的工作
  放棄時再排一次，否則 409 `backfill_not_failed`。
"""

import re
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select

from src.core import clock
from src.core.problem import Problem
from src.modules.erp.accounting.posting import consumer as posting_consumer
from src.modules.erp.accounting.posting import engine, rules
from src.modules.erp.accounting.posting.cost_rules import COST_CLASS_MISSING
from src.modules.erp.accounting.posting.entity import FAILED, STATUS_LABELS, PostingLogRow
from src.modules.erp.accounting.voucher import messages
from src.modules.erp.accounting.voucher.entity import VoucherRow
from src.modules.erp.common import master, routes
from src.platform import commands, permissions
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.events import BusinessEventRow
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    raw_body,
)

MODULE = "accounting"
WRITE = "accounting:write"
RETRY = "posting.retry"
COMPLETE = "posting.complete_manually"
REOPEN_PERMISSION = "accounting:reopen"
CHART_PATH = "/erp/accounting/accounts"
LOG_LIMIT = 200

commands.register_production(
    MODULE,
    Command(RETRY, WRITE, "transition", label="重新入帳"),
    Command(COMPLETE, WRITE, "create", label="手動完成自動傳票"),
)

router = APIRouter(prefix="/api/v1/accounting/posting")
Gate = Depends(commands.available(MODULE))
_EVENT_ID_RE = re.compile(r"[0-9]{1,18}", re.ASCII)


# --- 寫入 -------------------------------------------------------------------------------------


def _event_id(body: dict[str, Any]) -> int:
    value = body.get("event_id")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise Problem(422, "payload_invalid", "請指定要處理的事件")
    return value


def retry(ctx: CommandContext, body: dict[str, Any]) -> str | None:
    if not set(body) <= {"event_id", "post_to"}:
        raise Problem(422, "payload_invalid", "欄位不正確")
    post_to = body.get("post_to", "original")
    if post_to not in engine.POST_TO:
        raise Problem(422, "payload_invalid", "入帳日期的選項不正確")
    outcome = engine.retry(ctx, _event_id(body), post_to)
    if outcome.problem is not None:
        raise outcome.problem
    return str(outcome.voucher_id) if outcome.voucher_id is not None else None


def complete_manually(ctx: CommandContext, body: dict[str, Any]) -> str:
    if not set(body) <= {"event_id"}:
        raise Problem(422, "payload_invalid", "欄位不正確")
    return str(engine.complete_manually(ctx, _event_id(body)))


def _add(path: str, action: str, fn: Any) -> None:
    def endpoint(
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        return pipeline.mutate(request, raw, action=action, handler=fn, module=MODULE)

    router.add_api_route(path, endpoint, methods=["POST"], name=action)


def backfill_retry(ctx: CommandContext, body: dict[str, Any]) -> str:
    if body:
        raise Problem(422, "payload_invalid", "欄位不正確")
    return posting_consumer.retry_backfill(ctx, body)


_add("/retry", RETRY, retry)
_add("/backfill-retry", posting_consumer.RETRY_BACKFILL, backfill_retry)
_add("/complete-manually", COMPLETE, complete_manually)


# --- 讀取 -------------------------------------------------------------------------------------


def _label(event: BusinessEventRow) -> str | None:
    return rules.event_label(event.event_type, reversal=event.reverses_event_id is not None)


def _actions(
    ctx: CommandContext,
    log: PostingLogRow,
    event: BusinessEventRow,
    draft_id: uuid.UUID | None,
) -> list[dict[str, Any]]:
    write = routes.may_run(ctx, RETRY)
    retry_action = {"verb": "retry", "label": "重新入帳"}
    detail = log.detail if isinstance(log.detail, dict) else {}
    out: list[dict[str, Any]] = []
    if log.code == "period_locked":
        period, first = detail.get("period"), detail.get("first_open_period")
        if write:
            target = (
                messages.month_label(first, base_year=int(period[:4]))
                if isinstance(first, str) and isinstance(period, str)
                else "第一個未結帳的月份"
            )
            out.append({"verb": "first_open", "label": f"改記在 {target}"})
        if (
            isinstance(period, str)
            and len(period) == 6
            and permissions.has(ctx.roles, REOPEN_PERMISSION)
        ):
            out.append(
                {
                    "verb": "reopen_month",
                    "label": f"重新開啟 {messages.month_label(period)}",
                    "to": f"/erp/accounting/closing/{period}",
                }
            )
        if write:
            out.append(retry_action)
    elif log.code in ("account_role_missing", "account_not_postable", COST_CLASS_MISSING):
        out.append({"verb": "chart", "label": "前往科目表", "to": CHART_PATH})
        if write:
            out.append(retry_action)
        if log.code == COST_CLASS_MISSING:
            # 範本沒有工費科目時不一定能新增：另給手動完成（工費那組分錄由使用者補上）
            out += _manual(ctx, event, draft_id)
    elif log.code == "event_incomplete":
        out += _manual(ctx, event, draft_id)
    else:
        # 其他原因（往來對象不存在、非預期的錯誤…）：重新入帳不一定會好，另給手動完成當備案
        if write:
            out.append(retry_action)
        out += _manual(ctx, event, draft_id)
    return out


def _manual(
    ctx: CommandContext, event: BusinessEventRow, draft_id: uuid.UUID | None
) -> list[dict[str, Any]]:
    """手動完成（已有草稿時改為打開草稿）；反向事件與沒有規則的型別沒有可手動完成的傳票。"""
    if draft_id is not None:
        return [
            {
                "verb": "open_draft",
                "label": "打開手動完成的草稿",
                "to": f"/erp/accounting/vouchers/{draft_id}",
            }
        ]
    if (
        event.reverses_event_id is None
        and event.event_type in rules.RULES
        and routes.may_run(ctx, COMPLETE)
    ):
        return [{"verb": "complete_manually", "label": "手動完成這張傳票"}]
    return []


def _drafts(ctx: CommandContext, event_ids: list[int]) -> dict[int, uuid.UUID]:
    """事件 id → 手動完成、還沒過帳的草稿傳票。"""
    if not event_ids:
        return {}
    rows = ctx.db.execute(
        select(VoucherRow.source_id, VoucherRow.id)
        .where(
            VoucherRow.company_id == ctx.require_workspace().id,
            VoucherRow.source_kind == engine.SOURCE_KIND,
            VoucherRow.source_id.in_([str(i) for i in event_ids]),  # type: ignore[attr-defined]
            VoucherRow.status == messages.DRAFT,
        )
        .order_by(VoucherRow.seq)  # type: ignore[arg-type]
    ).all()
    return {int(source_id): voucher_id for source_id, voucher_id in rows}


@router.get("/pending", dependencies=[Gate])
def pending(ctx: CommandContext = Depends(company_read("accounting:read"))) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    company_id = ctx.require_workspace().id
    rows = ctx.db.execute(
        select(PostingLogRow, BusinessEventRow)
        .join(BusinessEventRow, BusinessEventRow.id == PostingLogRow.event_id)  # type: ignore[arg-type]
        .where(PostingLogRow.company_id == company_id, PostingLogRow.status == FAILED)
        .where(PostingLogRow.attempts > 0)  # type: ignore[arg-type]
        .order_by(PostingLogRow.seq)  # type: ignore[arg-type]
    ).all()
    drafts = _drafts(ctx, [log.event_id for log, _event in rows])
    items = [
        {
            "event_id": log.event_id,
            "seq": log.seq,
            "event_type": log.event_type,
            "event_type_label": _label(event),
            "doc_kind": event.doc_kind,
            "doc_id": str(event.doc_id) if event.doc_id is not None else None,
            "doc_no": event.doc_no,
            "occurred_on": event.occurred_on.isoformat(),
            "code": log.code,
            "message": log.message,
            "attempts": log.attempts,
            "age_days": engine.age_days(ctx, log),
            "actions": _actions(ctx, log, event, drafts.get(log.event_id)),
        }
        for log, event in rows
    ]
    notices: list[dict[str, Any]] = []
    if posting_consumer.backfill_status(ctx.db, company_id) == posting_consumer.DEAD:
        actions = (
            [{"verb": "backfill_retry", "label": "重新補傳票"}]
            if routes.may_run(ctx, posting_consumer.RETRY_BACKFILL)
            else []
        )
        notices.append(
            {
                "code": "backfill_dead",
                "message": posting_consumer.BACKFILL_DEAD_MESSAGE,
                "actions": actions,
            }
        )
    return {"items": items, "notices": notices}


def _log_out(log: PostingLogRow, event: BusinessEventRow) -> dict[str, Any]:
    return {
        "event_id": log.event_id,
        "seq": log.seq,
        "event_type": log.event_type,
        "event_type_label": _label(event),
        "status": log.status,
        "status_label": STATUS_LABELS[log.status],
        "voucher_id": str(log.voucher_id) if log.voucher_id is not None else None,
        "code": log.code,
        "message": log.message,
        "detail": log.detail,
        "attempts": log.attempts,
        "created_at": clock.iso(log.created_at),
        "updated_at": clock.iso(log.updated_at),
    }


@router.get("/log", dependencies=[Gate])
def posting_log(
    ctx: CommandContext = Depends(company_read("accounting:read")),
    event_id: str | None = None,
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    company_id = ctx.require_workspace().id
    stmt = (
        select(PostingLogRow, BusinessEventRow)
        .join(BusinessEventRow, BusinessEventRow.id == PostingLogRow.event_id)  # type: ignore[arg-type]
        .where(PostingLogRow.company_id == company_id)
    )
    if event_id not in (None, ""):
        if _EVENT_ID_RE.fullmatch(event_id or "") is None:
            raise Problem(422, "query_invalid", "查詢條件不正確")
        stmt = stmt.where(PostingLogRow.event_id == int(event_id or 0))
    stmt = stmt.order_by(PostingLogRow.seq.desc()).limit(LOG_LIMIT)  # type: ignore[attr-defined]
    return {"items": [_log_out(log, event) for log, event in ctx.db.execute(stmt).all()]}
