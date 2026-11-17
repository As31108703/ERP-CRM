"""沖銷呆帳：`bad_debt.write_off {open_item_ids, doc_date, reason, attachment_ids?}`（「沖銷呆帳」，
`arap:write`）。

選的應收帳款項目（`ar` 角色的科目、同一個往來對象、借方、還沒收完；預付貨款等其他借方項目
不行）整筆沖銷：借 `ar_allowance`（以沖銷日所在期間為止的貸方餘額為上限，讀餘額前加交易鎖）與
`bad_debt_expense`（其餘），貸項目所在的科目並配對（`common.bad_debt_lines`）。結果是一張沖帳單
（`acc_settlement`，`kind = "bad_debt"`），可以用「取消沖帳」恢復。

`attachment_ids` 要是這家公司的附件（否則 404），存在沖帳單上，並連結為這張呆帳沖銷的附件
（`archive.attachments`，擁有者種類 `bad_debt`）。
"""

import uuid
from typing import Any

from src.modules.erp.accounting.arap import common, reports, settlements
from src.modules.erp.accounting.archive import attachments
from src.modules.erp.common import master
from src.platform import audit
from src.platform.context import CommandContext

PREFIX = "bad_debt"
KEYS = frozenset({"open_item_ids", "doc_date", "reason", "attachment_ids", "notes"})
REASON_MAX = 200
ITEMS_MAX = 200

audit.register_target(PREFIX, "呆帳")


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
    attachment_ids = _ids(body.get("attachment_ids"), "attachment_ids", required=False)
    attachments.require_all(ctx, attachment_ids)
    reason = common.text(body.get("reason"), "reason", REASON_MAX)
    if reason is None:
        raise common.invalid(f"請填沖銷原因（{REASON_MAX} 字以內），日後查帳時看得到")
    when = common.doc_date(ctx, body.get("doc_date"), settlements.KIND, common.ONLY_ACCOUNTING)
    items = common.load_items(ctx, ids)
    first = items[ids[0]]
    if first.party_kind is None or first.party_id is None:
        raise common.invalid("沖銷呆帳要選客戶的應收項目")
    ar_accounts = set(reports.accounts_of(ctx.db, ctx.require_workspace().id, ("ar",)))
    for item in items.values():
        if item.account_id not in ar_accounts or item.dc != "debit":
            raise common.invalid(f"「{common.item_label(item)}」不是應收的項目，不能沖銷呆帳")
        if (item.party_kind, item.party_id) != (first.party_kind, first.party_id):
            raise common.invalid("一次只能沖銷同一個往來對象的應收項目")
        if item.open_amount <= 0:
            raise common.invalid(f"「{common.item_label(item)}」已經收完了")
    picks = [(item_id, items[item_id].open_amount, "debit") for item_id in ids]
    total = sum(a for _, a, _ in picks)
    extra = common.bad_debt_lines(ctx, total, when, f"沖銷呆帳：{reason}"[:200])
    doc = settlements.new_doc(
        ctx,
        kind=settlements.BAD_DEBT,
        party_kind=str(first.party_kind),
        party_id=first.party_id,
        doc_date=when,
        picks=picks,
        reason=reason,
        attachment_ids=[str(a) for a in attachment_ids],
        notes=common.notes(body),
    )
    settlements.execute(ctx, doc, picks, items, extra)
    attachments.link_many(ctx, settlements.BAD_DEBT, doc.id, attachment_ids)
    return str(doc.id)
