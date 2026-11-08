"""沖銷呆帳：`bad_debt.write_off {open_item_ids, doc_date, reason, attachment_ids?}`（「沖銷呆帳」，
`arap:write`）。

選的應收項目（同一個往來對象、借方、還沒收完）整筆沖銷：借 `ar_allowance`（以沖銷日所在期間為止的
貸方餘額為上限）與 `bad_debt_expense`（其餘），貸項目所在的科目並配對。結果是一張沖帳單
（`acc_settlement`，`kind = "bad_debt"`），可以用「取消沖帳」恢復。

`attachment_ids` 先原樣存在沖帳單上（附件的資料表由 Task 10 建立，連結也由它接上）。
"""

import uuid
from typing import Any

from sqlalchemy import text

from src.modules.erp.accounting.arap import common, settlements
from src.modules.erp.accounting.coa.service import RoleAccounts
from src.modules.erp.accounting.voucher import open_items, periods
from src.modules.erp.accounting.voucher.service import LineIn
from src.modules.erp.common import master
from src.platform import audit
from src.platform.context import CommandContext

PREFIX = "bad_debt"
KEYS = frozenset({"open_item_ids", "doc_date", "reason", "attachment_ids", "notes"})
REASON_MAX = 200
ITEMS_MAX = 200

audit.register_target(PREFIX, "呆帳")


def allowance_balance(ctx: CommandContext, account_id: uuid.UUID, period: str) -> int:
    """備抵呆帳到 `period` 為止的貸方餘額（貸減借；借方餘額時為 0）。"""
    value = ctx.db.execute(
        text(
            "SELECT COALESCE(SUM(credit_total - debit_total), 0) FROM acc_balance"
            " WHERE company_id = :c AND account_id = :a AND period <= :p"
        ),
        {"c": ctx.require_workspace().id, "a": account_id, "p": period},
    ).scalar_one()
    return max(int(value), 0)


def _ids(raw: object, field: str, *, required: bool) -> list[uuid.UUID]:
    if raw is None and not required:
        return []
    if not isinstance(raw, list) or (required and not raw) or len(raw) > ITEMS_MAX:
        raise common.invalid("請選要沖銷的應收項目" if required else "附件格式不正確")
    out: list[uuid.UUID] = []
    for value in raw:
        parsed = master.id_value(value, field, code="payload_invalid")
        if parsed is None:
            raise common.invalid("識別碼格式不正確")
        if parsed not in out:
            out.append(parsed)
    return out


def write_off(
    ctx: CommandContext, body: dict[str, Any], _rid: str | None = None, _v: int | None = None
) -> str:
    common.only_keys(body, KEYS)
    ids = _ids(body.get("open_item_ids"), "open_item_ids", required=True)
    attachments = _ids(body.get("attachment_ids"), "attachment_ids", required=False)
    reason = common.text(body.get("reason"), "reason", REASON_MAX)
    if reason is None:
        raise common.invalid(f"請填沖銷原因（{REASON_MAX} 字以內），日後查帳時看得到")
    when = common.doc_date(ctx, body.get("doc_date"), settlements.KIND, common.ONLY_ACCOUNTING)
    items = common.load_items(ctx, ids)
    first = items[ids[0]]
    if first.party_kind is None or first.party_id is None:
        raise common.invalid("沖銷呆帳要選客戶的應收項目")
    for item in items.values():
        if item.side != open_items.RECEIVABLE or item.dc != "debit":
            raise common.invalid(f"「{common.item_label(item)}」不是應收的項目，不能沖銷呆帳")
        if (item.party_kind, item.party_id) != (first.party_kind, first.party_id):
            raise common.invalid("一次只能沖銷同一個往來對象的應收項目")
        if item.open_amount <= 0:
            raise common.invalid(f"「{common.item_label(item)}」已經收完了")
    picks = [(item_id, items[item_id].open_amount, "debit") for item_id in ids]
    total = sum(a for _, a, _ in picks)
    role = RoleAccounts(ctx.db, ctx.require_workspace().id)
    allowance_id = role.get("ar_allowance")
    use = min(total, allowance_balance(ctx, allowance_id, periods.period_of(when)))
    memo = f"沖銷呆帳：{reason}"[:200]
    extra: list[LineIn] = []
    if use > 0:
        extra.append(LineIn(account_id=allowance_id, debit=use, memo=memo))
    if total - use > 0:
        extra.append(LineIn(account_id=role.get("bad_debt_expense"), debit=total - use, memo=memo))
    doc = settlements.new_doc(
        ctx,
        kind=settlements.BAD_DEBT,
        party_kind=str(first.party_kind),
        party_id=first.party_id,
        doc_date=when,
        picks=picks,
        reason=reason,
        attachment_ids=[str(a) for a in attachments],
        notes=common.notes(body),
    )
    settlements.execute(ctx, doc, picks, items, extra)
    return str(doc.id)
