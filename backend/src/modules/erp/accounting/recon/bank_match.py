"""銀行明細的自動比對（細部設計 §5.8）：只用權威鍵（單號、發票號碼、銀行帳號、已登錄單據的
帳戶／金額／日期），不以戶名或摘要文字比對往來對象。比對只在匯入確認與「重新比對」時執行，
結果存在 `acc_bank_suggestion`；明細狀態只經命令改變。

`register_rule(order, fn)`：`fn(db, company_id, line) -> list[Suggestion]`，依 `order` 執行
（同一個 order 重複登記時取代）。本模組登記：

- 10 單號或發票號碼：摘要或備註（NFKC、轉大寫）出現本公司單號（`[A-Z]{2}-\\d{6}-\\d{4,}`）或發票
  號碼（`[A-Z]{2}\\d{8}`），對應的未沖項目（`doc_no`、`invoice_no`，或
  `sources.shipment_invoice_nos` 查到的出貨單發票號碼）金額等於明細金額 → `exact`（每一筆
  一個建議；沒有單筆相等、但同一個往來對象的這些項目合計相等時，一個建議沖全部）；
- 30 對方帳號：`counterparty_account` 只留數字後等於某往來對象登記的帳號，該對象金額相同的
  未沖項目 → `exact`；有好幾筆時每筆一個建議（擇一）；沒有單筆相等但合計相等時一個建議沖全部；
- 40 已登錄的單據：同一個銀行帳戶、已確認、還沒對到明細的付款單（`amount + fee`）、費用單
  （從銀行付，`amount`）或收款單（`amount`），金額相同、日期相差 3 天內 → `clear_payment`
  （確認時只標記對上，不再產生傳票）；
- 50 唯一金額：全公司只有一筆金額相同的未沖應收（存入）或應付（支出），而且它的日期不晚於
  交易日 → `possible`（一定要人工確認）。
- 20 平台撥款編號：摘要或備註含某份撥款資料（最新版本）的 `statement_key` → `platform_payout`
  （沖該通路的 `platform_clearing` 細項；金額等於撥款淨額時 `exact`），由 `payout_match` 登記。

明細已經有 `exact` 建議時不列 `possible`；同樣的建議只留一個。存入只看客戶與通路的應收
（收款單能沖的項目），支出只看供應商或沒有往來對象的應付（付款單能沖的項目）。
被單據草稿占用（`links.reserved_by`）或不是 `unmatched` 的明細沒有建議。
"""

import re
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import delete, select
from sqlmodel import Session

from src.core.text import digits_only
from src.modules.erp.accounting.arap.entity import PaymentRow, ReceiptRow
from src.modules.erp.accounting.expense.expenses import ExpenseRow
from src.modules.erp.accounting.recon import links, sources
from src.modules.erp.accounting.recon.entity import UNMATCHED, BankLineRow, BankSuggestionRow
from src.modules.erp.accounting.voucher import display
from src.modules.erp.accounting.voucher import open_items as core
from src.modules.erp.accounting.voucher.entity import OpenItemRow
from src.modules.erp.accounting.voucher.messages import PARTY_KIND_LABELS, slash_date, yuan
from src.platform.context import CommandContext

Kind = Literal["receipt", "payment", "clear_payment", "platform_payout"]
Confidence = Literal["exact", "possible"]
EXACT: Confidence = "exact"
POSSIBLE: Confidence = "possible"
CONFIDENCE_LABELS: dict[str, str] = {EXACT: "對得上", POSSIBLE: "可能是，請確認"}
# 已登錄的單據和明細的日期最多相差幾天
CLEAR_DAYS = 3

DOC_NO_RE = re.compile(r"(?<![A-Z0-9])[A-Z]{2}-\d{6}-\d{4,}(?!\d)", re.ASCII)
INVOICE_RE = re.compile(r"(?<![A-Z0-9])[A-Z]{2}\d{8}(?!\d)", re.ASCII)

BANK = "bank"
POSTED = "posted"


@dataclass(frozen=True)
class Suggestion:
    kind: Kind
    confidence: Confidence
    open_item_ids: list[uuid.UUID]
    payment_id: uuid.UUID | None
    statement_id: uuid.UUID | None
    reason: str
    # 確認後會做的事（畫面照登）；空白時依種類與項目組出
    label: str = ""
    # clear_payment 要對上的單據種類（`acc_payment`、`acc_expense`、`acc_receipt`）
    doc_kind: str | None = field(default=None)

    def key(self) -> tuple[str, frozenset[uuid.UUID], uuid.UUID | None, uuid.UUID | None]:
        return (self.kind, frozenset(self.open_item_ids), self.payment_id, self.statement_id)


RuleFn = Callable[[Session, uuid.UUID, BankLineRow], list[Suggestion]]
_RULES: dict[int, RuleFn] = {}


def register_rule(order: int, fn: RuleFn) -> None:
    _RULES[order] = fn


def unregister_rule(order: int) -> None:
    _RULES.pop(order, None)


# --- 共用 -------------------------------------------------------------------------------------


def deposit(line: BankLineRow) -> bool:
    return line.amount > 0


def candidate_items(db: Session, company_id: uuid.UUID, line: BankLineRow) -> list[OpenItemRow]:
    """這筆明細可以沖的未沖項目：存入是客戶、通路的應收（借方項目），支出是供應商或沒有往來
    對象的應付（貸方項目）。"""
    stmt = select(OpenItemRow).where(
        OpenItemRow.company_id == company_id,
        OpenItemRow.status == core.OPEN,
        OpenItemRow.amount > OpenItemRow.settled_amount,
    )
    if deposit(line):
        stmt = stmt.where(
            OpenItemRow.side == core.RECEIVABLE,
            OpenItemRow.dc == "debit",
            OpenItemRow.party_kind.in_(("customer", "channel")),  # type: ignore[union-attr]
        )
    else:
        stmt = stmt.where(
            OpenItemRow.side == core.PAYABLE,
            OpenItemRow.dc == "credit",
            (OpenItemRow.party_kind == "supplier") | OpenItemRow.party_kind.is_(None),  # type: ignore[union-attr]
        )
    stmt = stmt.order_by(OpenItemRow.doc_date, OpenItemRow.created_at, OpenItemRow.id)
    return list(db.execute(stmt).scalars())


def item_no(item: OpenItemRow) -> str:
    return item.doc_no or item.invoice_no or slash_date(item.doc_date)


def _party(db: Session, company_id: uuid.UUID, item: OpenItemRow) -> str:
    if item.party_kind is None or item.party_id is None:
        return "其他"
    name = display.party_names(db, company_id, {(item.party_kind, item.party_id)}).get(
        (item.party_kind, item.party_id)
    )
    return f"{PARTY_KIND_LABELS.get(item.party_kind, '')} {name or ''}".strip()


def settle_label(items: list[OpenItemRow], incoming: bool) -> str:
    nos = "、".join(item_no(i) for i in items)
    return f"沖銷 {nos} 的應收帳款" if incoming else f"付清 {nos} 的應付帳款"


def _settle(
    line: BankLineRow, items: list[OpenItemRow], confidence: Confidence, reason: str
) -> Suggestion:
    incoming = deposit(line)
    return Suggestion(
        kind="receipt" if incoming else "payment",
        confidence=confidence,
        open_item_ids=[i.id for i in items],
        payment_id=None,
        statement_id=None,
        reason=reason,
        label=settle_label(items, incoming),
    )


def _open(item: OpenItemRow) -> int:
    return item.amount - item.settled_amount


def _amount_sets(
    line: BankLineRow,
    hits: list[OpenItemRow],
    reason: Callable[[list[OpenItemRow]], str],
) -> list[Suggestion]:
    """金額相同的單筆各一個建議；沒有單筆相同時，同一個往來對象的項目合計相同就一個建議。"""
    amount = abs(line.amount)
    singles = [i for i in hits if _open(i) == amount]
    if singles:
        return [_settle(line, [i], EXACT, reason([i])) for i in singles]
    by_party: dict[tuple[str | None, uuid.UUID | None], list[OpenItemRow]] = {}
    for item in hits:
        by_party.setdefault((item.party_kind, item.party_id), []).append(item)
    return [
        _settle(line, group, EXACT, reason(group))
        for group in by_party.values()
        if len(group) > 1 and sum(_open(i) for i in group) == amount
    ]


# --- 規則 -------------------------------------------------------------------------------------


def _tokens(line: BankLineRow) -> tuple[set[str], set[str]]:
    text = unicodedata.normalize("NFKC", f"{line.summary or ''} {line.memo or ''}").upper()
    return set(DOC_NO_RE.findall(text)), set(INVOICE_RE.findall(text))


def rule_doc_numbers(db: Session, company_id: uuid.UUID, line: BankLineRow) -> list[Suggestion]:
    doc_nos, invoices = _tokens(line)
    if not doc_nos and not invoices:
        return []
    items = candidate_items(db, company_id, line)
    shipped = sources.shipment_invoice_nos(
        db, company_id, [i.doc_id for i in items if i.doc_id is not None]
    )

    def token(item: OpenItemRow) -> str | None:
        if item.doc_no in doc_nos:
            return item.doc_no
        if item.invoice_no in invoices:
            return item.invoice_no
        number = shipped.get(item.doc_id) if item.doc_id is not None else None
        return number if number in invoices else None

    hits = [i for i in items if token(i) is not None]

    def reason(group: list[OpenItemRow]) -> str:
        written = "、".join(sorted({t for i in group if (t := token(i)) is not None}))
        nos = "、".join(item_no(i) for i in group)
        return (
            f"摘要或備註寫了 {written}，對到{_party(db, company_id, group[0])}的 {nos}，"
            f"金額 {yuan(abs(line.amount))} 元相同"
        )

    return _amount_sets(line, hits, reason)


def rule_counterparty(db: Session, company_id: uuid.UUID, line: BankLineRow) -> list[Suggestion]:
    parties = set(
        sources.parties_by_account(db, company_id, digits_only(line.counterparty_account or ""))
    )
    if not parties:
        return []
    hits = [i for i in candidate_items(db, company_id, line) if i.party_id in parties]
    amount = abs(line.amount)
    same = sum(1 for i in hits if _open(i) == amount)

    def reason(group: list[OpenItemRow]) -> str:
        who = _party(db, company_id, group[0])
        nos = "、".join(item_no(i) for i in group)
        text = f"對方帳號是{who}登記的銀行帳號，{nos} 的金額 {yuan(amount)} 元相同"
        if same > 1:
            text += f"；{who}有 {same} 筆一樣金額的帳款，請選要沖哪一筆"
        return text

    return _amount_sets(line, hits, reason)


def _cleared_ids(db: Session, company_id: uuid.UUID, kind: str) -> set[uuid.UUID]:
    stmt = select(BankLineRow.matched_id).where(
        BankLineRow.company_id == company_id, BankLineRow.matched_kind == kind
    )
    return {i for i in db.execute(stmt).scalars() if i is not None}


def rule_recorded_docs(db: Session, company_id: uuid.UUID, line: BankLineRow) -> list[Suggestion]:
    since = line.txn_date - timedelta(days=CLEAR_DAYS)
    until = line.txn_date + timedelta(days=CLEAR_DAYS)
    found: list[tuple[str, uuid.UUID, str, object]] = []
    if deposit(line):
        stmt = select(ReceiptRow).where(
            ReceiptRow.workspace_id == company_id,
            ReceiptRow.status == POSTED,
            ReceiptRow.method == BANK,
            ReceiptRow.bank_account_id == line.bank_account_id,
            ReceiptRow.bank_line_id.is_(None),  # type: ignore[union-attr]
            ReceiptRow.amount == line.amount,
            ReceiptRow.doc_date.between(since, until),  # type: ignore[attr-defined]
        )
        found += [("acc_receipt", r.id, r.doc_no, r.doc_date) for r in db.execute(stmt).scalars()]
    else:
        pay = select(PaymentRow).where(
            PaymentRow.workspace_id == company_id,
            PaymentRow.status == POSTED,
            PaymentRow.method == BANK,
            PaymentRow.bank_account_id == line.bank_account_id,
            PaymentRow.bank_line_id.is_(None),  # type: ignore[union-attr]
            PaymentRow.amount + PaymentRow.fee == -line.amount,
            PaymentRow.doc_date.between(since, until),  # type: ignore[attr-defined]
        )
        found += [("acc_payment", r.id, r.doc_no, r.doc_date) for r in db.execute(pay).scalars()]
        spent = select(ExpenseRow).where(
            ExpenseRow.workspace_id == company_id,
            ExpenseRow.status == POSTED,
            ExpenseRow.pay_from == BANK,
            ExpenseRow.bank_account_id == line.bank_account_id,
            ExpenseRow.bank_line_id.is_(None),  # type: ignore[union-attr]
            ExpenseRow.amount == -line.amount,
            ExpenseRow.doc_date.between(since, until),  # type: ignore[attr-defined]
        )
        found += [("acc_expense", r.id, r.doc_no, r.doc_date) for r in db.execute(spent).scalars()]
    out: list[Suggestion] = []
    cleared: dict[str, set[uuid.UUID]] = {}
    for kind, doc_id, doc_no, doc_date in found:
        if doc_id in cleared.setdefault(kind, _cleared_ids(db, company_id, kind)):
            continue
        linked = links.linked_doc(kind)
        noun = linked.noun if linked is not None else "單據"
        out.append(
            Suggestion(
                kind="clear_payment",
                confidence=EXACT,
                open_item_ids=[],
                payment_id=doc_id,
                statement_id=None,
                reason=(
                    f"{noun} {doc_no} 已經登錄：同一個帳戶、金額 {yuan(abs(line.amount))} 元相同，"
                    f"日期 {slash_date(doc_date)} 和交易日相差 {CLEAR_DAYS} 天內"  # type: ignore[arg-type]
                ),
                label=f"對上{noun} {doc_no}",
                doc_kind=kind,
            )
        )
    return out


def rule_unique_amount(db: Session, company_id: uuid.UUID, line: BankLineRow) -> list[Suggestion]:
    amount = abs(line.amount)
    same = [i for i in candidate_items(db, company_id, line) if _open(i) == amount]
    if len(same) != 1 or same[0].doc_date > line.txn_date:
        return []
    item = same[0]
    what = "應收" if deposit(line) else "應付"
    reason = (
        f"全公司只有{_party(db, company_id, item)}的 {item_no(item)} 是 {yuan(amount)} 元的{what}"
        "帳款，但明細上沒有單號或帳號可以確認，請確認是不是這一筆"
    )
    return [_settle(line, [item], POSSIBLE, reason)]


register_rule(10, rule_doc_numbers)
register_rule(30, rule_counterparty)
register_rule(40, rule_recorded_docs)
register_rule(50, rule_unique_amount)


# --- 執行與存放 -------------------------------------------------------------------------------


def suggest(db: Session, company_id: uuid.UUID, line: BankLineRow) -> list[tuple[int, Suggestion]]:
    """依序執行所有規則；同樣的建議只留第一個，有 `exact` 時不列 `possible`。"""
    out: list[tuple[int, Suggestion]] = []
    seen: set[tuple[str, frozenset[uuid.UUID], uuid.UUID | None, uuid.UUID | None]] = set()
    for order in sorted(_RULES):
        for s in _RULES[order](db, company_id, line):
            if s.key() in seen:
                continue
            seen.add(s.key())
            out.append((order, s))
    if any(s.confidence == EXACT for _, s in out):
        out = [(o, s) for o, s in out if s.confidence == EXACT]
    return out


def clear(db: Session, company_id: uuid.UUID, line_ids: list[uuid.UUID]) -> None:
    if line_ids:
        db.execute(
            delete(BankSuggestionRow).where(
                BankSuggestionRow.company_id == company_id,  # type: ignore[arg-type]
                BankSuggestionRow.line_id.in_(line_ids),  # type: ignore[attr-defined]
            )
        )


def run(ctx: CommandContext, lines: list[BankLineRow]) -> int:
    """重新計算這些明細的建議（整批取代），回傳建議筆數。被草稿占用或已經處理的明細清空。"""
    return run_db(ctx.db, ctx.require_workspace().id, ctx.now, lines)


def run_db(db: Session, company_id: uuid.UUID, now: datetime, lines: list[BankLineRow]) -> int:
    """`run` 不經命令環境的版本。"""
    clear(db, company_id, [line.id for line in lines])
    reserved = links.reserved_by(db, company_id, [line.id for line in lines])
    total = 0
    for line in lines:
        if line.status != UNMATCHED or line.id in reserved:
            continue
        for order, s in suggest(db, company_id, line):
            db.add(
                BankSuggestionRow(
                    company_id=company_id,
                    id=uuid.uuid4(),
                    line_id=line.id,
                    rule_order=order,
                    kind=s.kind,
                    confidence=s.confidence,
                    open_item_ids=[str(i) for i in s.open_item_ids],
                    doc_kind=s.doc_kind or ("acc_payment" if s.kind == "clear_payment" else None),
                    doc_id=s.payment_id,
                    statement_id=s.statement_id,
                    label=s.label or s.reason,
                    reason=s.reason,
                    created_at=now,
                )
            )
            total += 1
    db.flush()
    return total


def targets(row: BankSuggestionRow) -> set[str]:
    """建議確認後會用掉的對象（未沖項目、已登錄的單據、撥款資料）；兩個建議的對象有交集時，
    確認其中一個就會讓另一個失效。"""
    out = {f"item:{i}" for i in row.open_item_ids}
    if row.doc_id is not None:
        out.add(f"doc:{row.doc_kind}:{row.doc_id}")
    if row.statement_id is not None:
        out.add(f"payout:{row.statement_id}")
    return out


def preselected(rows: list[BankSuggestionRow], order: dict[uuid.UUID, int]) -> set[uuid.UUID]:
    """可以預設勾選的建議：它的每個對象，都是在同一份對帳單（`order` 是明細 → 先後）裡最早
    指到這個對象的那一筆明細。例如兩筆存入都對到同一張發票時，只有前一筆預設勾選，整批確認
    不會因為第二筆過時而失敗。"""
    first: dict[str, tuple[int, uuid.UUID]] = {}
    for row in rows:
        key = (order.get(row.line_id, 0), row.line_id)
        for target in targets(row):
            if target not in first or key < first[target]:
                first[target] = key
    return {r.id for r in rows if all(first[t][1] == r.line_id for t in targets(r))}


def shared_targets(rows: list[BankSuggestionRow]) -> set[str]:
    """同一份對帳單裡，被兩筆以上明細的建議指到的對象。"""
    owners: dict[str, set[uuid.UUID]] = {}
    for row in rows:
        for target in targets(row):
            owners.setdefault(target, set()).add(row.line_id)
    return {t for t, lines in owners.items() if len(lines) > 1}


def _rerun_one(ctx: CommandContext, line: BankLineRow) -> None:
    run(ctx, [line])


links.register_released(_rerun_one)
