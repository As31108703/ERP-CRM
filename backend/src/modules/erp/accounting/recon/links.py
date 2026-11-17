"""收款、付款、費用單的 `bank_line_id`（T17-I2 裁決）：一筆銀行明細最多只對到一張沒有作廢的
收款、付款或費用單。

- 單據模組匯入時以 `register_doc(kind, model, path, noun)` 登記（這裡不 import 單據模組）；
- `check(ctx, line_id, …)`：建立與確認時都檢查。明細要存在（否則 404 `record_missing`）、
  還沒對上也沒忽略、沒有被另一張沒作廢的單據占用（否則 409 `bank_line_taken`），單據要是
  銀行帳戶的錢、同一個帳戶、同方向、金額相同（否則 409 `bank_line_mismatch`）。單據的銀行
  金額由呼叫端算好：收款是 `amount`（實收）、付款是 `amount + fee`、費用是 `amount`；
  存入為正、支出為負，與明細相同。明細列以 `FOR UPDATE` 鎖住，同時開兩張單據會依序檢查。
- 草稿占用明細（明細的動作只剩「開啟草稿」、沒有比對建議，確認建議、處理、忽略都 409
  `bank_line_taken`）；單據確認時 `mark_matched` 把明細標為對上；作廢已確認的單據時
  `release` 把明細放回「還沒對上」，並請比對模組重新比對這一筆（`register_released`）。
- `reserved_by(db, company_id, line_ids)`：占用明細的單據（輸出與命令共用）。
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlmodel import Session

from src.core.problem import Problem
from src.modules.erp.accounting.coa.entity import AccBankAccountRow
from src.modules.erp.accounting.recon.entity import (
    MATCHED,
    UNMATCHED,
    BankLineRow,
    BankSuggestionRow,
)
from src.modules.erp.accounting.voucher.messages import yuan
from src.platform.context import CommandContext

VOIDED = "voided"


@dataclass(frozen=True)
class LinkedDoc:
    kind: str
    model: Any
    # 單據頁的路徑前綴（例如 `/erp/money/receipts`），明細的「開啟草稿」連到 `{path}/{id}`
    path: str
    noun: str


@dataclass(frozen=True)
class Reservation:
    doc: LinkedDoc
    doc_id: uuid.UUID
    doc_no: str
    status: str

    @property
    def to(self) -> str:
        return f"{self.doc.path}/{self.doc_id}"


_DOCS: dict[str, LinkedDoc] = {}
_RELEASED: list[Callable[[CommandContext, BankLineRow], None]] = []


def register_doc(kind: str, model: Any, path: str, noun: str) -> None:
    _DOCS[kind] = LinkedDoc(kind, model, path, noun)


def linked_doc(kind: str) -> LinkedDoc | None:
    return _DOCS.get(kind)


def register_released(fn: Callable[[CommandContext, BankLineRow], None]) -> None:
    """明細被放回「還沒對上」之後要做的事（比對模組登記重新比對）。"""
    if fn not in _RELEASED:
        _RELEASED.append(fn)


def taken(message: str) -> Problem:
    return Problem(409, "bank_line_taken", message)


def mismatch(message: str) -> Problem:
    return Problem(409, "bank_line_mismatch", message)


def line_missing() -> Problem:
    return Problem(404, "record_missing", "找不到這筆銀行明細，可能不屬於這家公司")


def lock_line(ctx: CommandContext, line_id: object) -> BankLineRow:
    """本公司的銀行明細，加 `FOR NO KEY UPDATE`（明細的主鍵不會改，不必擋別的交易寫建議表時的
    外鍵檢查）；找不到 404 `record_missing`。"""
    try:
        key = line_id if isinstance(line_id, uuid.UUID) else uuid.UUID(str(line_id))
    except ValueError:
        raise line_missing() from None
    company_id = ctx.require_workspace().id
    stmt = (
        select(BankLineRow)
        .where(BankLineRow.company_id == company_id, BankLineRow.id == key)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    line = ctx.db.execute(stmt).scalars().first()
    if line is None:
        raise line_missing()
    return line


def reserved_by(
    db: Session,
    company_id: uuid.UUID,
    line_ids: list[uuid.UUID],
    *,
    exclude: tuple[str, uuid.UUID | None] | None = None,
) -> dict[uuid.UUID, Reservation]:
    """沒有作廢、帶著這些 `bank_line_id` 的單據（明細 id → 單據）。`exclude` 是（種類, id）：
    不算這張單據自己。"""
    out: dict[uuid.UUID, Reservation] = {}
    if not line_ids:
        return out
    for doc in _DOCS.values():
        m = doc.model
        stmt = select(m).where(
            m.workspace_id == company_id,
            m.bank_line_id.in_(line_ids),
            m.status != VOIDED,
        )
        if exclude is not None and exclude[0] == doc.kind and exclude[1] is not None:
            stmt = stmt.where(m.id != exclude[1])
        for row in db.execute(stmt.order_by(m.created_at)).scalars():
            out.setdefault(row.bank_line_id, Reservation(doc, row.id, row.doc_no, row.status))
    return out


def ensure_free(ctx: CommandContext, line: BankLineRow) -> None:
    """處理明細的命令（確認建議、處理、忽略）之前：明細還沒對上，也沒有單據草稿占用。"""
    company_id = ctx.require_workspace().id
    if line.status != UNMATCHED:
        raise taken(_done_text(line))
    found = reserved_by(ctx.db, company_id, [line.id]).get(line.id)
    if found is not None:
        raise taken(
            f"這筆銀行明細已經開了{found.doc.noun} {found.doc_no}（草稿），"
            f"請開那張{found.doc.noun}確認或作廢後再處理"
        )


def _done_text(line: BankLineRow) -> str:
    if line.status == MATCHED:
        what = f"對上 {line.matched_doc_no}" if line.matched_doc_no else "對上了"
        return f"這筆銀行明細已經{what}，不用再處理"
    return "這筆銀行明細已經忽略了，不用再處理"


def _account_name(db: Session, company_id: uuid.UUID, bank_id: uuid.UUID) -> str:
    row = db.get(AccBankAccountRow, {"company_id": company_id, "id": bank_id})
    return row.display_name if row is not None else "這個銀行帳戶"


def check(
    ctx: CommandContext,
    line_id: object,
    *,
    kind: str,
    doc_id: uuid.UUID | None,
    bank_method: bool,
    bank_account_id: uuid.UUID | None,
    movement: int,
    fee: int = 0,
) -> BankLineRow:
    """單據（建立或確認時）能不能對到這筆明細；可以時回傳加鎖的明細。`movement` 是單據的
    銀行金額（存入為正、支出為負），`fee` 只用在說明（付款的匯費）。"""
    line = lock_line(ctx, line_id)
    company_id = ctx.require_workspace().id
    if line.status != UNMATCHED:
        raise taken(_done_text(line))
    other = reserved_by(ctx.db, company_id, [line.id], exclude=(kind, doc_id)).get(line.id)
    if other is not None:
        raise taken(
            f"這筆銀行明細已經有{other.doc.noun} {other.doc_no} 在對它了，"
            f"請開那張{other.doc.noun}繼續處理，或先把它作廢"
        )
    name = _account_name(ctx.db, company_id, line.bank_account_id)
    if not bank_method or bank_account_id is None:
        raise mismatch(f"這筆銀行明細是「{name}」進出的錢，方式要選「匯款」並選「{name}」")
    if bank_account_id != line.bank_account_id:
        raise mismatch(f"這筆銀行明細是「{name}」的，單據要選同一個銀行帳戶「{name}」")
    if (movement > 0) != (line.amount > 0):
        if line.amount > 0:
            raise mismatch("這筆銀行明細是存入的錢，只能開收款單對它")
        raise mismatch("這筆銀行明細是付出去的錢，只能開付款單或費用單對它")
    if movement != line.amount:
        if line.amount > 0:
            raise mismatch(
                f"這筆銀行明細存入 {yuan(line.amount)} 元，收款金額要相同"
                f"（現在是 {yuan(movement)} 元）"
            )
        out = -movement
        if fee:
            raise mismatch(
                f"這筆銀行明細支出 {yuan(-line.amount)} 元，付款金額加匯費要等於它"
                f"（現在是 {yuan(out - fee)} + {yuan(fee)} = {yuan(out)} 元）。"
                "有匯費時，請把付款金額減掉匯費"
            )
        raise mismatch(
            f"這筆銀行明細支出 {yuan(-line.amount)} 元，金額要相同（現在是 {yuan(out)} 元）"
        )
    return line


def mark_matched(
    ctx: CommandContext,
    line: BankLineRow,
    *,
    kind: str,
    doc_id: uuid.UUID,
    doc_no: str | None,
    voucher_id: uuid.UUID | None,
    note: str | None = None,
) -> None:
    """明細標為對上這張單據（或傳票）；它的比對建議一併清除。"""
    line.status = MATCHED
    line.matched_kind = kind
    line.matched_id = doc_id
    line.matched_doc_no = doc_no
    line.voucher_id = voucher_id
    line.note = note
    line.row_version += 1
    line.updated_at = ctx.now
    ctx.db.add(line)
    ctx.db.execute(
        BankSuggestionRow.__table__.delete().where(  # type: ignore[attr-defined]
            BankSuggestionRow.company_id == line.company_id,
            BankSuggestionRow.line_id == line.id,
        )
    )
    ctx.db.flush()


def release(ctx: CommandContext, kind: str, doc_id: uuid.UUID) -> None:
    """作廢已確認的單據：對上它的明細放回「還沒對上」，再重新比對這一筆。"""
    company_id = ctx.require_workspace().id
    stmt = (
        select(BankLineRow)
        .where(
            BankLineRow.company_id == company_id,
            BankLineRow.matched_kind == kind,
            BankLineRow.matched_id == doc_id,
        )
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    for line in list(ctx.db.execute(stmt).scalars()):
        line.status = UNMATCHED
        line.matched_kind = None
        line.matched_id = None
        line.matched_doc_no = None
        line.voucher_id = None
        line.note = None
        line.row_version += 1
        line.updated_at = ctx.now
        ctx.db.add(line)
        ctx.db.flush()
        for fn in _RELEASED:
            fn(ctx, line)
