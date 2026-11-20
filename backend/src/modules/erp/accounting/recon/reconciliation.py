"""銀行調節表與月結第 3 步（細部設計 §5.8、§5.9）。

`reconcile(db, company_id, bank_account_id, yyyymm)` → `{book_balance, statement_balance,
deposits_in_transit, outstanding_payments, unrecorded_lines, ignored_lines, difference, …}`：

- 帳上餘額：銀行帳戶的科目到月底（`voucher_date`）的已過帳淨額；
- 對帳單餘額：月底（含）以前最後一筆明細的交易後餘額（交易日、匯入順序）；
- 在途存款／未兌現付款：帳上記到這個科目、月底以前、但還沒有被月底以前的明細對上的傳票
  （依傳票合計，存入是在途存款、付出是未兌現付款）。第一份對帳單之前的傳票算在它的期初餘額
  裡，不列；開帳傳票不列；原傳票與沖回傳票都在月底以前時互相抵銷，兩張都不列；
- 銀行有、帳上還沒記的明細：月底以前、還沒對上的明細，以及對上的單據或傳票日期在月底之後的
  明細；已忽略的明細另列（使用者寫了原因、決定不記帳的）；
- `difference = (對帳單餘額 + 在途存款 − 未兌現付款) − (帳上餘額 + 銀行有帳上沒有的明細)`，
  0 表示對得起來。

HTTP（`GET /bank-accounts/{id}/reconciliation?period=YYYYMM`）只是序列化：`{period_label, rows:
[{key, label, amount, kind, date?, link?}], difference}`，照顯示順序，最後一列是差額；金額是對
餘額的影響（帶正負號）。這個月份（含）以前沒有任何明細時 404 `record_missing`。

月結第 3 步（`register_step("bank", 3, …)`）：每個未封存的銀行帳戶已匯入涵蓋到月底的對帳單
（沒有是提醒）；月底以前還有沒對上的明細、或調節表差額不是 0 時必須處理——以 `period.ack`
勾選「日後處理」（說明差異）後通過，差異內容改變要重新勾選。公司沒有銀行帳戶時沒有這一步。
"""

import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem
from src.modules.erp.accounting.closing import month
from src.modules.erp.accounting.closing.checks import Reason
from src.modules.erp.accounting.coa.entity import AccBankAccountRow
from src.modules.erp.accounting.ledger import common as ledger_common
from src.modules.erp.accounting.recon import links
from src.modules.erp.accounting.recon.entity import (
    IGNORED,
    MATCHED,
    UNMATCHED,
    BankLineRow,
    BankStatementRow,
)
from src.modules.erp.accounting.voucher import messages
from src.modules.erp.accounting.voucher.entity import VoucherLineRow, VoucherRow
from src.modules.erp.accounting.voucher.messages import yuan
from src.modules.erp.common import docs

STEP = "bank"
BANK_PATH = "/erp/accounting/bank"
VOUCHERS_PATH = "/erp/accounting/vouchers"


@dataclass
class Entry:
    key: str
    date: date
    # 對餘額的影響（帶正負號）
    amount: int
    label: str
    link: str | None


@dataclass
class Reconciliation:
    bank_account_id: uuid.UUID
    period: str
    end: date
    book_balance: int
    statement_balance: int | None
    deposits_in_transit: list[Entry] = field(default_factory=list)
    outstanding_payments: list[Entry] = field(default_factory=list)
    unrecorded_lines: list[Entry] = field(default_factory=list)
    ignored_lines: list[Entry] = field(default_factory=list)

    @property
    def adjusted_statement(self) -> int:
        base = self.statement_balance or 0
        return (
            base
            + sum(e.amount for e in self.deposits_in_transit)
            + sum(e.amount for e in self.outstanding_payments)
        )

    @property
    def adjusted_book(self) -> int:
        return (
            self.book_balance
            + sum(e.amount for e in self.unrecorded_lines)
            + sum(e.amount for e in self.ignored_lines)
        )

    @property
    def difference(self) -> int:
        return self.adjusted_statement - self.adjusted_book

    def as_dict(self) -> dict[str, Any]:
        def rows(entries: list[Entry]) -> list[dict[str, Any]]:
            return [
                {
                    "key": e.key,
                    "date": e.date.isoformat(),
                    "amount": e.amount,
                    "label": e.label,
                    "link": e.link,
                }
                for e in entries
            ]

        return {
            "book_balance": self.book_balance,
            "statement_balance": self.statement_balance,
            "deposits_in_transit": rows(self.deposits_in_transit),
            "outstanding_payments": rows(self.outstanding_payments),
            "unrecorded_lines": rows(self.unrecorded_lines),
            "ignored_lines": rows(self.ignored_lines),
            "difference": self.difference,
        }


def month_end(yyyymm: str) -> date:
    _start, after = docs.month_range(yyyymm)
    return after - timedelta(days=1)


def _bank(db: Session, company_id: uuid.UUID, bank_id: uuid.UUID) -> AccBankAccountRow | None:
    return db.get(AccBankAccountRow, {"company_id": company_id, "id": bank_id})


def _first_from(db: Session, company_id: uuid.UUID, bank_id: uuid.UUID) -> date | None:
    return db.execute(
        select(func.min(BankStatementRow.period_from)).where(
            BankStatementRow.company_id == company_id,
            BankStatementRow.bank_account_id == bank_id,
        )
    ).scalar()


def _last_line(
    db: Session, company_id: uuid.UUID, bank_id: uuid.UUID, end: date
) -> BankLineRow | None:
    stmt = (
        select(BankLineRow)
        .where(
            BankLineRow.company_id == company_id,
            BankLineRow.bank_account_id == bank_id,
            BankLineRow.txn_date <= end,
        )
        .order_by(BankLineRow.txn_date.desc(), BankLineRow.seq.desc())  # type: ignore[attr-defined, union-attr]
        .limit(1)
    )
    return db.execute(stmt).scalars().first()


def _doc_link(voucher: VoucherRow) -> str:
    linked = links.linked_doc(voucher.source_doc_kind or "")
    if linked is not None and voucher.source_doc_id is not None:
        return f"{linked.path}/{voucher.source_doc_id}"
    return f"{VOUCHERS_PATH}/{voucher.id}"


def _statement_link(line: BankLineRow) -> str:
    return f"{BANK_PATH}/{line.statement_id}"


def _line_label(line: BankLineRow) -> str:
    return line.summary or line.memo or "（沒有摘要）"


def reconcile(
    db: Session, company_id: uuid.UUID, bank_account_id: uuid.UUID, yyyymm: str
) -> Reconciliation:
    end = month_end(yyyymm)
    bank = _bank(db, company_id, bank_account_id)
    if bank is None:
        raise Problem(404, "record_missing", "找不到這個銀行帳戶，可能不屬於這家公司")
    account_id = bank.account_id
    book = db.execute(
        select(func.coalesce(func.sum(VoucherLineRow.debit - VoucherLineRow.credit), 0))
        .join(
            VoucherRow,
            (VoucherRow.company_id == VoucherLineRow.company_id)
            & (VoucherRow.id == VoucherLineRow.voucher_id),
        )
        .where(
            VoucherLineRow.company_id == company_id,
            VoucherLineRow.account_id == account_id,
            VoucherRow.status == messages.POSTED,
            VoucherRow.voucher_date <= end,
        )
    ).scalar_one()
    last = _last_line(db, company_id, bank_account_id, end)
    out = Reconciliation(
        bank_account_id=bank_account_id,
        period=yyyymm,
        end=end,
        book_balance=int(book),
        statement_balance=last.balance if last is not None else None,
    )
    first_from = _first_from(db, company_id, bank_account_id)
    lines = list(
        db.execute(
            select(BankLineRow)
            .where(
                BankLineRow.company_id == company_id,
                BankLineRow.bank_account_id == bank_account_id,
                BankLineRow.txn_date <= end,
            )
            .order_by(BankLineRow.txn_date, BankLineRow.seq)  # type: ignore[arg-type]
        ).scalars()
    )
    voucher_ids = {line.voucher_id for line in lines if line.voucher_id is not None}
    voucher_dates: dict[uuid.UUID, date] = {}
    if voucher_ids:
        voucher_dates = {
            v.id: v.voucher_date
            for v in db.execute(
                select(VoucherRow).where(
                    VoucherRow.company_id == company_id,
                    VoucherRow.id.in_(voucher_ids),  # type: ignore[attr-defined]
                )
            ).scalars()
        }
    cleared: set[uuid.UUID] = set()
    for line in lines:
        booked = line.voucher_id is not None and voucher_dates.get(line.voucher_id, end) <= end
        if line.status == MATCHED and booked:
            cleared.add(line.voucher_id)  # type: ignore[arg-type]
            continue
        entry = Entry(
            key=f"line:{line.id}",
            date=line.txn_date,
            amount=line.amount,
            label=_line_label(line),
            link=_statement_link(line),
        )
        if line.status == IGNORED:
            entry.label = f"{entry.label}（已忽略：{line.note}）"
            out.ignored_lines.append(entry)
        elif line.status == UNMATCHED or line.status == MATCHED:
            if line.status == MATCHED and line.matched_doc_no:
                entry.label = f"{entry.label}（{line.matched_doc_no} 記在下個月）"
            out.unrecorded_lines.append(entry)
    if first_from is not None:
        _book_items(db, company_id, account_id, first_from, end, cleared, out)
    return out


def _book_items(
    db: Session,
    company_id: uuid.UUID,
    account_id: uuid.UUID,
    first_from: date,
    end: date,
    cleared: set[uuid.UUID],
    out: Reconciliation,
) -> None:
    stmt = (
        select(VoucherRow, func.sum(VoucherLineRow.debit - VoucherLineRow.credit))
        .join(
            VoucherLineRow,
            (VoucherRow.company_id == VoucherLineRow.company_id)
            & (VoucherRow.id == VoucherLineRow.voucher_id),
        )
        .where(
            VoucherRow.company_id == company_id,
            VoucherLineRow.account_id == account_id,
            VoucherRow.status == messages.POSTED,
            VoucherRow.kind != messages.OPENING,
            VoucherRow.voucher_date >= first_from,
            VoucherRow.voucher_date <= end,
        )
        .group_by(VoucherRow.company_id, VoucherRow.id)
        .order_by(VoucherRow.voucher_date, VoucherRow.seq)  # type: ignore[arg-type]
    )
    found = [(v, int(net)) for v, net in db.execute(stmt).all()]
    by_id = {v.id: v for v, _ in found}
    pair_ids = {v.reverses_voucher_id for v, _ in found if v.reverses_voucher_id is not None}
    # 原傳票與沖回傳票都在月底以前（而且都在這段期間內）時互相抵銷
    cancelled = {i for i in pair_ids if i in by_id} | {
        v.id
        for v, _ in found
        if v.reverses_voucher_id is not None and v.reverses_voucher_id in by_id
    }
    for voucher, net in found:
        if net == 0 or voucher.id in cleared or voucher.id in cancelled:
            continue
        entry = Entry(
            key=f"voucher:{voucher.id}",
            date=voucher.voucher_date,
            amount=net,
            label=voucher.summary,
            link=_doc_link(voucher),
        )
        (out.deposits_in_transit if net > 0 else out.outstanding_payments).append(entry)


# --- HTTP 序列化 ------------------------------------------------------------------------------


def _detail(entry: Entry) -> dict[str, Any]:
    return {
        "key": entry.key,
        "label": entry.label,
        "amount": entry.amount,
        "kind": "detail",
        "date": entry.date.isoformat(),
        "link": entry.link,
    }


def _section(key: str, label: str, entries: list[Entry]) -> list[dict[str, Any]]:
    if not entries:
        return []
    return [
        {"key": key, "label": label, "amount": None, "kind": "section"},
        *(_detail(e) for e in entries),
    ]


def reconciliation_out(
    db: Session, company_id: uuid.UUID, bank_account_id: uuid.UUID, yyyymm: str
) -> dict[str, Any]:
    r = reconcile(db, company_id, bank_account_id, yyyymm)
    label = month.period_label(yyyymm)
    if r.statement_balance is None:
        raise Problem(
            404,
            "record_missing",
            f"{label}以前還沒有匯入這個帳戶的對帳單，沒辦法做調節表；請先匯入對帳單",
        )
    day = clock.slash_date(r.end)
    rows: list[dict[str, Any]] = [
        {"key": "book", "label": f"帳上餘額（{day}）", "amount": r.book_balance, "kind": "line"},
        *_section("unrecorded", "銀行有、帳上還沒記的明細", r.unrecorded_lines),
        *_section("ignored", "已忽略、不記帳的明細", r.ignored_lines),
        {
            "key": "book_adjusted",
            "label": "調整後的帳上餘額",
            "amount": r.adjusted_book,
            "kind": "total",
        },
        {
            "key": "statement",
            "label": f"對帳單餘額（{day}）",
            "amount": r.statement_balance,
            "kind": "line",
        },
        *_section("in_transit", "帳上已記、銀行還沒入帳的存入（在途存款）", r.deposits_in_transit),
        *_section("outstanding", "帳上已記、銀行還沒扣款的付款（未兌現）", r.outstanding_payments),
        {
            "key": "statement_adjusted",
            "label": "調整後的對帳單餘額",
            "amount": r.adjusted_statement,
            "kind": "total",
        },
        {"key": "difference", "label": "差額", "amount": r.difference, "kind": "total"},
    ]
    return {"period_label": label, "rows": rows, "difference": r.difference}


# --- 月結第 3 步 ------------------------------------------------------------------------------


def _banks(db: Session, company_id: uuid.UUID) -> list[AccBankAccountRow]:
    stmt = select(AccBankAccountRow).where(
        AccBankAccountRow.company_id == company_id,
        AccBankAccountRow.archived_at.is_(None),  # type: ignore[union-attr]
    )
    return list(db.execute(stmt.order_by(AccBankAccountRow.created_at)).scalars())


def _covered(db: Session, company_id: uuid.UUID, bank_id: uuid.UUID) -> date | None:
    """這個帳戶匯入的對帳單最晚涵蓋到哪一天（沒有對帳單時 None）。"""
    return db.execute(
        select(func.max(BankStatementRow.period_to)).where(
            BankStatementRow.company_id == company_id,
            BankStatementRow.bank_account_id == bank_id,
        )
    ).scalar()


def _unmatched(db: Session, company_id: uuid.UUID, bank_id: uuid.UUID, end: date) -> int:
    return int(
        db.execute(
            select(func.count())
            .select_from(BankLineRow)
            .where(
                BankLineRow.company_id == company_id,
                BankLineRow.bank_account_id == bank_id,
                BankLineRow.status == UNMATCHED,
                BankLineRow.txn_date <= end,
            )
        ).scalar_one()
    )


def _ignored(
    db: Session, company_id: uuid.UUID, bank_id: uuid.UUID, start: date, end: date
) -> tuple[int, int]:
    """這個月忽略的明細筆數與合計（整數元）。忽略的錢不會入帳，合計不是零就要有人看過。"""
    count, total = db.execute(
        select(func.count(), func.coalesce(func.sum(BankLineRow.amount), 0)).where(
            BankLineRow.company_id == company_id,
            BankLineRow.bank_account_id == bank_id,
            BankLineRow.status == IGNORED,
            BankLineRow.txn_date >= start,
            BankLineRow.txn_date <= end,
        )
    ).one()
    return int(count), int(total)


def _step(db: Session, company_id: uuid.UUID, period: str) -> month.StepView | None:
    if ledger_common.is_adjustment(period):
        return None
    banks = _banks(db, company_id)
    if not banks:
        return None
    end = month_end(period)
    reminders: list[Reason] = []
    problems: list[str] = []
    for bank in banks:
        covered = _covered(db, company_id, bank.id)
        if covered is None or covered < end:
            when = f"（目前到 {clock.slash_date(covered)}）" if covered is not None else ""
            reminders.append(
                Reason(
                    f"「{bank.display_name}」還沒匯入涵蓋到 {clock.slash_date(end)} 的對帳單{when}",
                    BANK_PATH,
                    required=False,
                    fix="去匯入對帳單",
                )
            )
        n = _unmatched(db, company_id, bank.id, end)
        if n:
            problems.append(f"「{bank.display_name}」還有 {n} 筆銀行明細沒對上")
        count, total = _ignored(db, company_id, bank.id, end.replace(day=1), end)
        if total:
            problems.append(
                f"「{bank.display_name}」這個月忽略了 {count} 筆銀行明細，"
                f"合計 {yuan(total)} 元沒有入帳"
            )
        if _last_line(db, company_id, bank.id, end) is None:
            continue
        diff = reconcile(db, company_id, bank.id, period).difference
        if diff:
            problems.append(f"「{bank.display_name}」的銀行調節表差額 {yuan(diff)} 元")
    label = "、".join(problems) + "，已確認原因，日後處理" if problems else None
    acknowledged = label is not None and month.ack_note(db, company_id, period, STEP) == label
    items = [
        Reason(text, BANK_PATH, required=not acknowledged, fix="去銀行對帳") for text in problems
    ]
    view = month.step_view(
        STEP,
        3,
        "銀行對帳",
        "帳上的銀行餘額要和銀行的對帳單對得起來，才知道有沒有漏記或記錯的錢",
        [*items, *reminders],
        required=True,
        summaries={
            month.BLOCKED: "銀行明細還沒對完或調節表有差額，請處理或勾選「日後處理」說明原因",
            month.WARN: "有提醒，請看看是否需要處理",
            month.DONE: "每個銀行帳戶都對得起來",
        },
    )
    if label is not None:
        view.ack = {"label": label, "acknowledged": acknowledged, "allowed": False}
    return view


month.register_step(STEP, 3, _step)
