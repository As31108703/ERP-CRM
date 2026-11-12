"""銀行對帳的 HTTP（`/api/v1/accounting/…`，只在正式模式掛上，模組 `accounting`）。讀取與寫入
都要 `recon:write`（唯一的對帳權限）。

讀取：
- `GET /bank-statements[?bank_account_id=]` → `{items: [{id, bank_account_id, bank_account_name,
  period_from, period_to, opening_balance, closing_balance, line_count, unmatched_count,
  imported_at}]}`（新的在前）；
- `GET /bank-statements/{id}` → `{statement, columns: [{key, label, numeric}], lines: [line]}`；
  `line` = `{id, txn_date, amount, balance, summary, memo, counterparty_account, status,
  status_label, suggestions: [{id, kind, confidence, confidence_label, label, reason}],
  matched: {kind, id, doc_no} | null, note, actions: [{verb, label, to?, hint?}], cells}`；
- `GET /bank-lines?status=unmatched[&bank_account_id=]` → `{items: [line]}`；
- `GET /bank-accounts/{id}/reconciliation?period=YYYYMM`（見 `reconciliation`）。

明細的動作（只在 `unmatched` 的明細上，依方向與權限）：存入是 `receipt`（`cash_receipt.create`）、
`interest_income`、`platform_payout`（有通路帳號而且 Task 16 登記了處理方式）、`ignore`；支出是
`payment`（`cash_payment.create`，另要看得到供應商）、`expense`（`expense.create`）、`bank_fee`、
`vat_payment`、`transfer`（公司還有另一個未封存的銀行帳戶）、`ignore`。被單據草稿占用的明細
只有 `{verb: "open_draft", label: "開啟草稿", to}`，也沒有建議。

已處理或已忽略的明細：可以取消時（`bank_resolve.unresolve_action`，權限
`bank_statement.unresolve_line`）只有 `{verb: "unresolve", label: "取消處理", hint}`。
對帳單明細另帶 `actions`：還有沒對上的明細時 `{verb: "rematch", label: "重新比對", hint}`。
建議帶 `preselected`（同一份對帳單裡沒有更早的明細指到同樣的對象時為 true，前端只預設勾選它）。

寫入（沒有 `If-Match-Record`）：`POST /bank-statements/{id}/confirm-matches {suggestion_ids}`、
`POST /bank-statements/{id}/rematch {}`、`POST /bank-lines/{id}/resolve {action, …}`、
`POST /bank-lines/{id}/ignore {reason}`、`POST /bank-lines/{id}/unresolve {reason}`。
"""

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from loguru import logger
from sqlalchemy import func, select

from src.core import clock
from src.core.problem import Problem
from src.modules.erp.accounting.arap import common as arap_common
from src.modules.erp.accounting.coa.entity import AccBankAccountRow
from src.modules.erp.accounting.recon import (
    bank_import,
    bank_match,
    bank_resolve,
    links,
    reconciliation,
)
from src.modules.erp.accounting.recon.entity import (
    IGNORED,
    MATCHED,
    UNMATCHED,
    BankLineRow,
    BankStatementRow,
    BankSuggestionRow,
)
from src.modules.erp.common import master, routes
from src.modules.erp.sales.channel_entity import ChannelAccountRow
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
from src.platform.pipeline import run_system as pipeline_run_system

MODULE = "accounting"
PERMISSION = bank_import.PERMISSION
CONFIRM = "bank_statement.confirm_matches"
RESOLVE = "bank_statement.resolve_line"
IGNORE = "bank_statement.ignore_line"
REMATCH = "bank_statement.rematch"
UNRESOLVE = "bank_statement.unresolve_line"
# 確認建議過時、命令退回之後，以系統身分重算那份對帳單的建議（沒有 HTTP 路由）
REFRESH = "bank_statement.refresh_suggestions"
REMATCH_LABEL = "重新比對"
REMATCH_HINT = "重新找一次能對上的帳款與單據（例如剛補登了收款單、付款單，或帳款在別處沖掉之後）"

commands.register_production(
    MODULE,
    Command(CONFIRM, PERMISSION, "transition", label="確認對帳建議"),
    Command(RESOLVE, PERMISSION, "transition", label="處理銀行明細"),
    Command(IGNORE, PERMISSION, "transition", label="忽略銀行明細"),
    Command(REMATCH, PERMISSION, "transition", label="重新比對銀行明細"),
    Command(UNRESOLVE, PERMISSION, "transition", label="取消處理銀行明細"),
    Command(REFRESH, PERMISSION, "transition", label="重算銀行對帳建議", allow_system=True),
)

STATUS_LABELS: dict[str, str] = {UNMATCHED: "還沒對上", MATCHED: "已對上", IGNORED: "已忽略"}
RESERVED_LABEL = "已開單據草稿，等確認"
OPEN_DRAFT_LABEL = "開啟草稿"
COLUMNS = (
    "txn_date",
    "summary",
    "memo",
    "counterparty_account",
    "deposit",
    "withdrawal",
    "balance",
)
NUMERIC = frozenset({"deposit", "withdrawal", "balance"})

router = APIRouter(prefix="/api/v1/accounting")
Gate = Depends(commands.available(MODULE))
Read = Depends(company_read(PERMISSION))


def _ready(ctx: CommandContext) -> uuid.UUID:
    master.require_module(ctx, MODULE)
    return ctx.require_workspace().id


def _query_invalid() -> Problem:
    return Problem(422, "query_invalid", "查詢條件不正確")


def _uuid(value: str | None) -> uuid.UUID | None:
    if value in (None, ""):
        return None
    try:
        return uuid.UUID(str(value))
    except ValueError:
        raise _query_invalid() from None


# --- 輸出 -------------------------------------------------------------------------------------


def _bank_names(ctx: CommandContext, company_id: uuid.UUID) -> dict[uuid.UUID, str]:
    rows = ctx.db.execute(
        select(AccBankAccountRow.id, AccBankAccountRow.display_name).where(
            AccBankAccountRow.company_id == company_id
        )
    ).all()
    return {i: name for i, name in rows}


def _statement_rows(
    ctx: CommandContext, company_id: uuid.UUID, statements: list[BankStatementRow]
) -> list[dict[str, Any]]:
    names = _bank_names(ctx, company_id)
    ids = [s.id for s in statements]
    counts: dict[uuid.UUID, int] = {}
    if ids:
        counts = {
            sid: int(n)
            for sid, n in ctx.db.execute(
                select(BankLineRow.statement_id, func.count())
                .where(
                    BankLineRow.company_id == company_id,
                    BankLineRow.statement_id.in_(ids),  # type: ignore[attr-defined]
                    BankLineRow.status == UNMATCHED,
                )
                .group_by(BankLineRow.statement_id)
            ).all()
        }
    return [
        {
            "id": str(s.id),
            "bank_account_id": str(s.bank_account_id),
            "bank_account_name": names.get(s.bank_account_id, ""),
            "period_from": s.period_from.isoformat(),
            "period_to": s.period_to.isoformat(),
            "opening_balance": s.opening_balance,
            "closing_balance": s.closing_balance,
            "line_count": s.line_count,
            "unmatched_count": counts.get(s.id, 0),
            "imported_at": clock.iso(s.imported_at),
        }
        for s in statements
    ]


def _columns() -> list[dict[str, Any]]:
    labels = {f.key: f.label for f in bank_import.FIELDS}
    labels["txn_date"] = labels["date"]
    out = [{"key": k, "label": labels[k], "numeric": k in NUMERIC} for k in COLUMNS]
    out.append({"key": "status_label", "label": "狀態", "numeric": False})
    return out


class _LineContext:
    """一批明細輸出時共用的查詢（建議、占用的草稿、可用的動作）。"""

    def __init__(self, ctx: CommandContext, company_id: uuid.UUID, lines: list[BankLineRow]):
        self.ctx = ctx
        ids = [line.id for line in lines]
        self.reserved = links.reserved_by(ctx.db, company_id, ids)
        self.suggestions: dict[uuid.UUID, list[BankSuggestionRow]] = {}
        if ids:
            stmt = (
                select(BankSuggestionRow)
                .where(
                    BankSuggestionRow.company_id == company_id,
                    BankSuggestionRow.line_id.in_(ids),  # type: ignore[attr-defined]
                )
                .order_by(BankSuggestionRow.rule_order, BankSuggestionRow.created_at)  # type: ignore[arg-type]
            )
            for s in ctx.db.execute(stmt).scalars():
                self.suggestions.setdefault(s.line_id, []).append(s)
        banks = ctx.db.execute(
            select(func.count())
            .select_from(AccBankAccountRow)
            .where(
                AccBankAccountRow.company_id == company_id,
                AccBankAccountRow.archived_at.is_(None),  # type: ignore[union-attr]
            )
        ).scalar_one()
        self.other_banks = int(banks) > 1
        self.channels = bank_resolve.has_resolver("platform_payout") and bool(
            ctx.db.execute(
                select(func.count())
                .select_from(ChannelAccountRow)
                .where(
                    ChannelAccountRow.company_id == company_id,
                    ChannelAccountRow.archived_at.is_(None),  # type: ignore[union-attr]
                )
            ).scalar_one()
        )
        self.may = {
            "receipt": routes.may_run(ctx, "cash_receipt.create"),
            "payment": routes.may_run(ctx, "cash_payment.create")
            and arap_common.sees_suppliers(ctx),
            "expense": routes.may_run(ctx, "expense.create"),
            "resolve": routes.may_run(ctx, RESOLVE),
            "ignore": routes.may_run(ctx, IGNORE),
            "unresolve": routes.may_run(ctx, UNRESOLVE),
        }
        rows = [s for group in self.suggestions.values() for s in group]
        order = {line.id: line.line_no for line in lines}
        self.preselected = bank_match.preselected(rows, order)

    def actions(self, line: BankLineRow) -> list[dict[str, Any]]:
        if line.status != UNMATCHED:
            if not self.may["unresolve"]:
                return []
            undo = bank_resolve.unresolve_action(self.ctx.db, line)
            return [undo] if undo is not None else []
        found = self.reserved.get(line.id)
        if found is not None:
            return [{"verb": "open_draft", "label": OPEN_DRAFT_LABEL, "to": found.to}]
        may = self.may
        if line.amount > 0:
            verbs = [
                ("receipt", may["receipt"]),
                ("interest_income", may["resolve"]),
                ("platform_payout", may["resolve"] and self.channels),
                ("ignore", may["ignore"]),
            ]
        else:
            verbs = [
                ("payment", may["payment"]),
                ("expense", may["expense"]),
                ("bank_fee", may["resolve"]),
                ("vat_payment", may["resolve"]),
                ("transfer", may["resolve"] and self.other_banks),
                ("ignore", may["ignore"]),
            ]
        out: list[dict[str, Any]] = []
        for verb, allowed in verbs:
            if not allowed:
                continue
            action: dict[str, Any] = {"verb": verb, "label": bank_resolve.ACTION_LABELS[verb]}
            hint = bank_resolve.ACTION_HINTS.get(verb)
            if hint is not None:
                action["hint"] = hint
            out.append(action)
        return out

    def suggestions_of(self, line: BankLineRow) -> list[dict[str, Any]]:
        if line.status != UNMATCHED or line.id in self.reserved:
            return []
        return [
            {
                "id": str(s.id),
                "kind": s.kind,
                "confidence": s.confidence,
                "confidence_label": bank_match.CONFIDENCE_LABELS[s.confidence],
                "label": s.label,
                "reason": s.reason,
                # 預設勾選：同一份對帳單裡沒有更早的明細指到同樣的帳款或單據
                "preselected": s.id in self.preselected,
            }
            for s in self.suggestions.get(line.id, [])
        ]

    def line(self, line: BankLineRow) -> dict[str, Any]:
        reserved = line.status == UNMATCHED and line.id in self.reserved
        status_label = RESERVED_LABEL if reserved else STATUS_LABELS[line.status]
        matched = (
            {"kind": line.matched_kind, "id": str(line.matched_id), "doc_no": line.matched_doc_no}
            if line.status == MATCHED and line.matched_id is not None
            else None
        )
        cells: dict[str, Any] = {
            "txn_date": line.txn_date.isoformat(),
            "summary": line.summary,
            "memo": line.memo,
            "counterparty_account": line.counterparty_account,
            "deposit": line.amount if line.amount > 0 else None,
            "withdrawal": -line.amount if line.amount < 0 else None,
            "balance": line.balance,
            "status_label": status_label,
        }
        return {
            "id": str(line.id),
            "statement_id": str(line.statement_id),
            "bank_account_id": str(line.bank_account_id),
            "txn_date": line.txn_date.isoformat(),
            "amount": line.amount,
            "balance": line.balance,
            "summary": line.summary,
            "memo": line.memo,
            "counterparty_account": line.counterparty_account,
            "status": line.status,
            "status_label": status_label,
            "suggestions": self.suggestions_of(line),
            "matched": matched,
            "note": line.note,
            "actions": self.actions(line),
            "cells": cells,
        }


def lines_out(
    ctx: CommandContext, company_id: uuid.UUID, lines: list[BankLineRow]
) -> list[dict[str, Any]]:
    view = _LineContext(ctx, company_id, lines)
    return [view.line(line) for line in lines]


# --- 讀取 -------------------------------------------------------------------------------------


@router.get("/bank-statements", dependencies=[Gate])
def list_statements(
    bank_account_id: str | None = None, ctx: CommandContext = Read
) -> dict[str, Any]:
    company_id = _ready(ctx)
    stmt = select(BankStatementRow).where(BankStatementRow.company_id == company_id)
    if (bank_id := _uuid(bank_account_id)) is not None:
        stmt = stmt.where(BankStatementRow.bank_account_id == bank_id)
    stmt = stmt.order_by(BankStatementRow.period_to.desc(), BankStatementRow.seq.desc())  # type: ignore[attr-defined, union-attr]
    statements = list(ctx.db.execute(stmt).scalars())
    return {"items": _statement_rows(ctx, company_id, statements)}


@router.get("/bank-statements/{statement_id}", dependencies=[Gate])
def read_statement(statement_id: str, ctx: CommandContext = Read) -> dict[str, Any]:
    company_id = _ready(ctx)
    statement = bank_resolve.load_statement(ctx, statement_id)
    lines = list(
        ctx.db.execute(
            select(BankLineRow)
            .where(BankLineRow.company_id == company_id, BankLineRow.statement_id == statement.id)
            .order_by(BankLineRow.line_no)  # type: ignore[arg-type]
        ).scalars()
    )
    [head] = _statement_rows(ctx, company_id, [statement])
    actions: list[dict[str, Any]] = []
    if head["unmatched_count"] and routes.may_run(ctx, REMATCH):
        actions.append({"verb": "rematch", "label": REMATCH_LABEL, "hint": REMATCH_HINT})
    return {
        "statement": head,
        "columns": _columns(),
        "lines": lines_out(ctx, company_id, lines),
        "actions": actions,
    }


@router.get("/bank-lines", dependencies=[Gate])
def list_lines(
    status: str | None = None, bank_account_id: str | None = None, ctx: CommandContext = Read
) -> dict[str, Any]:
    company_id = _ready(ctx)
    stmt = select(BankLineRow).where(BankLineRow.company_id == company_id)
    if status not in (None, ""):
        if status not in STATUS_LABELS:
            raise _query_invalid()
        stmt = stmt.where(BankLineRow.status == status)
    if (bank_id := _uuid(bank_account_id)) is not None:
        stmt = stmt.where(BankLineRow.bank_account_id == bank_id)
    stmt = stmt.order_by(BankLineRow.txn_date, BankLineRow.seq)  # type: ignore[arg-type]
    lines = list(ctx.db.execute(stmt).scalars())
    return {"items": lines_out(ctx, company_id, lines)}


@router.get("/bank-accounts/{bank_account_id}/reconciliation", dependencies=[Gate])
def read_reconciliation(
    bank_account_id: str, period: str | None = None, ctx: CommandContext = Read
) -> dict[str, Any]:
    company_id = _ready(ctx)
    bank_id = _uuid(bank_account_id)
    if bank_id is None or period is None:
        raise _query_invalid()
    try:
        reconciliation.month_end(period)
    except ValueError:
        raise _query_invalid() from None
    return reconciliation.reconciliation_out(ctx.db, company_id, bank_id, period)


# --- 寫入 -------------------------------------------------------------------------------------


def _add(path: str, action: str, fn: Any) -> None:
    def endpoint(
        item_id: str,
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
            master.require_module(ctx, MODULE)
            return fn(ctx, item_id, body)

        try:
            return pipeline.mutate(request, raw, action=action, handler=handler, module=MODULE)
        except Problem as exc:
            # 命令交易已經退回、連線已經放開：這時才重算過時的建議
            _refresh_after_stale(request, exc)
            raise

    router.add_api_route(path, endpoint, methods=["POST"], name=action)


def _refresh_after_stale(request: Request, exc: Problem) -> None:
    """確認建議過時（`bank_resolve.stale_target` 有對帳單）時，以系統命令 `REFRESH` 重算那份
    對帳單的建議：走一般的系統命令管線（鎖公司列，和其他寫入排隊），所以不會和同時進行的
    確認互相蓋掉。重算失敗只記日誌（不含使用者資料），使用者照樣拿到原本的 409。"""
    target = bank_resolve.stale_target(exc)
    if target is None:
        return
    company_id, statement_id = target

    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        return bank_resolve.rematch(ctx, body["statement_id"], {})

    try:
        pipeline_run_system(
            request.app.state.engine,
            request.app.state.settings,
            company_id=company_id,
            action=REFRESH,
            handler=handler,
            payload={"statement_id": str(statement_id)},
            key=f"bank-refresh:{statement_id}:{uuid.uuid4().hex}",
        )
    except Exception as err:  # noqa: BLE001 — 重算只是方便，失敗不能蓋掉原本的 409
        logger.warning(
            "重算過時的銀行對帳建議失敗：statement={} error={}", statement_id, type(err).__name__
        )


_add("/bank-statements/{item_id}/confirm-matches", CONFIRM, bank_resolve.confirm_matches)
_add("/bank-statements/{item_id}/rematch", REMATCH, bank_resolve.rematch)
_add("/bank-lines/{item_id}/resolve", RESOLVE, bank_resolve.resolve_line)
_add("/bank-lines/{item_id}/ignore", IGNORE, bank_resolve.ignore_line)
_add("/bank-lines/{item_id}/unresolve", UNRESOLVE, bank_resolve.unresolve_line)
