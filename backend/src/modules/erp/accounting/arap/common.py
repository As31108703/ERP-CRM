"""收款、付款、支票、沖帳共用的檢查與讀取。

- 欄位：整數元（`amount`）、往來對象（`party`，由紀錄本身判斷種類，
  `voucher.service.party_kind_of`）、銀行帳戶（`bank_account`）、日期（`doc_date`）；
- 未沖項目（`load_items`、`check_item`）：別家公司的項目一律 404 `record_missing`，訊息不帶名稱；
- 單據的傳票（`vouchers_of`、`posted_voucher`）與沖帳配對（`active_matches`）：傳票以
  `source_doc_kind`／`source_doc_id` 指回單據，配對以 `source_kind`／`source_id` 指回單據，
  這裡不另存一份 id；
- 作廢已過帳的單據（`undo`）：先取消單據自己的沖帳配對，再以沖回傳票沖回（`corrections.reverse`）。
"""

import uuid
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy import text as sql
from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem
from src.modules.erp import date_guard
from src.modules.erp.accounting.coa.entity import AccBankAccountRow
from src.modules.erp.accounting.coa.service import RoleAccounts
from src.modules.erp.accounting.ledger import common as ledger_common
from src.modules.erp.accounting.voucher import (
    corrections,
    display,
    messages,
    open_items,
    periods,
)
from src.modules.erp.accounting.voucher import service as voucher_service
from src.modules.erp.accounting.voucher.entity import ItemMatchRow, OpenItemRow, VoucherRow
from src.modules.erp.accounting.voucher.service import LineIn
from src.modules.erp.common import master, routes
from src.platform import permissions
from src.platform.context import CommandContext

ONLY_ACCOUNTING = voucher_service.ONLY_ACCOUNTING
ONLY_OPENING = voucher_service.ONLY_OPENING
AMOUNT_MAX = voucher_service.AMOUNT_MAX
CHECK_NO_MAX = 30
NOTES_MAX = 500

# 收付款方式（`GET /erp/options` 的 `money_methods` 取自這裡）
BANK = "bank"
CASH = "cash"
CHECK = "check"
METHOD_LABELS: dict[str, str] = {BANK: "匯款", CASH: "現金", CHECK: "支票"}

yuan = messages.yuan


def invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


def record_missing(what: str) -> Problem:
    return Problem(404, "record_missing", f"找不到這個{what}，可能已被刪除或不屬於這家公司")


def only_keys(body: dict[str, Any], allowed: frozenset[str]) -> None:
    if not set(body) <= allowed:
        raise invalid("欄位不正確")


SUPPLIER_READ = "purchasing:read"


def sees_suppliers(ctx: CommandContext) -> bool:
    return permissions.has(ctx.roles, SUPPLIER_READ)


def require_suppliers(ctx: CommandContext) -> None:
    """供應商那一邊的資料（讀與寫）另外要 `purchasing:read`（T11-I2）。"""
    if not sees_suppliers(ctx):
        raise Problem(403, "permission_denied", "你的角色沒有這項操作的權限")


def amount(value: object, label: str, *, positive: bool) -> int:
    """整數元；`positive` 時要大於 0，否則可以是 0。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise Problem(422, "amount_not_integer", f"{label}要填整數元")
    low = 1 if positive else 0
    if not low <= value < AMOUNT_MAX:
        raise invalid(f"{label}要{'大於 0' if positive else '是 0 或以上'}，而且在允許的範圍內")
    return value


def date_value(value: object, label: str) -> date:
    return routes.parse_date(value, "payload_invalid", f"{label}的格式不正確，例如 2026-11-05")


def text(value: object, field: str, max_len: int) -> str | None:
    return master.text_value(value, field=field, max_len=max_len, code="payload_invalid")


def notes(body: dict[str, Any]) -> str | None:
    return text(body.get("notes"), "notes", NOTES_MAX)


def doc_date(ctx: CommandContext, value: object, kind: str, only: frozenset[str]) -> date:
    d = date_value(value, "日期")
    date_guard.check(ctx, d, kind, only=only)
    return d


def party(
    ctx: CommandContext, kind: object, raw_id: object, allowed: tuple[str, ...], noun: str
) -> tuple[str, uuid.UUID]:
    """往來對象：種類要在 `allowed` 內，而且紀錄本身（同公司）就是這個種類，否則 404。"""
    if kind not in allowed:
        raise invalid(f"請選{noun}")
    party_id = master.id_value(raw_id, "party_id", code="payload_invalid")
    if party_id is None:
        raise invalid(f"請選{noun}")
    company_id = ctx.require_workspace().id
    if voucher_service.party_kind_of(ctx.db, company_id, party_id) != kind:
        raise record_missing(noun)
    return str(kind), party_id


def bank_account(ctx: CommandContext, raw: object) -> AccBankAccountRow:
    bank_id = master.id_value(raw, "bank_account_id", code="payload_invalid")
    if bank_id is None:
        raise invalid("請選擇是哪個銀行帳戶")
    company_id = ctx.require_workspace().id
    row = ctx.db.get(AccBankAccountRow, {"company_id": company_id, "id": bank_id})
    if row is None:
        raise record_missing("銀行帳戶")
    if row.archived_at is not None:
        raise Problem(409, "record_archived", f"「{row.display_name}」已經封存，請改選其他帳戶")
    return row


def bank_name(db: Session, company_id: uuid.UUID, bank_id: uuid.UUID | None) -> str | None:
    if bank_id is None:
        return None
    row = db.get(AccBankAccountRow, {"company_id": company_id, "id": bank_id})
    return row.display_name if row is not None else None


def party_name(
    db: Session, company_id: uuid.UUID, kind: str | None, party_id: uuid.UUID | None
) -> str | None:
    if kind is None or party_id is None:
        return None
    return display.party_names(db, company_id, {(kind, party_id)}).get((kind, party_id))


# --- 未沖項目 ---------------------------------------------------------------------------------


def load_items(ctx: CommandContext, ids: list[uuid.UUID]) -> dict[uuid.UUID, OpenItemRow]:
    """本公司的未沖項目；任何一筆找不到（或屬於別家公司）時 404 `record_missing`。"""
    if not ids:
        return {}
    company_id = ctx.require_workspace().id
    stmt = select(OpenItemRow).where(
        OpenItemRow.company_id == company_id,
        OpenItemRow.id.in_(set(ids)),  # type: ignore[attr-defined]
    )
    found = {row.id: row for row in ctx.db.execute(stmt).scalars()}
    if set(ids) - set(found):
        raise record_missing("未沖項目")
    return found


def item_label(item: OpenItemRow) -> str:
    return item.doc_no or item.invoice_no or clock.slash_date(item.doc_date)


def exceeds(item: OpenItemRow, wanted: int, verb: str) -> Problem:
    open_ = item.open_amount
    return Problem(
        409,
        "settlement_exceeds_open",
        f"「{item_label(item)}」只剩 {yuan(open_)} 元還沒{verb}，這次要沖 {yuan(wanted)} 元。"
        f"請把金額改成 {yuan(open_)} 元以內",
        detail={"open_item_id": str(item.id), "open_amount": open_, "amount": wanted},
    )


def parse_allocs(raw: object) -> list[tuple[uuid.UUID, int]]:
    """`[{open_item_id, amount}]`；同一筆項目只能出現一次。"""
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > voucher_service.LINES_MAX:
        raise invalid("要沖的單據格式不正確")
    out: list[tuple[uuid.UUID, int]] = []
    seen: set[uuid.UUID] = set()
    for n, entry in enumerate(raw, start=1):
        if not isinstance(entry, dict) or set(entry) != {"open_item_id", "amount"}:
            raise invalid(f"第 {n} 筆要沖的單據格式不正確")
        item_id = master.id_value(entry["open_item_id"], "open_item_id", code="payload_invalid")
        if item_id is None:
            raise invalid(f"第 {n} 筆要沖的單據格式不正確")
        if item_id in seen:
            raise invalid("同一張單據勾選了兩次，請合併成一筆")
        seen.add(item_id)
        out.append((item_id, amount(entry["amount"], f"第 {n} 筆要沖的金額", positive=True)))
    return out


# --- 單據的傳票與沖帳 -------------------------------------------------------------------------


def vouchers_of(db: Session, company_id: uuid.UUID, kind: str, doc_id: uuid.UUID) -> list[dict]:
    """單據產生的傳票（已過帳的，含沖回傳票）`[{id, doc_no}]`，依建立順序。"""
    stmt = (
        select(VoucherRow)
        .where(
            VoucherRow.company_id == company_id,
            VoucherRow.source_doc_kind == kind,
            VoucherRow.source_doc_id == doc_id,
            VoucherRow.status == messages.POSTED,
        )
        .order_by(VoucherRow.seq)  # type: ignore[arg-type]
    )
    return [{"id": str(v.id), "doc_no": v.doc_no} for v in db.execute(stmt).scalars()]


def posted_voucher(
    db: Session, company_id: uuid.UUID, kind: str, doc_id: uuid.UUID
) -> VoucherRow | None:
    """單據自己的傳票（不是沖回傳票、還沒沖回）。"""
    stmt = select(VoucherRow).where(
        VoucherRow.company_id == company_id,
        VoucherRow.source_kind == kind,
        VoucherRow.source_id == str(doc_id),
        VoucherRow.status == messages.POSTED,
        VoucherRow.kind != messages.REVERSAL,
        VoucherRow.reversed_by_voucher_id.is_(None),  # type: ignore[union-attr]
    )
    return db.execute(stmt).scalars().first()


def active_matches(
    db: Session, company_id: uuid.UUID, kind: str, doc_id: uuid.UUID
) -> list[ItemMatchRow]:
    stmt = (
        select(ItemMatchRow)
        .where(
            ItemMatchRow.company_id == company_id,
            ItemMatchRow.source_kind == kind,
            ItemMatchRow.source_id == str(doc_id),
            ItemMatchRow.voided_at.is_(None),  # type: ignore[union-attr]
        )
        .order_by(ItemMatchRow.id)
    )
    return list(db.execute(stmt).scalars())


def voucher_items(db: Session, company_id: uuid.UUID, voucher_id: uuid.UUID) -> list[OpenItemRow]:
    """傳票過帳時建立的未沖項目。"""
    lines = voucher_service.lines_of(db, company_id, voucher_id)
    ids = [line.open_item_id for line in lines if line.open_item_id is not None]
    if not ids:
        return []
    stmt = select(OpenItemRow).where(
        OpenItemRow.company_id == company_id,
        OpenItemRow.id.in_(ids),  # type: ignore[attr-defined]
    )
    return list(db.execute(stmt).scalars())


def used_elsewhere(db: Session, company_id: uuid.UUID, kind: str, doc_id: uuid.UUID) -> bool:
    """單據傳票產生的項目，有沒有被別的單據（不是這張單據自己的配對）沖掉一部分。"""
    voucher = posted_voucher(db, company_id, kind, doc_id)
    if voucher is None:
        return False
    own: dict[uuid.UUID, int] = {}
    for m in active_matches(db, company_id, kind, doc_id):
        own[m.debit_item_id] = own.get(m.debit_item_id, 0) + m.amount
        own[m.credit_item_id] = own.get(m.credit_item_id, 0) + m.amount
    return any(
        item.settled_amount > own.get(item.id, 0)
        for item in voucher_items(db, company_id, voucher.id)
    )


def undo(ctx: CommandContext, kind: str, doc: Any, reason: str) -> None:
    """作廢（取消）已生效的單據：總帳期間要未鎖定；取消單據的沖帳配對，再沖回它的傳票。"""
    company_id = ctx.require_workspace().id
    date_guard.check(ctx, doc.doc_date, kind, only=ONLY_ACCOUNTING)
    for m in active_matches(ctx.db, company_id, kind, doc.id):
        open_items.unmatch(ctx, m.id)  # type: ignore[arg-type]
    voucher = posted_voucher(ctx.db, company_id, kind, doc.id)
    if voucher is not None:
        why = f"作廢 {doc.doc_no}：{reason}"[: messages.REASON_MAX]
        corrections.reverse(ctx, voucher.id, reason=why, source_kind=kind, source_id=str(doc.id))


def allowance_balance(ctx: CommandContext, account_id: uuid.UUID, period: str) -> int:
    """備抵呆帳到 `period` 為止的貸方餘額（貸減借；借方餘額時為 0）。

    期間依會計年度順序（`ledger.common.Calendar`）：會計年度不從 1 月開始時，前一年度的決算調整期
    `yyyy13` 排在本年度各月之前，不能用字串比大小。"""
    company_id = ctx.require_workspace().id
    cal = ledger_common.Calendar(ctx.db, company_id)
    wanted = cal.periods(None, cal.key(period))
    if not wanted:
        return 0
    value = ctx.db.execute(
        sql(
            "SELECT COALESCE(SUM(credit_total - debit_total), 0) FROM acc_balance"
            " WHERE company_id = :c AND account_id = :a AND period = ANY(:p)"
        ),
        {"c": company_id, "a": account_id, "p": wanted},
    ).scalar_one()
    return max(int(value), 0)


def bad_debt_lines(ctx: CommandContext, total: int, when: date, memo: str) -> list[LineIn]:
    """認列收不回來的 `total` 元：先借備抵呆帳（以沖銷日所在期間為止的貸方餘額為上限），
    其餘借呆帳損失。讀餘額前以交易鎖鎖住這家公司的備抵呆帳，並行的沖銷不會用掉同一筆餘額。"""
    company_id = ctx.require_workspace().id
    ctx.db.execute(
        sql("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"acc_ar_allowance:{company_id}"},
    )
    role = RoleAccounts(ctx.db, company_id)
    allowance_id = role.get("ar_allowance")
    use = min(total, allowance_balance(ctx, allowance_id, periods.period_of(when)))
    lines: list[LineIn] = []
    if use > 0:
        lines.append(LineIn(account_id=allowance_id, debit=use, memo=memo))
    if total - use > 0:
        lines.append(LineIn(account_id=role.get("bad_debt_expense"), debit=total - use, memo=memo))
    return lines
