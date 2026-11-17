"""沖帳單（`ST`／`acc_settlement`，命令前綴 `settlement`，`arap:write`）：同一個往來對象的未沖項目
互抵，例如預收抵應收、應收與收款的貸項配對、沖銷呆帳（`bad_debt.py`，`kind = "bad_debt"`）。

`settlement.create {party_kind, party_id, doc_date, debit_items: [{open_item_id, amount}],
credit_items: [...], difference_reason?}`（「沖帳」）建立即生效（狀態 `posted`）：
1. 同一個科目的借貸項目依序直接配對（只寫 `acc_item_match`，不產生傳票）；
2. 剩下的金額（跨科目，例如預收抵應收）產生一張轉帳傳票（自動傳票，
   `source_kind = "acc_settlement"`）：
   每一筆借方項目在它的科目記一筆貸方、每一筆貸方項目記一筆借方，再把傳票產生的項目與原項目配對；
3. 借貸兩邊合計不同時必須選 `difference_reason`（否則 422 `payload_invalid`），差額記到對應的角色
   （同一張傳票）：借方多（例如應收 10,500 對收款 10,450）時借 `bank_fee`／`sales_discount`／
   `rounding`／呆帳（先用 `ar_allowance`，其餘 `bad_debt_expense`）；貸方多時貸 `bank_fee`／
   `sales_discount`／`rounding`／`bad_debt_recovery`。折扣與呆帳只用在客戶（含通路）。
   供應商的沖帳（建立與取消）另外要 `purchasing:read`。

`settlement.void {reason}`（「取消沖帳」）：沖帳日所在的總帳期間未鎖定時，取消配對並沖回傳票。
"""

import uuid
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import select

from src.core.problem import Problem
from src.modules.erp.accounting.arap import common
from src.modules.erp.accounting.arap.entity import SettlementItemRow, SettlementRow
from src.modules.erp.accounting.archive import attachments
from src.modules.erp.accounting.coa.service import RoleAccounts
from src.modules.erp.accounting.voucher import messages, open_items
from src.modules.erp.accounting.voucher import service as voucher_service
from src.modules.erp.accounting.voucher.entity import OpenItemRow
from src.modules.erp.accounting.voucher.service import LineIn, VoucherIn
from src.modules.erp.common import docs
from src.platform import audit
from src.platform.context import CommandContext

KIND = "acc_settlement"
PREFIX = "settlement"
OFFSET = "offset"
BAD_DEBT = "bad_debt"
KIND_LABELS: dict[str, str] = {OFFSET: "互抵", BAD_DEBT: "沖銷呆帳"}
PARTY_KINDS = ("customer", "supplier", "channel")
CREATE_KEYS = frozenset(
    {
        "party_kind",
        "party_id",
        "doc_date",
        "debit_items",
        "credit_items",
        "difference_reason",
        "notes",
    }
)


@dataclass(frozen=True)
class Difference:
    label: str
    # 借方項目合計比較多時記在借方的角色、貸方項目合計比較多時記在貸方的角色
    debit_role: str
    credit_role: str
    # 只有客戶（含通路）那一邊有意義的原因（銷貨折扣、呆帳）
    receivable_only: bool = False


DIFFERENCE_REASONS: dict[str, Difference] = {
    "bank_fee": Difference("匯費", "bank_fee", "bank_fee"),
    "sales_discount": Difference("折扣", "sales_discount", "sales_discount", True),
    "rounding": Difference("尾數差額", "rounding", "rounding"),
    "bad_debt": Difference("收不回來（呆帳）", "bad_debt_expense", "bad_debt_recovery", True),
}

docs.register_doc_table(
    KIND,
    SettlementRow,
    code="ST",
    label="沖帳單",
    action_prefix=PREFIX,
    status_labels={docs.POSTED: "已沖帳", docs.VOIDED: "已取消"},
)
audit.register_table(KIND, ("doc_date", "status", "party_id", "difference_reason", "void_reason"))


def _items(raw: object, label: str) -> list[tuple[uuid.UUID, int]]:
    if not isinstance(raw, list):
        raise common.invalid(f"請選{label}")
    return common.parse_allocs(raw)


def _check_items(
    ctx: CommandContext,
    party_kind: str,
    party_id: uuid.UUID,
    picks: list[tuple[uuid.UUID, int, str]],
) -> dict[uuid.UUID, OpenItemRow]:
    ids = [item_id for item_id, _, _ in picks]
    if len(set(ids)) != len(ids):
        raise common.invalid("同一筆項目選了兩次")
    items = common.load_items(ctx, ids)
    for item_id, wanted, dc in picks:
        item = items[item_id]
        if (item.party_kind, item.party_id) != (party_kind, party_id):
            raise common.invalid(f"「{common.item_label(item)}」不是這個往來對象的項目")
        if item.dc != dc:
            side = "借方" if dc == "debit" else "貸方"
            raise common.invalid(f"「{common.item_label(item)}」不是{side}的項目")
        if wanted > item.open_amount:
            raise common.exceeds(item, wanted, "沖")
    return items


def execute(
    ctx: CommandContext,
    doc: SettlementRow,
    picks: list[tuple[uuid.UUID, int, str]],
    items: dict[uuid.UUID, OpenItemRow],
    extra_lines: list[LineIn],
) -> None:
    """配對與轉帳傳票（沖帳與沖銷呆帳共用）。`extra_lines` 是差額（或呆帳）的分錄。"""
    remaining = {item_id: wanted for item_id, wanted, _ in picks}
    on = doc.doc_date
    source = {"source_kind": KIND, "source_id": str(doc.id), "matched_on": on}
    # 1. 同科目直接配對（依選取順序）
    debits = [item_id for item_id, _, dc in picks if dc == "debit"]
    credits = [item_id for item_id, _, dc in picks if dc == "credit"]
    for d in debits:
        for c in credits:
            if items[d].account_id != items[c].account_id:
                continue
            take = min(remaining[d], remaining[c])
            if take > 0:
                open_items.match(ctx, d, c, take, **source)  # type: ignore[arg-type]
                remaining[d] -= take
                remaining[c] -= take
    # 2. 剩下的金額：在原科目記相反方向的一筆，再與原項目配對
    party = {"party_kind": doc.party_kind, "party_id": doc.party_id}
    memo = f"沖帳 {doc.doc_no}"
    lines: list[LineIn] = []
    pending: list[tuple[uuid.UUID, int]] = []
    for item_id, _, dc in picks:
        left = remaining[item_id]
        if left <= 0:
            continue
        item = items[item_id]
        lines.append(
            LineIn(
                account_id=item.account_id,
                debit=left if dc == "credit" else 0,
                credit=left if dc == "debit" else 0,
                memo=memo,
                **party,
            )
        )
        pending.append((item_id, left))
    lines.extend(extra_lines)
    if not lines:
        return
    voucher_id = voucher_service.create_and_post(
        ctx,
        VoucherIn(
            voucher_date=on,
            summary=f"{KIND_LABELS[doc.kind]} {doc.doc_no} {_party_name(ctx, doc) or ''}".strip(),
            lines=lines,
            kind=messages.AUTO,
            source_kind=KIND,
            source_id=str(doc.id),
            source_doc_kind=KIND,
            source_doc_id=doc.id,
            source_doc_no=doc.doc_no,
        ),
    )
    posted = voucher_service.lines_of(ctx.db, doc.workspace_id, voucher_id)
    for (item_id, left), line in zip(pending, posted, strict=False):
        if line.open_item_id is None:
            raise Problem(
                409,
                "account_role_missing",
                "要沖的項目所在的科目已經不逐筆記錄未沖項目（科目角色被移走了），"
                "請記帳士確認科目設定後再試",
            )
        original = items[item_id]
        pair = (
            (item_id, line.open_item_id) if original.dc == "debit" else (line.open_item_id, item_id)
        )
        open_items.match(ctx, pair[0], pair[1], left, **source)  # type: ignore[arg-type]


def _party_name(ctx: CommandContext, doc: SettlementRow) -> str | None:
    return common.party_name(ctx.db, doc.workspace_id, doc.party_kind, doc.party_id)


def new_doc(
    ctx: CommandContext,
    *,
    kind: str,
    party_kind: str,
    party_id: uuid.UUID,
    doc_date: date,
    picks: list[tuple[uuid.UUID, int, str]],
    **fields: Any,
) -> SettlementRow:
    doc = docs.new_doc(
        ctx,
        SettlementRow,
        doc_date=doc_date,
        kind=kind,
        party_kind=party_kind,
        party_id=party_id,
        **fields,
    )
    ctx.db.add(doc)
    ctx.db.flush()
    rows = [
        SettlementItemRow(doc_id=doc.id, line_no=0, open_item_id=item_id, dc=dc, amount=wanted)
        for item_id, wanted, dc in picks
    ]
    # 沖帳單建立即生效：明細寫在草稿狀態下，再標為已生效
    docs.replace_lines(ctx, SettlementItemRow, doc, rows)
    docs.mark_posted(ctx, doc)
    return doc


def create(ctx: CommandContext, body: dict[str, Any]) -> str:
    common.only_keys(body, CREATE_KEYS)
    party_kind, party_id = common.party(
        ctx, body.get("party_kind"), body.get("party_id"), PARTY_KINDS, "往來對象"
    )
    if party_kind == "supplier":
        common.require_suppliers(ctx)
    when = common.doc_date(ctx, body.get("doc_date"), KIND, common.ONLY_ACCOUNTING)
    debit = _items(body.get("debit_items"), "借方項目")
    credit = _items(body.get("credit_items"), "貸方項目")
    if not debit or not credit:
        raise common.invalid("沖帳要兩邊都選項目：一邊是欠款，另一邊是要抵的款項")
    picks = [(i, a, "debit") for i, a in debit] + [(i, a, "credit") for i, a in credit]
    items = _check_items(ctx, party_kind, party_id, picks)
    diff = sum(a for _, a in debit) - sum(a for _, a in credit)
    reason = body.get("difference_reason")
    extra: list[LineIn] = []
    if diff != 0:
        if reason not in DIFFERENCE_REASONS:
            raise common.invalid(
                f"兩邊差 {common.yuan(abs(diff))} 元，請選差額的原因：匯費、折扣、尾數差額或呆帳"
            )
        how = DIFFERENCE_REASONS[str(reason)]
        if how.receivable_only and party_kind == "supplier":
            raise common.invalid(f"供應商的沖帳差額不能記為「{how.label}」，請選匯費或尾數差額")
        role = RoleAccounts(ctx.db, ctx.require_workspace().id)
        memo = f"沖帳差額（{how.label}）"
        if diff > 0 and reason == "bad_debt":
            # 與沖銷呆帳相同：先用備抵呆帳，其餘才是呆帳損失
            extra.extend(common.bad_debt_lines(ctx, diff, when, memo))
        elif diff > 0:
            extra.append(LineIn(account_id=role.get(how.debit_role), debit=diff, memo=memo))
        else:
            extra.append(LineIn(account_id=role.get(how.credit_role), credit=-diff, memo=memo))
    elif reason not in (None, ""):
        if reason not in DIFFERENCE_REASONS:
            raise common.invalid("差額原因不正確")
        reason = None
    doc = new_doc(
        ctx,
        kind=OFFSET,
        party_kind=party_kind,
        party_id=party_id,
        doc_date=when,
        picks=picks,
        difference_reason=reason if diff != 0 else None,
        notes=common.notes(body),
    )
    execute(ctx, doc, picks, items, extra)
    return str(doc.id)


def void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    common.only_keys(body, frozenset({"reason"}))
    reason = docs.void_reason(body.get("reason"))
    doc = docs.load(ctx, SettlementRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.POSTED, verb="取消")
    if doc.party_kind == "supplier":
        common.require_suppliers(ctx)
    common.undo(ctx, KIND, doc, reason)
    docs.mark_voided(ctx, doc, reason)
    return str(doc.id)


# --- 輸出 -------------------------------------------------------------------------------------


def items_of(ctx: CommandContext, doc: SettlementRow) -> list[SettlementItemRow]:
    stmt = (
        select(SettlementItemRow)
        .where(
            SettlementItemRow.workspace_id == doc.workspace_id,
            SettlementItemRow.doc_id == doc.id,
        )
        .order_by(SettlementItemRow.line_no)  # type: ignore[arg-type]
    )
    return list(ctx.db.execute(stmt).scalars())


def out(ctx: CommandContext, doc: SettlementRow) -> dict[str, Any]:
    rows = items_of(ctx, doc)
    found = {
        i.id: i
        for i in ctx.db.execute(
            select(OpenItemRow).where(
                OpenItemRow.company_id == doc.workspace_id,
                OpenItemRow.id.in_([r.open_item_id for r in rows]),  # type: ignore[attr-defined]
            )
        ).scalars()
    }

    def row_out(r: SettlementItemRow) -> dict[str, Any]:
        item = found.get(r.open_item_id)
        return {
            "open_item_id": str(r.open_item_id),
            "dc": r.dc,
            "amount": r.amount,
            "doc_no": item.doc_no if item else None,
            "doc_kind": item.doc_kind if item else None,
            "doc_id": str(item.doc_id) if item and item.doc_id else None,
            "doc_date": item.doc_date.isoformat() if item else None,
        }

    lines = [row_out(r) for r in rows]
    posted = doc.status == docs.POSTED
    data = docs.header_out(
        doc,
        lines=lines,
        flow=[],
        void=docs.void_out([], allowed_status=posted),
        next_action=None,
    )
    reason = doc.difference_reason
    data.update(
        {
            "status_label": docs.status_label(doc),
            "secondary_actions": [{"verb": "void", "label": "取消沖帳"}] if posted else [],
            "settlement_kind": doc.kind,
            "settlement_kind_label": KIND_LABELS[doc.kind],
            "party_kind": doc.party_kind,
            "party_id": str(doc.party_id),
            "party_name": _party_name(ctx, doc),
            "debit_items": [x for x in lines if x["dc"] == "debit"],
            "credit_items": [x for x in lines if x["dc"] == "credit"],
            "difference_reason": reason,
            "difference_reason_label": DIFFERENCE_REASONS[reason].label if reason else None,
            "reason": doc.reason,
            "attachment_ids": list(doc.attachment_ids or []),
            "attachments": (
                attachments.of_owner(ctx.db, doc.workspace_id, BAD_DEBT, doc.id)
                if doc.kind == BAD_DEBT
                else []
            ),
            "vouchers": common.vouchers_of(ctx.db, doc.workspace_id, KIND, doc.id),
        }
    )
    return data


def summary(ctx: CommandContext, doc: SettlementRow) -> dict[str, Any]:
    total = sum(r.amount for r in items_of(ctx, doc) if r.dc == "debit")
    return {
        "id": str(doc.id),
        "doc_no": doc.doc_no,
        "doc_date": doc.doc_date.isoformat(),
        "status": doc.status,
        "settlement_kind": doc.kind,
        "settlement_kind_label": KIND_LABELS[doc.kind],
        "party_kind": doc.party_kind,
        "party_name": _party_name(ctx, doc),
        "total": total,
        "row_version": doc.row_version,
    }
