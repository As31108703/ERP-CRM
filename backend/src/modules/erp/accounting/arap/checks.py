"""支票（精簡版：收票、開票、兌現、退票；細部設計 §9 第 2 題）。

收款單（方式支票）確認時建立收到的票（`direction = "in"`），付款單建立開出的票（`"out"`），
狀態 `holding`。命令（`arap:write`，需要 `If-Match-Record`）：
- `check_note.clear {bank_account_id, date}`（「支票兌現」）：收票借銀行、貸 `notes_receivable`；
  開票借 `notes_payable`、貸銀行；
- `check_note.bounce {date, reason}`（「支票退票」）：收票借 `ar`（產生新的應收項目，單號是票號）、
  貸 `notes_receivable`；開票借 `notes_payable`、貸 `ap`（新的應付項目）。
狀態不是 `holding` 時 409 `check_status`；開出的票另外要 `purchasing:read`。日期不能早於收（開）票的
單據日期。兩張傳票都是自動傳票，
`source_kind = "acc_check"`、`source_doc_kind = "acc_check"`、`source_doc_no` 是票號。

`GET /api/v1/accounting/checks?status=&due_before=`：開出的票屬於供應商那一邊，沒有
`purchasing:read` 的人看不到。
"""

import uuid
from datetime import date
from typing import Any

from sqlalchemy import select

from src.core import clock
from src.core.problem import Problem
from src.modules.erp.accounting.arap import common
from src.modules.erp.accounting.arap.entity import CheckRow, PaymentRow, ReceiptRow
from src.modules.erp.accounting.coa.service import RoleAccounts
from src.modules.erp.accounting.voucher import display, messages
from src.modules.erp.accounting.voucher import service as voucher_service
from src.modules.erp.accounting.voucher.service import LineIn, VoucherIn
from src.modules.erp.common import master
from src.platform import audit
from src.platform.context import CommandContext

KIND = "acc_check"
PREFIX = "check_note"
HOLDING = "holding"
CLEARED = "cleared"
BOUNCED = "bounced"
VOIDED = "voided"
STATUS_LABELS: dict[str, str] = {
    HOLDING: "還沒兌現",
    CLEARED: "已兌現",
    BOUNCED: "已退票",
    VOIDED: "已作廢",
}
DIRECTION_LABELS: dict[str, str] = {"in": "收到的票", "out": "開出的票"}
REASON_MAX = 150

audit.register_target(PREFIX, "支票")
audit.register_table(KIND, ("status", "settled_on", "bank_account_id", "bounce_reason"))


def _missing() -> Problem:
    return Problem(404, "record_missing", "找不到這張支票，可能不屬於這家公司")


def load(ctx: CommandContext, check_id: object, *, expect_version: int | None = None) -> CheckRow:
    return master.load_row(
        ctx,
        CheckRow,
        {"company_id": ctx.require_workspace().id},
        check_id,
        _missing(),
        expect_version=expect_version,
    )


def _require_holding(row: CheckRow, verb: str) -> None:
    if row.status != HOLDING:
        raise Problem(
            409,
            "check_status",
            f"支票 {row.check_no} 目前是『{STATUS_LABELS[row.status]}』，不能{verb}",
            detail={"status": row.status},
        )


def _issued_on(ctx: CommandContext, row: CheckRow) -> date:
    model: Any = ReceiptRow if row.direction == "in" else PaymentRow
    doc_id = row.receipt_id if row.direction == "in" else row.payment_id
    doc = ctx.db.get(model, {"workspace_id": row.company_id, "id": doc_id})
    assert doc is not None
    return doc.doc_date


def _when(ctx: CommandContext, row: CheckRow, value: object) -> date:
    when = common.date_value(value, "日期")
    issued = _issued_on(ctx, row)
    if when < issued:
        raise common.invalid(f"日期不能早於收（開）票的日期 {clock.slash_date(issued)}")
    return when


def _post(
    ctx: CommandContext, row: CheckRow, when: date, summary: str, lines: list[LineIn]
) -> uuid.UUID:
    return voucher_service.create_and_post(
        ctx,
        VoucherIn(
            voucher_date=when,
            summary=summary,
            lines=lines,
            kind=messages.AUTO,
            source_kind=KIND,
            source_id=str(row.id),
            source_doc_kind=KIND,
            source_doc_id=row.id,
            source_doc_no=row.check_no,
        ),
    )


def _touch(ctx: CommandContext, row: CheckRow) -> None:
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)


def clear(ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None) -> str:
    common.only_keys(body, frozenset({"bank_account_id", "date"}))
    row = load(ctx, rid, expect_version=version)
    _require_holding(row, "兌現")
    if row.direction == "out":
        common.require_suppliers(ctx)
    bank = common.bank_account(ctx, body.get("bank_account_id"))
    when = _when(ctx, row, body.get("date"))
    role = RoleAccounts(ctx.db, row.company_id)
    party = {"party_kind": row.party_kind, "party_id": row.party_id}
    memo = f"支票 {row.check_no} 兌現"
    if row.direction == "in":
        lines = [
            LineIn(account_id=bank.account_id, debit=row.amount, memo=memo),
            LineIn(account_id=role.get("notes_receivable"), credit=row.amount, memo=memo, **party),
        ]
    else:
        lines = [
            LineIn(account_id=role.get("notes_payable"), debit=row.amount, memo=memo, **party),
            LineIn(account_id=bank.account_id, credit=row.amount, memo=memo),
        ]
    row.cleared_voucher_id = _post(ctx, row, when, memo, lines)
    row.status = CLEARED
    row.settled_on = when
    row.bank_account_id = bank.id
    _touch(ctx, row)
    return str(row.id)


def bounce(ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None) -> str:
    common.only_keys(body, frozenset({"date", "reason"}))
    row = load(ctx, rid, expect_version=version)
    _require_holding(row, "退票")
    if row.direction == "out":
        common.require_suppliers(ctx)
    reason = common.text(body.get("reason"), "reason", REASON_MAX)
    if reason is None:
        raise Problem(422, "reason_required", f"請填退票原因（{REASON_MAX} 字以內）")
    when = _when(ctx, row, body.get("date"))
    role = RoleAccounts(ctx.db, row.company_id)
    party = {"party_kind": row.party_kind, "party_id": row.party_id}
    memo = f"支票 {row.check_no} 退票：{reason}"
    if row.direction == "in":
        lines = [
            LineIn(account_id=role.get("ar"), debit=row.amount, due_date=when, memo=memo, **party),
            LineIn(account_id=role.get("notes_receivable"), credit=row.amount, memo=memo, **party),
        ]
    else:
        lines = [
            LineIn(account_id=role.get("notes_payable"), debit=row.amount, memo=memo, **party),
            LineIn(account_id=role.get("ap"), credit=row.amount, due_date=when, memo=memo, **party),
        ]
    row.bounced_voucher_id = _post(ctx, row, when, memo[: voucher_service.SUMMARY_MAX], lines)
    row.status = BOUNCED
    row.settled_on = when
    row.bounce_reason = reason
    _touch(ctx, row)
    return str(row.id)


# --- 清單 -------------------------------------------------------------------------------------


def _actions(row: CheckRow, may_write: bool) -> list[dict[str, Any]]:
    if row.status != HOLDING or not may_write:
        return []
    if row.direction == "in":
        clear_hint = "錢進了哪個帳戶、哪一天入帳。"
        bounce_hint = "退票後這筆錢會回到客戶的未收款，可以再向客戶收。"
    else:
        clear_hint = "錢從哪個帳戶、哪一天被領走。"
        bounce_hint = "退票後這筆錢會回到我們欠供應商的款項，之後再付。"
    return [
        {"verb": "clear", "label": "兌現", "hint": clear_hint},
        {"verb": "bounce", "label": "退票", "hint": bounce_hint},
    ]


def list_checks(
    ctx: CommandContext,
    *,
    status: str | None,
    due_before: date | None,
    include_out: bool,
    may_write: bool,
) -> dict[str, Any]:
    company_id = ctx.require_workspace().id
    stmt = select(CheckRow).where(CheckRow.company_id == company_id)
    if status is not None:
        stmt = stmt.where(CheckRow.status == status)
    if due_before is not None:
        stmt = stmt.where(CheckRow.due_date <= due_before)
    if not include_out:
        stmt = stmt.where(CheckRow.direction == "in")
    rows = list(ctx.db.execute(stmt.order_by(CheckRow.due_date, CheckRow.created_at)).scalars())
    names = display.party_names(ctx.db, company_id, {(r.party_kind, r.party_id) for r in rows})
    return {
        "items": [
            {
                "id": str(r.id),
                "direction": r.direction,
                "direction_label": DIRECTION_LABELS[r.direction],
                "check_no": r.check_no,
                "due_date": r.due_date.isoformat(),
                "amount": r.amount,
                "party_kind": r.party_kind,
                "party_id": str(r.party_id),
                "party_name": names.get((r.party_kind, r.party_id)),
                "status": r.status,
                "status_label": STATUS_LABELS[r.status],
                "settled_on": r.settled_on.isoformat() if r.settled_on else None,
                "receipt_id": str(r.receipt_id) if r.receipt_id else None,
                "payment_id": str(r.payment_id) if r.payment_id else None,
                "row_version": r.row_version,
                "actions": _actions(r, may_write),
            }
            for r in rows
        ]
    }
