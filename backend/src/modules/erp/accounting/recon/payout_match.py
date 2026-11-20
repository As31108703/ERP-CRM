"""撥款資料的比對、入帳與重做（子專案 3 §5.10），以及銀行明細的平台撥款（§5.11 第 2 類）。

**比對**（`match_lines`，每次依資料即時計算；確認後的結果存在 `acc_payout_match.lines`）：
- 訂單列：以（通路帳號, `channel_order_no`）找應收未沖的借方項目（`party_kind = "channel"`）。
  未沖金額合計等於訂單金額、而且這一列 `gross − Σ fees = net` → `exact`；不同 → `amount_diff`
  （差額確認時依 `resolutions` 記 `sales_allowance` 或 `platform_fee`）；找不到 → `missing`
  （「找不到這張訂單的應收：可能訂單還沒匯入或還沒出貨」，確認時記 `other_income`）。
- 退款列：先找銷貨退回產生的貸方項目（沖它）；沒有時找原應收（不沖，退款金額依選擇記銷貨折讓
  或平台費用）；都沒有 → `missing`。
- 平台調整列（沒有訂單編號）：訂單金額為 0、扣款就解釋了整列 → `exact`（扣款依種類入帳）；
  否則 `missing`，確認時選怎麼記。
- `amount_diff`、`missing` 的列一定有 `options`（`resolution_options`）。

**確認**（`payout.confirm {resolutions: [{line_seq, as}]}`）：只能確認最新版本、還沒入帳的撥款
資料；舊版已入帳時 409 `payout_redo_required`；各列 `net` 合計不等於 `net_amount` 時 409
`payout_mismatched`；需要選擇的列沒有選 409 `payout_unresolved`。產生一張撥款傳票
（`source_kind = "acc_payout_statement"`）：貸 `ar`（各訂單應收，依原項目的科目合併成一列並逐筆
沖帳）、退款借 `ar`、費用依 `fees.FEE_ROLES` 入帳（含稅的拆出 `input_vat`，寫
`acc_fee_input_pending`）、差額記選擇的角色、借該通路的待撥款細項（淨額）。有 `other` 費用時
傳票帶提醒 `platform_fee_other`。月結對帳單另建通路結算單據與發票請求（`channel_settlement`）。

**重做**（`payout.redo {}`）：同一份撥款資料有已入帳的舊版本時，取消它的沖帳、沖回它的傳票
（月份已結帳時記在第一個未結帳的月份）、刪除它的手續費進項待對應；再以最新版本入帳（沿用舊版
選過、仍然適用的處理方式；還有要選的列時留給使用者確認）。

**銀行明細**：比對規則 20（`bank_match.register_rule`）——摘要或備註含某份撥款資料（最新版本）的
`statement_key` → `platform_payout` 建議（金額等於撥款淨額時 `exact`，否則 `possible`）；確認建議
或 `resolve_line {action: "platform_payout", channel_account_id}`：借銀行、貸該通路待撥款。
"""

import re
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from sqlalchemy import delete, func, select
from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem
from src.modules.erp.accounting import settings as acc_settings
from src.modules.erp.accounting.arap import common as arap_common
from src.modules.erp.accounting.coa import roles as coa_roles
from src.modules.erp.accounting.coa.service import RoleAccounts
from src.modules.erp.accounting.ledger import common as ledger_common
from src.modules.erp.accounting.recon import (
    bank_match,
    bank_resolve,
    channel_settlement,
    fees,
    links,
    payouts,
)
from src.modules.erp.accounting.recon.entity import (
    MATCHED,
    BankLineRow,
    BankSuggestionRow,
    FeeInputPendingRow,
    PayoutBankClearRow,
    PayoutLineRow,
    PayoutMatchRow,
    PayoutStatementRow,
)
from src.modules.erp.accounting.vat import periods as vat_periods
from src.modules.erp.accounting.voucher import corrections, messages, open_items
from src.modules.erp.accounting.voucher import periods as gl_periods
from src.modules.erp.accounting.voucher import service as voucher_service
from src.modules.erp.accounting.voucher.entity import OpenItemRow
from src.modules.erp.accounting.voucher.messages import yuan
from src.modules.erp.accounting.voucher.service import LineIn, VoucherIn
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.platform.context import CommandContext

SOURCE_KIND = "acc_payout_statement"
EXACT = "exact"
AMOUNT_DIFF = "amount_diff"
MISSING = "missing"
TABS: dict[str, str] = {EXACT: "完全相符", AMOUNT_DIFF: "金額不同", MISSING: "找不到訂單"}
# 處理方式 → 系統角色（值本身就是角色）與白話
RESOLUTION_LABELS: dict[str, str] = {
    "sales_allowance": "算銷貨折讓",
    "platform_fee": "算平台費用",
    "other_income": "先記其他收入",
}
for _role in RESOLUTION_LABELS:
    assert _role in coa_roles.ROLES, f"處理方式 {_role} 不是系統角色"
MISSING_TEXT = "找不到這張訂單的應收：可能訂單還沒匯入或還沒出貨"
CONFIRM_LABEL = "確認撥款入帳"
REDO_LABEL = "重做撥款入帳"
REDO_HINT = "會把舊版的入帳沖回，再用新版入帳；新版還有要選怎麼處理的列時，請在新版選好再確認"


# --- 比對 -------------------------------------------------------------------------------------


@dataclass
class LineResult:
    line: PayoutLineRow
    match: str
    explanation: str
    # 要沖的未沖項目與金額；`item_dc` 是這些項目的方向（訂單是借方應收、退款是貸方項目）
    allocations: list[tuple[uuid.UUID, int]] = field(default_factory=list)
    item_dc: str | None = None
    # 只供參考的項目（退款對到原應收但不沖）
    reference_item: uuid.UUID | None = None
    # 記到處理方式角色的金額（正數借、負數貸）
    role_amount: int = 0
    options: list[str] = field(default_factory=list)

    @property
    def fee_total(self) -> int:
        return sum(int(f["amount"]) for f in self.line.fees)

    @property
    def settle(self) -> int:
        return sum(a for _, a in self.allocations)

    @property
    def open_item_id(self) -> uuid.UUID | None:
        return self.allocations[0][0] if self.allocations else self.reference_item

    @property
    def diff(self) -> int:
        return self.role_amount if self.match == AMOUNT_DIFF else 0


def _gap_text(gap: int) -> str:
    if not gap:
        return ""
    return f"這一列的訂單金額減扣款和撥款淨額差 {yuan(abs(gap))} 元（平台報表可能有四捨五入差）；"


def _candidates(
    db: Session, company_id: uuid.UUID, channel_id: uuid.UUID, nos: set[str]
) -> dict[tuple[str, str], list[OpenItemRow]]:
    if not nos:
        return {}
    stmt = (
        select(OpenItemRow)
        .where(
            OpenItemRow.company_id == company_id,
            OpenItemRow.side == open_items.RECEIVABLE,
            OpenItemRow.party_kind == "channel",
            OpenItemRow.party_id == channel_id,
            OpenItemRow.status == open_items.OPEN,
            OpenItemRow.amount > OpenItemRow.settled_amount,
            OpenItemRow.channel_order_no.in_(sorted(nos)),  # type: ignore[union-attr]
        )
        .order_by(OpenItemRow.doc_date, OpenItemRow.created_at, OpenItemRow.id)
    )
    out: dict[tuple[str, str], list[OpenItemRow]] = {}
    for item in db.execute(stmt).scalars():
        out.setdefault((item.channel_order_no or "", item.dc), []).append(item)
    return out


def match_lines(
    db: Session, company_id: uuid.UUID, statement: PayoutStatementRow, lines: list[PayoutLineRow]
) -> list[LineResult]:
    nos = {line.channel_order_no for line in lines if line.channel_order_no}
    found = _candidates(db, company_id, statement.channel_account_id, nos)  # type: ignore[arg-type]
    remaining = {i.id: i.open_amount for group in found.values() for i in group}
    out: list[LineResult] = []
    for line in lines:
        fee_total = sum(int(f["amount"]) for f in line.fees)
        gap = line.gross - fee_total - line.net
        no = line.channel_order_no
        if line.line_kind in ("order", "refund") and no:
            dc = "debit" if line.line_kind == "order" else "credit"
            items = [i for i in found.get((no, dc), []) if remaining[i.id] > 0]
            if items:
                allocations = [(i.id, remaining[i.id]) for i in items]
                for i in items:
                    remaining[i.id] = 0
                settle = sum(a for _, a in allocations)
                signed = settle if dc == "debit" else -settle
                role = signed - fee_total - line.net
                result = LineResult(
                    line, EXACT, "", allocations=allocations, item_dc=dc, role_amount=role
                )
                if role == 0:
                    result.explanation = (
                        f"對到訂單 {no} 出貨時記的應收 {yuan(settle)} 元，金額相同"
                        if dc == "debit"
                        else f"對到訂單 {no} 退貨時記的退款 {yuan(settle)} 元，金額相同"
                    )
                else:
                    result.match = AMOUNT_DIFF
                    what = "出貨時記的應收" if dc == "debit" else "退貨時記的退款"
                    if role > 0:
                        result.explanation = (
                            f"{_gap_text(gap)}平台撥的比{what}少 {yuan(role)} 元"
                            "（例如平台分攤了折價券）：請選這個差額怎麼記"
                        )
                        result.options = ["sales_allowance", "platform_fee"]
                    else:
                        result.explanation = (
                            f"{_gap_text(gap)}平台撥的比{what}多 {yuan(-role)} 元："
                            "請選這個差額怎麼記"
                        )
                        result.options = ["other_income", "platform_fee"]
                out.append(result)
                continue
            role = -fee_total - line.net
            if line.line_kind == "refund":
                originals = found.get((no, "debit"), [])
                if originals:
                    out.append(
                        LineResult(
                            line,
                            AMOUNT_DIFF,
                            f"{_gap_text(gap)}這筆退款 {yuan(-line.gross)} 元沒有對到銷貨退回單，"
                            f"訂單 {no} 的應收還沒收完：請選這筆退款怎麼記",
                            reference_item=originals[0].id,
                            role_amount=role,
                            options=["sales_allowance", "platform_fee"],
                        )
                    )
                else:
                    out.append(
                        LineResult(
                            line,
                            MISSING,
                            "找不到這張訂單的退貨或應收：可能退貨還沒登錄，或訂單還沒匯入",
                            role_amount=role,
                            options=["sales_allowance", "other_income"],
                        )
                    )
                continue
            out.append(
                LineResult(line, MISSING, MISSING_TEXT, role_amount=role, options=["other_income"])
            )
            continue
        role = -fee_total - line.net
        if role == 0:
            out.append(LineResult(line, EXACT, "平台的調整項目：扣款與補貼依種類入帳"))
        else:
            out.append(
                LineResult(
                    line,
                    MISSING,
                    f"{_gap_text(gap)}平台的調整金額 {yuan(-role)} 元沒有對應的訂單："
                    "請選這筆要怎麼記",
                    role_amount=role,
                    options=["other_income", "platform_fee", "sales_allowance"],
                )
            )
    return out


# --- 確認入帳 ---------------------------------------------------------------------------------


def invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


def _resolutions(raw: object) -> dict[int, str]:
    if raw is None:
        return {}
    if not isinstance(raw, list):
        raise invalid("resolutions 要是陣列")
    out: dict[int, str] = {}
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"line_seq", "as"}:
            raise invalid("每個處理方式要有 line_seq 與 as")
        seq, value = item["line_seq"], item["as"]
        if isinstance(seq, bool) or not isinstance(seq, int) or not isinstance(value, str):
            raise invalid("處理方式的格式不正確")
        if seq in out:
            raise invalid(f"第 {seq} 列只能選一個處理方式")
        if value not in RESOLUTION_LABELS:
            raise invalid(f"第 {seq} 列的處理方式不認得")
        out[seq] = value
    return out


def _seqs(seqs: list[int]) -> str:
    return "、".join(str(s) for s in seqs[:10]) + ("…" if len(seqs) > 10 else "")


@dataclass
class _Plan:
    statement: PayoutStatementRow
    channel: ChannelAccountRow
    lines: list[PayoutLineRow]
    results: list[LineResult]
    chosen: dict[int, str]


def _plan(ctx: CommandContext, statement: PayoutStatementRow, chosen: dict[int, str]) -> _Plan:
    """入帳前的所有檢查（還沒寫入任何東西）；項目依 id 排序加列鎖後重新比對。"""
    company_id = statement.company_id
    channel = payouts.channel_of(ctx.db, company_id, statement.channel_account_id)
    lines = payouts.lines_of(ctx.db, company_id, statement.id)
    total = sum(line.net for line in lines)
    if total != statement.net_amount:
        raise Problem(
            409,
            "payout_mismatched",
            f"各列的撥款淨額合計 {yuan(total)} 元，和報表的淨額 {yuan(statement.net_amount)} 元"
            "不同；請確認平台報表後重新寫入撥款資料",
        )
    results = match_lines(ctx.db, company_id, statement, lines)
    ids = [i for r in results for i, _ in r.allocations]
    if ids:
        open_items.lock_items(ctx.db, company_id, ids)
        results = match_lines(ctx.db, company_id, statement, lines)
    by_seq = {r.line.line_seq: r for r in results}
    for seq, value in sorted(chosen.items()):
        result = by_seq.get(seq)
        if result is None:
            raise invalid(f"第 {seq} 列不在這份撥款資料裡")
        if not result.options:
            raise invalid(f"第 {seq} 列不用選處理方式")
        if value not in result.options:
            raise invalid(f"第 {seq} 列不能選「{RESOLUTION_LABELS[value]}」")
    unresolved = [r.line.line_seq for r in results if r.options and r.line.line_seq not in chosen]
    if unresolved:
        raise Problem(
            409,
            "payout_unresolved",
            f"還有 {len(unresolved)} 列要先選怎麼處理（第 {_seqs(unresolved)} 列），選好再確認入帳",
            detail={"line_seqs": unresolved},
        )
    return _Plan(statement, channel, lines, results, chosen)


def _summary(plan: _Plan, when: date, clearing_name: str) -> str:
    st = plan.statement
    orders = [r.line for r in plan.results if r.line.line_kind == "order"]
    refunds = [r.line for r in plan.results if r.line.line_kind == "refund"]
    by_kind: dict[str, int] = {}
    for line in plan.lines:
        for fee in line.fees:
            by_kind[fee["fee_kind"]] = by_kind.get(fee["fee_kind"], 0) + int(fee["amount"])
    charged = [
        f"{fees.FEE_LABELS[k]} {yuan(by_kind[k])} 元"
        for k in fees.FEE_LABELS
        if by_kind.get(k, 0) > 0
    ]
    given = [
        f"{fees.FEE_LABELS[k]} {yuan(-by_kind[k])} 元"
        for k in fees.FEE_LABELS
        if by_kind.get(k, 0) < 0
    ]
    text = (
        f"{plan.channel.display_name} {when.month}/{when.day} {payouts.KIND_LABELS[st.kind]} "
        f"{len(orders)} 筆訂單：訂單金額 {yuan(sum(o.gross for o in orders))} 元，"
    )
    if refunds:
        text += f"退款 {yuan(-sum(r.gross for r in refunds))} 元，"
    if charged:
        text += "扣" + "、".join(charged) + "，"
    if given:
        text += "平台補貼" + "、".join(given) + "，"
    text += f"淨額 {yuan(st.net_amount)} 元放在『{clearing_name}』，等錢進銀行後沖掉。"
    if len(text) > voucher_service.SUMMARY_MAX:
        text = text[: voucher_service.SUMMARY_MAX - 1] + "…"
    return text


def _write(ctx: CommandContext, plan: _Plan) -> PayoutMatchRow:
    st, channel = plan.statement, plan.channel
    company_id = st.company_id
    when = st.payout_date or st.period_to
    roles = RoleAccounts(ctx.db, company_id)
    party = {"party_kind": "channel", "party_id": channel.id}
    memo = f"{channel.display_name} {payouts.KIND_LABELS[st.kind]} {st.statement_key}"[
        : voucher_service.MEMO_MAX
    ]
    items: dict[uuid.UUID, OpenItemRow] = {}
    alloc_ids = [i for r in plan.results for i, _ in r.allocations]
    if alloc_ids:
        items = open_items.lock_items(ctx.db, company_id, alloc_ids)
    # 應收：依原項目的科目與方向合併（訂單貸、退款借）
    settle: dict[tuple[uuid.UUID, str], int] = {}
    for r in plan.results:
        for item_id, amount in r.allocations:
            key = (items[item_id].account_id, r.item_dc or "debit")
            settle[key] = settle.get(key, 0) + amount
    entries: list[LineIn] = []
    for (account_id, dc), amount in sorted(settle.items(), key=lambda e: (str(e[0][0]), e[0][1])):
        line = fees.signed_line(account_id, -amount if dc == "debit" else amount, memo, **party)
        if line is not None:
            entries.append(line)
    # 差額與找不到訂單的列：依選擇的角色合計
    by_role: dict[str, int] = {}
    for r in plan.results:
        if r.role_amount:
            role = plan.chosen[r.line.line_seq]
            by_role[role] = by_role.get(role, 0) + r.role_amount
    for role, amount in sorted(by_role.items()):
        line = fees.signed_line(roles.get(role), amount, memo)
        if line is not None:
            entries.append(line)
    fee_rows: list[dict[str, Any]] = []
    other = False
    for line_row in plan.lines:
        name = fees.raw_name(line_row.detail)
        for fee in line_row.fees:
            if fee["fee_kind"] == fees.OTHER:
                other = True
            fee_rows.append({**fee, "raw_name": name if fee["fee_kind"] == fees.OTHER else None})
    totals = fees.fee_lines(roles, fee_rows, memo)
    entries += totals.lines
    voucher_id: uuid.UUID | None = None
    if entries or st.net_amount:
        clearing = fees.clearing_account(ctx, channel)
        line = fees.signed_line(clearing.id, st.net_amount, memo)
        if line is not None:
            entries.append(line)
        voucher_id = voucher_service.create_and_post(
            ctx,
            VoucherIn(
                voucher_date=when,
                summary=_summary(plan, when, clearing.name),
                lines=entries,
                kind=messages.AUTO,
                source_kind=SOURCE_KIND,
                source_id=str(st.id),
                source_seq=corrections.next_seq(ctx.db, company_id, SOURCE_KIND, str(st.id)),
                warnings=[fees.OTHER_WARNING] if other else [],
            ),
        )
        _settle(ctx, plan, voucher_id, items, when)
        if totals.tax:
            cycle = acc_settings.get(ctx.db, company_id).vat_cycle
            fee_period = vat_periods.default_period(ctx.db, company_id, when, cycle)
            ctx.db.add(
                FeeInputPendingRow(
                    company_id=company_id,
                    id=uuid.uuid4(),
                    voucher_id=voucher_id,
                    channel_account_id=channel.id,
                    vat_period=fee_period,
                    net=totals.net,
                    tax=totals.tax,
                    created_at=ctx.now,
                )
            )
            ctx.db.flush()
            # 平台的發票可能已經先匯入：在同一個交易重新比對（Task 18 I3）
            fees.pending_added(ctx, channel, fee_period)
    match = PayoutMatchRow(
        company_id=company_id,
        id=uuid.uuid4(),
        statement_id=st.id,
        voucher_id=voucher_id,
        resolutions=[{"line_seq": s, "as": v} for s, v in sorted(plan.chosen.items())],
        lines=[_snapshot(r, plan.chosen.get(r.line.line_seq)) for r in plan.results],
        confirmed_by=ctx.account.id if ctx.account is not None else None,
        confirmed_at=ctx.now,
    )
    ctx.db.add(match)
    ctx.db.flush()
    if st.kind == "monthly_settlement":
        channel_settlement.from_statement(ctx, st, channel, plan.lines)
    return match


def _settle(
    ctx: CommandContext,
    plan: _Plan,
    voucher_id: uuid.UUID,
    items: dict[uuid.UUID, OpenItemRow],
    when: date,
) -> None:
    """撥款傳票應收那幾列產生的項目，與各訂單（退款）的項目逐筆沖帳。"""
    company_id = plan.statement.company_id
    created: dict[tuple[uuid.UUID, str], uuid.UUID] = {}
    for line in voucher_service.lines_of(ctx.db, company_id, voucher_id):
        if line.open_item_id is None or line.party_kind != "channel":
            continue
        created.setdefault(
            (line.account_id, "credit" if line.credit else "debit"), line.open_item_id
        )
    for r in plan.results:
        for item_id, amount in r.allocations:
            item = items[item_id]
            # 訂單（借方應收）由傳票的貸方項目沖；退款（貸方項目）由借方項目沖
            mine_dc = "credit" if item.dc == "debit" else "debit"
            mine = created.get((item.account_id, mine_dc))
            if mine is None:
                raise Problem(
                    409,
                    "account_role_missing",
                    "應收帳款所在的科目已經不逐筆記錄未沖項目（科目角色被移走了），"
                    "請記帳士確認科目設定後再試",
                )
            debit, credit = (item_id, mine) if item.dc == "debit" else (mine, item_id)
            open_items.match(
                ctx,
                debit,
                credit,
                amount,
                source_kind=SOURCE_KIND,
                source_id=str(plan.statement.id),
                matched_on=when,
            )


def _snapshot(r: LineResult, resolution: str | None) -> dict[str, Any]:
    return {
        "line_seq": r.line.line_seq,
        "match": r.match,
        "open_item_ids": [str(i) for i, _ in r.allocations],
        "open_item_id": str(r.open_item_id) if r.open_item_id is not None else None,
        "diff": r.diff,
        "role_amount": r.role_amount,
        "explanation": r.explanation,
        "resolution": resolution,
    }


def _locked_chain(ctx: CommandContext, statement_id: str) -> tuple[PayoutStatementRow, list]:
    company_id = ctx.require_workspace().id
    statement = payouts.load(ctx.db, company_id, statement_id)
    versions = payouts.chain(ctx.db, company_id, statement, lock=True)
    return statement, versions


def confirm(ctx: CommandContext, statement_id: str, body: dict[str, Any]) -> str:
    if not set(body) <= {"resolutions"}:
        raise invalid("參數不符：請送出各列的處理方式（resolutions）")
    chosen = _resolutions(body.get("resolutions"))
    statement, versions = _locked_chain(ctx, statement_id)
    company_id = statement.company_id
    if versions[-1].id != statement.id:
        raise Problem(
            409,
            "payout_superseded",
            "這份撥款資料已經有新版本，請到新版本確認入帳",
            detail={"superseded_by": str(versions[-1].id)},
        )
    if payouts.active_match(ctx.db, company_id, statement.id) is not None:
        raise Problem(409, "payout_confirmed", "這份撥款資料已經入帳了")
    if any(payouts.active_match(ctx.db, company_id, v.id) for v in versions[:-1]):
        raise Problem(
            409,
            "payout_redo_required",
            f"舊版已經入帳：請按「{REDO_LABEL}」，系統會沖回舊版再用這一版入帳",
        )
    _write(ctx, _plan(ctx, statement, chosen))
    return str(statement.id)


def _undo_items(
    ctx: CommandContext, statement: PayoutStatementRow, match: PayoutMatchRow
) -> set[uuid.UUID]:
    """取消入帳會動到的未沖項目（傳票建立的項目、每筆沖帳的兩邊與它們的沖回對象）。"""
    if match.voucher_id is None:
        return set()
    company_id = statement.company_id
    ids = {i.id for i in arap_common.voucher_items(ctx.db, company_id, match.voucher_id)}
    for m in arap_common.active_matches(ctx.db, company_id, SOURCE_KIND, statement.id):
        ids |= {m.debit_item_id, m.credit_item_id}
    return ids | open_items.reversal_counterparts(ctx, company_id, ids)


def _undo(ctx: CommandContext, statement: PayoutStatementRow, match: PayoutMatchRow) -> None:
    """取消一份已入帳的撥款資料：取消沖帳、沖回傳票、刪除手續費進項待對應。項目已經由呼叫端
    （`redo`）一次依 id 排序加鎖。"""
    company_id = statement.company_id
    source_id = str(statement.id)
    reversal_id: uuid.UUID | None = None
    if match.voucher_id is not None:
        matches = arap_common.active_matches(ctx.db, company_id, SOURCE_KIND, statement.id)
        for m in matches:
            open_items.unmatch(ctx, m.id)  # type: ignore[arg-type]
        reversal_id = corrections.reverse(
            ctx,
            match.voucher_id,
            reason=f"重做撥款入帳：{statement.statement_key} 有新版本"[: messages.REASON_MAX],
            source_kind=SOURCE_KIND,
            source_id=source_id,
        )
        ctx.db.execute(
            delete(FeeInputPendingRow).where(
                FeeInputPendingRow.company_id == company_id,  # type: ignore[arg-type]
                FeeInputPendingRow.voucher_id == match.voucher_id,  # type: ignore[arg-type]
            )
        )
    match.reversed_at = ctx.now
    match.reversal_voucher_id = reversal_id
    ctx.db.add(match)
    ctx.db.flush()


def redo(ctx: CommandContext, statement_id: str, body: dict[str, Any]) -> str:
    if body:
        raise invalid("參數不符")
    statement, versions = _locked_chain(ctx, statement_id)
    company_id = statement.company_id
    newest = versions[-1]
    old = [
        (v, m)
        for v in versions[:-1]
        if (m := payouts.active_match(ctx.db, company_id, v.id)) is not None
    ]
    if not old:
        raise Problem(
            409,
            "payout_redo_not_needed",
            "這份撥款資料沒有已入帳的舊版本，不用重做；請直接確認入帳",
        )
    blocked = redo_blocked(ctx.db, company_id, versions)
    if blocked is not None:
        raise Problem(409, "period_locked", blocked)
    lines = payouts.lines_of(ctx.db, company_id, newest.id)
    # 舊版要動到的項目與新版可能沖到的項目，一次依 id 排序加鎖（不分兩批，避免和並行的確認
    # 反向等待）
    ids: set[uuid.UUID] = set()
    for version, match in old:
        ids |= _undo_items(ctx, version, match)
    ids |= _order_items(ctx.db, company_id, newest, lines)
    if ids:
        open_items.lock_items(ctx.db, company_id, list(ids))
    carried: dict[tuple[str, str | None], tuple[str, str, int]] = {}
    for version, match in old:
        carried.update(_carried(ctx.db, company_id, version, match))
        _undo(ctx, version, match)
    results = match_lines(ctx.db, company_id, newest, lines)
    # 新版裡同一個鍵出現好幾列時也無法分辨（例如兩筆沒有訂單編號的平台調整），不沿用
    counts: dict[tuple[str, str | None], int] = {}
    for line in lines:
        key = (line.line_kind, line.channel_order_no)
        counts[key] = counts.get(key, 0) + 1
    usable: dict[int, str] = {}
    for r in results:
        key = (r.line.line_kind, r.line.channel_order_no)
        prior = carried.get(key)
        if prior is None or counts[key] != 1:
            continue
        resolution, kind, sign = prior
        if kind == r.match and sign == _sign(r.role_amount) and resolution in r.options:
            usable[r.line.line_seq] = resolution
    try:
        plan = _plan(ctx, newest, usable)
    except Problem as exc:
        # 新版還要使用者選處理方式（或報表本身不平）：舊版已經沖回，新版留給使用者確認
        if exc.code in ("payout_unresolved", "payout_mismatched"):
            return str(newest.id)
        raise
    _write(ctx, plan)
    return str(newest.id)


def _sign(n: int) -> int:
    return (n > 0) - (n < 0)


def _carried(
    db: Session, company_id: uuid.UUID, version: PayoutStatementRow, match: PayoutMatchRow
) -> dict[tuple[str, str | None], tuple[str, str, int]]:
    """舊版選過的處理方式，以（列的種類, 平台訂單編號）為鍵 →（處理方式, 比對結果, 差額正負）。
    同一個鍵在舊版有好幾列時無法分辨，不沿用。"""
    by_seq = {line.line_seq: line for line in payouts.lines_of(db, company_id, version.id)}
    snapshot = {int(entry["line_seq"]): entry for entry in match.lines}
    out: dict[tuple[str, str | None], tuple[str, str, int]] = {}
    seen: dict[tuple[str, str | None], int] = {}
    for line in by_seq.values():
        key = (line.line_kind, line.channel_order_no)
        seen[key] = seen.get(key, 0) + 1
    for chosen in match.resolutions:
        seq = int(chosen["line_seq"])
        line, entry = by_seq.get(seq), snapshot.get(seq)
        if line is None or entry is None:
            continue
        key = (line.line_kind, line.channel_order_no)
        if seen[key] != 1:
            continue
        role = int(entry.get("role_amount", entry.get("diff", 0)))
        out[key] = (str(chosen["as"]), str(entry["match"]), _sign(role))
    return out


def _order_items(
    db: Session, company_id: uuid.UUID, statement: PayoutStatementRow, lines: list[PayoutLineRow]
) -> set[uuid.UUID]:
    """這份撥款資料的訂單編號在通路應收上的所有項目（不論是否已沖），重做時先一起加鎖。"""
    nos = sorted({line.channel_order_no for line in lines if line.channel_order_no})
    if not nos:
        return set()
    stmt = select(OpenItemRow.id).where(
        OpenItemRow.company_id == company_id,
        OpenItemRow.side == open_items.RECEIVABLE,
        OpenItemRow.party_kind == "channel",
        OpenItemRow.party_id == statement.channel_account_id,
        OpenItemRow.channel_order_no.in_(nos),  # type: ignore[union-attr]
    )
    return set(db.execute(stmt).scalars())


def redo_pending(
    db: Session, company_id: uuid.UUID, versions: list[PayoutStatementRow], row: PayoutStatementRow
) -> bool:
    """這一版還沒入帳、但更舊的版本還在入帳中：要先重做，這一版的比對結果還不準。"""
    if payouts.active_match(db, company_id, row.id) is not None:
        return False
    older = [v for v in versions if v.version < row.version]
    return any(payouts.active_match(db, company_id, v.id) is not None for v in older)


def redo_blocked(
    db: Session, company_id: uuid.UUID, versions: list[PayoutStatementRow]
) -> str | None:
    """舊版入帳的沖帳記在已結帳的月份時，重做要先取消那些沖帳、做不到：回傳說明（點名要重新
    開啟的月份），否則 None。"""
    found: set[str] = set()
    for v in versions[:-1]:
        if payouts.active_match(db, company_id, v.id) is None:
            continue
        for m in arap_common.active_matches(db, company_id, SOURCE_KIND, v.id):
            if gl_periods.is_locked(db, company_id, m.period):
                found.add(m.period)
    if not found:
        return None
    cal = ledger_common.Calendar(db, company_id)
    months = "、".join(cal.label(p) for p in sorted(found, key=cal.key))
    return (
        f"舊版入帳的沖帳記在 {months}，已經結帳，不能{REDO_LABEL}；"
        f"要重做請先請記帳士重新開啟 {months}"
    )


# --- 輸出 -------------------------------------------------------------------------------------


def actions(
    db: Session,
    company_id: uuid.UUID,
    versions: list[PayoutStatementRow],
    row: PayoutStatementRow,
    *,
    may_confirm: bool,
    may_redo: bool,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """`next_action`（確認入帳）與 `secondary_actions`（重做入帳），依狀態與權限；舊版入帳的沖帳
    所在月份已結帳時不給重做（`redo_blocked`，說明放在 `warnings`）。"""
    newest = versions[-1]
    confirmed = {v.id for v in versions if payouts.active_match(db, company_id, v.id) is not None}
    old_confirmed = any(v.id in confirmed for v in versions[:-1])
    next_action = None
    secondary: list[dict[str, Any]] = []
    if row.id == newest.id and row.id not in confirmed and not old_confirmed and may_confirm:
        next_action = {"verb": "confirm", "label": CONFIRM_LABEL}
    if (
        old_confirmed
        and may_redo
        and (row.id == newest.id or row.id in confirmed)
        and redo_blocked(db, company_id, versions) is None
    ):
        secondary.append({"verb": "redo", "label": REDO_LABEL, "hint": REDO_HINT})
    return next_action, secondary


# --- 銀行明細：平台撥款 ------------------------------------------------------------------------

_BOUNDARY = "A-Z0-9"


def _normal(value: str) -> str:
    return unicodedata.normalize("NFKC", value).upper()


def rule_statement_key(
    db: Session, company_id: uuid.UUID, line: BankLineRow
) -> list[bank_match.Suggestion]:
    """比對規則 20：摘要或備註含某份撥款資料（最新版本）的撥款編號。"""
    if line.amount <= 0:
        return []
    text_ = _normal(f"{line.summary or ''} {line.memo or ''}")
    if not text_.strip():
        return []
    successor = select(PayoutStatementRow.supersedes_id).where(
        PayoutStatementRow.company_id == company_id,
        PayoutStatementRow.supersedes_id.is_not(None),  # type: ignore[union-attr]
    )
    stmt = select(PayoutStatementRow).where(
        PayoutStatementRow.company_id == company_id,
        func.strpos(text_, func.upper(PayoutStatementRow.statement_key)) > 0,
        PayoutStatementRow.id.not_in(successor),  # type: ignore[attr-defined]
    )
    rows = [r for r in db.execute(stmt).scalars() if not payouts.no_key(r)]
    out: list[bank_match.Suggestion] = []
    for row in sorted(rows, key=lambda r: (r.period_to, r.seq or 0)):
        key = _normal(row.statement_key)
        pattern = rf"(?<![{_BOUNDARY}]){re.escape(key)}(?![{_BOUNDARY}])"
        if re.search(pattern, text_) is None:
            continue
        channel = db.get(
            ChannelAccountRow, {"company_id": company_id, "id": row.channel_account_id}
        )
        if channel is None:
            continue
        same = line.amount == row.net_amount
        reason = (
            f"摘要或備註寫了撥款編號 {row.statement_key}（{channel.display_name} "
            f"{clock.slash_date(row.period_from)}～{clock.slash_date(row.period_to)}，淨額 "
            f"{yuan(row.net_amount)} 元）"
        )
        reason += "，金額相同" if same else "；金額和撥款淨額不同，請確認是不是分批提領"
        doubt = _doubt(db, company_id, row, channel, line)
        if doubt:
            reason += f"；{doubt}"
        out.append(
            bank_match.Suggestion(
                kind="platform_payout",
                confidence=bank_match.EXACT if same and not doubt else bank_match.POSSIBLE,
                open_item_ids=[],
                payment_id=None,
                statement_id=row.id,
                reason=reason,
                label=f"沖掉「{fees.clearing_name(channel)}」{yuan(line.amount)} 元",
            )
        )
    return out


CLEARED_TEXT = "這份撥款資料已經有銀行明細沖過"


def _already_cleared(db: Session, company_id: uuid.UUID, statement_id: uuid.UUID) -> bool:
    """這份撥款資料（含同一撥款編號的各版本）已經有銀行明細確認沖過，而且那筆明細還對上
    當時的傳票（取消處理後不算）。"""
    stmt = (
        select(PayoutBankClearRow.id)
        .join(
            BankLineRow,
            (BankLineRow.company_id == PayoutBankClearRow.company_id)
            & (BankLineRow.id == PayoutBankClearRow.bank_line_id),
        )
        .where(
            PayoutBankClearRow.company_id == company_id,
            PayoutBankClearRow.statement_id == statement_id,
            BankLineRow.status == MATCHED,
            BankLineRow.voucher_id == PayoutBankClearRow.voucher_id,
        )
    )
    return db.execute(stmt).first() is not None


def _doubt(
    db: Session,
    company_id: uuid.UUID,
    row: PayoutStatementRow,
    channel: ChannelAccountRow,
    line: BankLineRow,
) -> str | None:
    """建議只能列為「可能是」的原因：已經沖過、或待撥款餘額不夠這筆。"""
    versions = payouts.chain(db, company_id, row)
    if any(_already_cleared(db, company_id, v.id) for v in versions):
        return CLEARED_TEXT
    account = fees.find_clearing(db, company_id, channel.id)
    held = fees.balance(db, company_id, account.id) if account is not None else 0
    if held < line.amount:
        return f"「{fees.clearing_name(channel)}」目前只有 {yuan(held)} 元，比這筆少，請確認"
    return None


def _clear(
    ctx: CommandContext,
    line: BankLineRow,
    channel: ChannelAccountRow,
    key: str | None,
    statement_id: uuid.UUID | None = None,
) -> None:
    """平台撥進銀行：借銀行、貸該通路待撥款，明細對上這張傳票。"""
    clearing = fees.clearing_account(ctx, channel)
    bank = bank_resolve.bank_of(ctx, line.bank_account_id)
    amount = line.amount
    memo = bank_resolve.line_memo(line)
    voucher = bank_resolve.post_line_voucher(
        ctx,
        line,
        f"平台撥款：{channel.display_name}撥入{bank.display_name} "
        f"{clock.slash_date(line.txn_date)} {yuan(amount)} 元，沖掉「{clearing.name}」",
        [
            LineIn(account_id=bank.account_id, debit=amount, memo=memo),
            LineIn(account_id=clearing.id, credit=amount, memo=memo),
        ],
    )
    note = f"平台撥款（{channel.display_name}{' ' + key if key else ''}）"
    links.mark_matched(
        ctx,
        line,
        kind=bank_resolve.VOUCHER_KIND,
        doc_id=voucher.id,
        doc_no=voucher.doc_no,
        voucher_id=voucher.id,
        note=note[:200],
    )
    if statement_id is not None:
        ctx.db.add(
            PayoutBankClearRow(
                company_id=line.company_id,
                id=uuid.uuid4(),
                statement_id=statement_id,
                bank_line_id=line.id,
                voucher_id=voucher.id,
                created_at=ctx.now,
            )
        )
        ctx.db.flush()


def _payout_of(
    ctx: CommandContext, line: BankLineRow, s: BankSuggestionRow
) -> tuple[PayoutStatementRow, ChannelAccountRow]:
    if s.statement_id is None or line.amount <= 0:
        raise bank_resolve.stale()
    row = ctx.db.get(PayoutStatementRow, {"company_id": line.company_id, "id": s.statement_id})
    if row is None:
        raise bank_resolve.stale()
    channel = ctx.db.get(
        ChannelAccountRow, {"company_id": line.company_id, "id": row.channel_account_id}
    )
    if channel is None:
        raise bank_resolve.stale()
    return row, channel


def _check_payout(ctx: CommandContext, line: BankLineRow, s: BankSuggestionRow) -> None:
    _payout_of(ctx, line, s)


def _confirm_payout(ctx: CommandContext, line: BankLineRow, s: BankSuggestionRow) -> None:
    row, channel = _payout_of(ctx, line, s)
    _clear(ctx, line, channel, row.statement_key, row.id)


def _resolve_payout(ctx: CommandContext, line: BankLineRow, body: dict[str, Any]) -> None:
    if body.get("to_bank_account_id") not in (None, ""):
        raise bank_resolve.invalid("只有轉帳要選帳戶")
    raw = body.get("channel_account_id")
    if raw in (None, ""):
        raise bank_resolve.invalid("請選擇是哪個通路帳號撥的款")
    channel = payouts.channel_of(ctx.db, line.company_id, raw)
    if line.amount < 0:
        raise links.mismatch("這筆明細是付出去的錢，不能記成「平台撥款」")
    _clear(ctx, line, channel, None)


bank_match.register_rule(20, rule_statement_key)
bank_resolve.register_confirm("platform_payout", _confirm_payout, _check_payout)
bank_resolve.register_resolver("platform_payout", _resolve_payout)
