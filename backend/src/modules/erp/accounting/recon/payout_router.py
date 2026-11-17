"""平台撥款對帳的 HTTP（`/api/v1/accounting/…`，只在正式模式掛上，模組 `accounting`）。讀取與
寫入都要 `recon:write`（唯一的對帳權限）。匯入這個模組時一併完成比對規則 20、平台撥款的處理
方式與月結第 4、5 步的登記。

讀取：
- `GET /payouts[?channel_account_id=&status=]` → `{items: [{id, channel_account_id, channel_name,
  kind, kind_label, statement_key, period_from, period_to, payout_date, net_amount, status,
  status_label}]}`（期間新的在前；`status` 見 `payouts.STATUS_LABELS`，`/erp/options` 的
  `payout_statuses`）；
- `GET /payouts/{id}` → `{statement, tabs: [{key, label, count}], columns: [{key, label, numeric}],
  lines: [{line_seq, channel_order_no, line_kind, gross, fees: [{fee_kind, label, amount, raw_name,
  warnings}], net, match, open_item_id, diff, explanation, resolution_options: [{value, label}],
  resolution, cells}], totals: [{key, label, amount}], clearing: {label, balance, explanation} |
  null, superseded_by: {id} | null, warnings: [{code, label}], next_action, secondary_actions}`。
  入帳後的列是確認當時的比對結果（`acc_payout_match.lines`）。

寫入（沒有 `If-Match-Record`）：
- `POST /payouts/statements`（`payout.ingest`，body 是 `PayoutStatementIn` 的 JSON）→
  `{result: <撥款資料 id>}`；
- `POST /payouts/{id}/confirm {resolutions: [{line_seq, as}]}`（`payout.confirm`）；
- `POST /payouts/{id}/redo {}`（`payout.redo`）；
- `POST /channel-settlements {channel_account_id, yyyymm}`（`channel_settlement.request_monthly`）。
"""

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select

from src.core.problem import Problem
from src.modules.erp.accounting.recon import (
    bank_import,
    channel_settlement,
    fees,
    payout_close,  # noqa: F401  （月結第 4、5 步）
    payout_match,
    payouts,
)
from src.modules.erp.accounting.recon.entity import PayoutStatementRow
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

MODULE = "accounting"
PERMISSION = bank_import.PERMISSION
INGEST = "payout.ingest"
CONFIRM = "payout.confirm"
REDO = "payout.redo"
REQUEST_MONTHLY = "channel_settlement.request_monthly"

commands.register_production(
    MODULE,
    Command(INGEST, PERMISSION, "create", label="寫入撥款資料", allow_system=True),
    Command(CONFIRM, PERMISSION, "transition", label="確認撥款入帳"),
    Command(REDO, PERMISSION, "transition", label="重做撥款入帳"),
    Command(REQUEST_MONTHLY, PERMISSION, "create", label="產生上月彙總發票請求"),
)

COLUMNS: tuple[tuple[str, str, bool], ...] = (
    ("channel_order_no", "平台訂單編號", False),
    ("line_kind_label", "種類", False),
    ("gross", "訂單金額", True),
    ("fee_total", "扣款合計", True),
    ("net", "撥款淨額", True),
    ("diff", "差額", True),
)
NO_KEY_LABEL = "這份報表沒有撥款編號"
REDO_PENDING_LABEL = "舊版已入帳：按「重做撥款入帳」後才會重新比對這一版"
SETTLEMENT_OUTDATED_LABEL = "這個月的彙總發票請求是依舊版撥款資料產生的，金額可能需要更正"
SETTLEMENT_FROM_SHIPMENTS_LABEL = (
    "這個月的彙總發票請求是依出貨資料產生的，與這份撥款資料的金額不同，可能需要更正"
)

router = APIRouter(prefix="/api/v1/accounting")
Gate = Depends(commands.available(MODULE))
Read = Depends(company_read(PERMISSION))


def _ready(ctx: CommandContext) -> uuid.UUID:
    master.require_module(ctx, MODULE)
    return ctx.require_workspace().id


def _query_invalid() -> Problem:
    return Problem(422, "query_invalid", "查詢條件不正確")


def _channel_names(
    ctx: CommandContext, company_id: uuid.UUID
) -> dict[uuid.UUID, ChannelAccountRow]:
    rows = ctx.db.execute(
        select(ChannelAccountRow).where(ChannelAccountRow.company_id == company_id)
    ).scalars()
    return {r.id: r for r in rows}


def _heads(
    ctx: CommandContext, company_id: uuid.UUID, rows: list[PayoutStatementRow]
) -> list[dict[str, Any]]:
    channels = _channel_names(ctx, company_id)
    states = payouts.states(ctx.db, company_id, rows)
    out = []
    for row in rows:
        status, _newer = states[row.id]
        channel = channels.get(row.channel_account_id)
        out.append(
            {
                "id": str(row.id),
                "channel_account_id": str(row.channel_account_id),
                "channel_name": channel.display_name if channel is not None else "",
                "kind": row.kind,
                "kind_label": payouts.KIND_LABELS[row.kind],
                "statement_key": row.statement_key,
                "version": row.version,
                "period_from": row.period_from.isoformat(),
                "period_to": row.period_to.isoformat(),
                "payout_date": row.payout_date.isoformat() if row.payout_date else None,
                "net_amount": row.net_amount,
                "status": status,
                "status_label": payouts.STATUS_LABELS[status],
            }
        )
    return out


@router.get("/payouts", dependencies=[Gate])
def list_payouts(
    channel_account_id: str | None = None, status: str | None = None, ctx: CommandContext = Read
) -> dict[str, Any]:
    company_id = _ready(ctx)
    stmt = select(PayoutStatementRow).where(PayoutStatementRow.company_id == company_id)
    if channel_account_id not in (None, ""):
        try:
            stmt = stmt.where(
                PayoutStatementRow.channel_account_id == uuid.UUID(str(channel_account_id))
            )
        except ValueError:
            raise _query_invalid() from None
    if status not in (None, "") and status not in payouts.STATUS_LABELS:
        raise _query_invalid()
    stmt = stmt.order_by(
        PayoutStatementRow.period_to.desc(),  # type: ignore[attr-defined]
        PayoutStatementRow.seq.desc(),  # type: ignore[union-attr]
    )
    rows = list(ctx.db.execute(stmt).scalars())
    items = _heads(ctx, company_id, rows)
    if status not in (None, ""):
        items = [i for i in items if i["status"] == status]
    return {"items": items}


def _fee_out(fee: dict[str, Any], name: str | None) -> dict[str, Any]:
    other = fee["fee_kind"] == fees.OTHER
    return {
        "fee_kind": fee["fee_kind"],
        "label": fees.FEE_LABELS[fee["fee_kind"]],
        "amount": int(fee["amount"]),
        "raw_name": name if other else None,
        "warnings": (
            [{"code": fees.OTHER_WARNING, "label": fees.OTHER_WARNING_LABEL}] if other else []
        ),
    }


@router.get("/payouts/{statement_id}", dependencies=[Gate])
def read_payout(statement_id: str, ctx: CommandContext = Read) -> dict[str, Any]:
    company_id = _ready(ctx)
    row = payouts.load(ctx.db, company_id, statement_id)
    versions = payouts.chain(ctx.db, company_id, row)
    [head] = _heads(ctx, company_id, [row])
    lines = payouts.lines_of(ctx.db, company_id, row.id)
    match = payouts.active_match(ctx.db, company_id, row.id)
    # 舊版還在入帳中：這一版的即時比對看不到被舊版沖掉的應收，結果不準，先不讓人選處理方式
    pending = payout_match.redo_pending(ctx.db, company_id, versions, row)
    stored: dict[int, dict[str, Any]] = {}
    if match is not None:
        stored = {int(entry["line_seq"]): entry for entry in match.lines}
        results: dict[int, payout_match.LineResult] = {}
    else:
        results = {
            r.line.line_seq: r for r in payout_match.match_lines(ctx.db, company_id, row, lines)
        }
    out_lines: list[dict[str, Any]] = []
    for line in lines:
        name = fees.raw_name(line.detail)
        fee_total = sum(int(f["amount"]) for f in line.fees)
        if match is not None:
            entry = stored.get(line.line_seq, {})
            kind = entry.get("match", payout_match.EXACT)
            item_id = entry.get("open_item_id")
            diff = int(entry.get("diff", 0))
            explanation = entry.get("explanation", "")
            resolution = entry.get("resolution")
            if resolution:
                explanation += f"（已選：{payout_match.RESOLUTION_LABELS[resolution]}）"
            options: list[str] = []
        else:
            r = results[line.line_seq]
            kind, diff, explanation, options, resolution = (
                r.match,
                r.diff,
                r.explanation,
                [] if pending else r.options,
                None,
            )
            item_id = str(r.open_item_id) if r.open_item_id is not None else None
        out_lines.append(
            {
                "line_seq": line.line_seq,
                "channel_order_no": line.channel_order_no,
                "line_kind": line.line_kind,
                "gross": line.gross,
                "fees": [_fee_out(f, name) for f in line.fees],
                "net": line.net,
                "match": kind,
                "open_item_id": item_id,
                "diff": diff,
                "explanation": explanation,
                "resolution_options": [
                    {"value": o, "label": payout_match.RESOLUTION_LABELS[o]} for o in options
                ],
                "resolution": resolution,
                "cells": {
                    "channel_order_no": line.channel_order_no,
                    "line_kind_label": payouts.LINE_KIND_LABELS[line.line_kind],
                    "gross": line.gross,
                    "fee_total": fee_total,
                    "net": line.net,
                    "diff": diff or None,
                },
            }
        )
    counts = {key: 0 for key in payout_match.TABS}
    for item in out_lines:
        counts[item["match"]] += 1
    by_kind: dict[str, int] = {}
    for line in lines:
        for fee in line.fees:
            by_kind[fee["fee_kind"]] = by_kind.get(fee["fee_kind"], 0) + int(fee["amount"])
    totals = [
        {
            "key": "gross",
            "label": "訂單金額合計",
            "amount": sum(line.gross for line in lines if line.line_kind == "order"),
        },
        *[
            {"key": f"fee_{k}", "label": fees.FEE_LABELS[k], "amount": by_kind[k]}
            for k in fees.FEE_LABELS
            if by_kind.get(k)
        ],
        {"key": "net", "label": "撥款淨額", "amount": row.net_amount},
    ]
    refunds = sum(line.gross for line in lines if line.line_kind == "refund")
    if refunds:
        totals.insert(1, {"key": "refund", "label": "退款合計", "amount": refunds})
    warnings: list[dict[str, str]] = []
    if pending:
        warnings.append({"code": "redo_pending", "label": REDO_PENDING_LABEL})
    older = {v.id for v in versions if v.version < row.version}
    stale = (
        channel_settlement.outdated(ctx.db, row, lines, older)
        if row.kind == "monthly_settlement"
        else None
    )
    if stale is not None:
        label = (
            SETTLEMENT_FROM_SHIPMENTS_LABEL if stale == "shipments" else SETTLEMENT_OUTDATED_LABEL
        )
        warnings.append({"code": "settlement_outdated", "label": label})
    if payouts.no_key(row):
        warnings.append({"code": "no_statement_key", "label": NO_KEY_LABEL})
    if routes.may_run(ctx, REDO):
        blocked = payout_match.redo_blocked(ctx.db, company_id, versions)
        if blocked is not None:
            warnings.append({"code": "redo_period_locked", "label": blocked})
    for seq in row.mismatched_lines:
        warnings.append(
            {
                "code": "line_mismatch",
                "label": f"第 {seq} 列的訂單金額減扣款不等於撥款淨額，請確認平台報表",
            }
        )
    total_net = sum(line.net for line in lines)
    if total_net != row.net_amount:
        warnings.append(
            {
                "code": "net_mismatch",
                "label": (
                    f"各列的撥款淨額合計 {total_net:,} 元和報表的淨額 {row.net_amount:,} 元不同"
                ),
            }
        )
    channel = ctx.db.get(
        ChannelAccountRow, {"company_id": company_id, "id": row.channel_account_id}
    )
    clearing = None
    if channel is not None:
        account = fees.find_clearing(ctx.db, company_id, channel.id)
        clearing = {
            "label": account.name if account is not None else fees.clearing_name(channel),
            "balance": fees.balance(ctx.db, company_id, account.id) if account is not None else 0,
            "explanation": fees.CLEARING_EXPLANATION,
        }
    _status, newer = payouts.states(ctx.db, company_id, [row])[row.id]
    next_action, secondary = payout_match.actions(
        ctx.db,
        company_id,
        versions,
        row,
        may_confirm=routes.may_run(ctx, CONFIRM),
        may_redo=routes.may_run(ctx, REDO),
    )
    return {
        "statement": head,
        "tabs": [
            {"key": key, "label": label, "count": counts[key]}
            for key, label in payout_match.TABS.items()
        ],
        "columns": [{"key": k, "label": label, "numeric": n} for k, label, n in COLUMNS],
        "lines": out_lines,
        "totals": totals,
        "clearing": clearing,
        "superseded_by": {"id": str(newer)} if newer is not None else None,
        "warnings": warnings,
        "next_action": next_action,
        "secondary_actions": secondary,
    }


# --- 寫入 -------------------------------------------------------------------------------------


def ingest(ctx: CommandContext, body: dict[str, Any]) -> str:
    result = payouts.ingest_payout_statement(ctx, payouts.parse(body))
    return str(result.statement_id)


@router.post("/payouts/statements")
def post_statement(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        master.require_module(ctx, MODULE)
        return ingest(ctx, body)

    return pipeline.mutate(request, raw, action=INGEST, handler=handler, module=MODULE)


@router.post("/channel-settlements")
def post_channel_settlement(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        master.require_module(ctx, MODULE)
        return channel_settlement.request_monthly(ctx, body)

    return pipeline.mutate(request, raw, action=REQUEST_MONTHLY, handler=handler, module=MODULE)


def _add(verb: str, action: str, fn: Any) -> None:
    def endpoint(
        item_id: str,
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
            master.require_module(ctx, MODULE)
            return fn(ctx, item_id, body)

        return pipeline.mutate(request, raw, action=action, handler=handler, module=MODULE)

    router.add_api_route(f"/payouts/{{item_id}}/{verb}", endpoint, methods=["POST"], name=action)


_add("confirm", CONFIRM, payout_match.confirm)
_add("redo", REDO, payout_match.redo)
