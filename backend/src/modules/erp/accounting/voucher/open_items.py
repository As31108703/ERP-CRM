"""未沖項目與沖帳配對（細部設計 §5.6）。

- 過帳時（`create_for_lines`）：記到 `open_items=True` 角色科目的每一列明細建立一個未沖項目，
  方向（`dc`）同明細；應收、預付類為 `receivable`，應付、預收、其他應付為 `payable`。開帳傳票
  （`kind == "opening"`）不建立（期初項目由期初的 Task 另外建立）。沖回傳票的明細：原明細有
  未沖項目時，先建立反方向的項目，再以 `match` 沖掉原項目剩下的未沖金額，超過的部分留在新項目
  上（例如已收一部分款的應收被沖回，多出的部分成為客戶的貸方項目）。沖回造成的結清不是收款：
  項目變成 `settled` 時寫入 `arap.open_item_reversed {open_item_id, source_doc_kind, source_doc_id,
  voucher_id}`（`voucher_id` 是沖回傳票），不寫 `arap.open_item_settled`。
- `match(ctx, debit_item_id, credit_item_id, amount, *, source_kind, source_id, matched_on=None,
  period=None)`：兩個項目依 id 排序加列鎖；同公司、同科目、同往來對象、一借一貸，`amount > 0`
  且不超過兩邊的未沖金額，否則 409 `settlement_exceeds_open`（項目不相配時 422
  `payload_invalid`）。項目變成 `settled`（收付款結清）時寫入事件 `arap.open_item_settled`
  （`occurred_on` 是沖帳日）。
- `unmatch(ctx, match_id)`：填 `voided_at`，項目變回 `open` 時寫入 `arap.open_item_reopened`
  （`occurred_on` 是命令時間的台北日期）。沖回造成的配對不能取消（要恢復請重新開傳票）。
  項目的單據已經沖回時，重新打開的金額先與沖回傳票同一列產生、還沒沖完的項目再配對（沖回的
  配對，日期是沖回傳票與被取消配對中較晚的那一個）；再配對後仍是 `settled` 的項目不寫
  `reopened`（Task 4 R-M2：收款單在原單據沖回之後作廢）。項目與沖回對象一起依 id 排序加鎖。
  沖回對象由傳票明細本身推得（`_reversal_links`：沖回傳票與原傳票逐列對應，同一個 `seq`），
  不靠沖回配對：原項目在沖回時已經被收款沖完、沒有留下沖回配對時也找得到（Task 13 端到端：
  出貨 → 收款 → 出貨單作廢 → 收款單作廢，最後不留下互相抵銷的兩筆未沖項目）。
- `has_active_matches(db, company_id, item_ids)`：項目有沒有未取消的配對（調整傳票時檢查）；
  `lock_items(db, company_id, ids)`：依 id 排序加列鎖（與沖帳同一個順序）；
  `reversal_counterparts(ctx, company_id, ids)`：項目的沖回對象（一起加鎖用）。
沖帳記在的總帳期間（`period`，預設沖帳日的月份；沖回決算調整期的傳票時是 `yyyy13`）不能已鎖定；
取消沖帳時檢查原配對記在的期間（`periods.guard`）。
"""

import uuid
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import select, text
from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem
from src.modules.erp.accounting.coa import roles
from src.modules.erp.accounting.coa import service as coa
from src.modules.erp.accounting.voucher import messages, periods
from src.modules.erp.accounting.voucher.entity import (
    ItemMatchRow,
    OpenItemRow,
    VoucherLineRow,
    VoucherRow,
)
from src.platform import events
from src.platform.context import CommandContext

RECEIVABLE = "receivable"
PAYABLE = "payable"
OPEN = "open"
SETTLED = "settled"
# 角色 → 未沖項目的方向（應收、預付類的正常餘額在借方；應付、預收、其他應付在貸方）
SETTLED_EVENT = "arap.open_item_settled"
REOPENED_EVENT = "arap.open_item_reopened"
REVERSED_EVENT = "arap.open_item_reversed"
REVERSAL_SOURCE = "reversal"


def side_of(role: str) -> str:
    return RECEIVABLE if roles.ROLES[role].normal_side == "debit" else PAYABLE


def open_item_roles(db: Session, company_id: uuid.UUID) -> dict[uuid.UUID, str]:
    """科目 id → 未沖項目的方向（身上有 `open_items=True` 角色的科目）。"""
    out: dict[uuid.UUID, str] = {}
    for role, account_id in coa.role_map(db, company_id).items():
        if roles.ROLES[role].open_items:
            out.setdefault(account_id, side_of(role))
    return out


def _doc_ref(voucher: VoucherRow) -> tuple[str, uuid.UUID, str | None]:
    if voucher.source_doc_kind is not None and voucher.source_doc_id is not None:
        return voucher.source_doc_kind, voucher.source_doc_id, voucher.source_doc_no
    return "acc_voucher", voucher.id, voucher.doc_no


def create_for_lines(
    ctx: CommandContext,
    voucher: VoucherRow,
    lines: list[VoucherLineRow],
    *,
    reversed_items: dict[int, uuid.UUID] | None = None,
) -> None:
    """過帳時建立未沖項目並寫回明細的 `open_item_id`。`reversed_items` 是沖回傳票每一列
    （`seq`）對應的原項目；沖回傳票只對原本有項目的明細建立項目。"""
    if voucher.kind == messages.OPENING:
        return
    company_id = voucher.company_id
    sides = open_item_roles(ctx.db, company_id)
    doc_kind, doc_id, doc_no = _doc_ref(voucher)
    # 沖回：原項目一次依 id 排序加列鎖（與收付款的沖帳同一個順序，避免死結），剩下的金額才準
    priors = _lock(ctx.db, company_id, list(reversed_items.values())) if reversed_items else {}
    for line in lines:
        prior: OpenItemRow | None = None
        if reversed_items is not None:
            original = reversed_items.get(line.seq)
            if original is None:
                continue
            # 方向沿用原項目（原科目的角色之後被移走也一樣）
            prior = priors[original]
            side = prior.side
        else:
            found = sides.get(line.account_id)
            if found is None:
                continue
            side = found
        amount = line.debit or line.credit
        item = OpenItemRow(
            company_id=company_id,
            id=uuid.uuid4(),
            account_id=line.account_id,
            side=side,
            dc="debit" if line.debit > 0 else "credit",
            party_kind=line.party_kind,
            party_id=line.party_id,
            origin_voucher_line_id=line.id,
            doc_kind=doc_kind,
            doc_id=doc_id,
            doc_no=doc_no,
            invoice_no=line.invoice_no,
            channel_order_no=line.channel_order_no,
            doc_date=voucher.voucher_date,
            due_date=line.due_date,
            amount=amount,
            settled_amount=0,
            original_amount=amount,
            status=OPEN,
            created_at=ctx.now,
        )
        ctx.db.add(item)
        ctx.db.flush()
        line.open_item_id = item.id
        ctx.db.add(line)
        if prior is not None:
            remaining = prior.open_amount
            if remaining > 0:
                pair = (prior.id, item.id) if prior.dc == "debit" else (item.id, prior.id)
                _match(
                    ctx,
                    pair[0],
                    pair[1],
                    min(remaining, amount),
                    source_kind=REVERSAL_SOURCE,
                    source_id=str(voucher.id),
                    matched_on=voucher.voucher_date,
                    period=voucher.period,
                    reversal_voucher_id=voucher.id,
                )
    ctx.db.flush()


# --- 沖帳 -------------------------------------------------------------------------------------


def _missing() -> Problem:
    return Problem(404, "record_missing", "找不到這筆未沖項目，可能不屬於這家公司")


def _get(db: Session, company_id: uuid.UUID, item_id: uuid.UUID) -> OpenItemRow:
    row = db.get(OpenItemRow, {"company_id": company_id, "id": item_id})
    if row is None:
        raise _missing()
    return row


def _lock(db: Session, company_id: uuid.UUID, ids: list[uuid.UUID]) -> dict[uuid.UUID, OpenItemRow]:
    stmt = (
        select(OpenItemRow)
        .where(OpenItemRow.company_id == company_id, OpenItemRow.id.in_(sorted(set(ids))))  # type: ignore[attr-defined]
        .order_by(OpenItemRow.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return {row.id: row for row in db.execute(stmt).scalars()}


def lock_items(
    db: Session, company_id: uuid.UUID, ids: list[uuid.UUID]
) -> dict[uuid.UUID, OpenItemRow]:
    return _lock(db, company_id, ids)


def _exceeds(item: OpenItemRow, amount: int, *, document: bool) -> Problem:
    open_ = item.open_amount
    over = amount - open_
    receivable = item.side == RECEIVABLE
    if document:
        message = (
            f"這筆收款要沖 {messages.yuan(amount)} 元，但這張應收只剩 {messages.yuan(open_)} 元"
            f"沒收。多收的 {messages.yuan(over)} 元可以記為預收，下次出貨時抵用。"
            if receivable
            else f"這筆付款要沖 {messages.yuan(amount)} 元，但這張應付只剩 {messages.yuan(open_)}"
            f" 元沒付。多付的 {messages.yuan(over)} 元可以記為預付，下次進貨時抵用。"
        )
    else:
        what = "收款" if receivable else "付款"
        message = (
            f"這筆{what}只剩 {messages.yuan(open_)} 元還沒沖，這次要沖 {messages.yuan(amount)} 元。"
            f"請把沖帳金額改成 {messages.yuan(open_)} 元以內"
        )
    return Problem(
        409,
        "settlement_exceeds_open",
        message,
        detail={"open_item_id": str(item.id), "open_amount": open_, "amount": amount},
    )


def _event_payload(item: OpenItemRow, settled_at: date | None) -> dict[str, Any]:
    return {
        "schema": 1,
        "open_item_id": str(item.id),
        "side": item.side,
        "party_kind": item.party_kind,
        "party_id": str(item.party_id) if item.party_id is not None else None,
        "doc_kind": item.doc_kind,
        "doc_id": str(item.doc_id) if item.doc_id is not None else None,
        "doc_no": item.doc_no,
        "channel_order_no": item.channel_order_no,
        "amount": item.amount,
        "settled_at": settled_at.isoformat() if settled_at is not None else None,
    }


def _doc(item: OpenItemRow) -> events.DocRef | None:
    if item.doc_kind is not None and item.doc_id is not None:
        return events.DocRef(item.doc_kind, item.doc_id, item.doc_no)
    return None


def _emit(ctx: CommandContext, event_type: str, item: OpenItemRow, on: date, settled: bool) -> None:
    payload = _event_payload(item, on if settled else None)
    events.emit(ctx, event_type, _doc(item), payload, occurred_on=on)


def _emit_reversed(ctx: CommandContext, item: OpenItemRow, on: date, voucher_id: uuid.UUID) -> None:
    payload = {
        "schema": 1,
        "open_item_id": str(item.id),
        "source_doc_kind": item.doc_kind,
        "source_doc_id": str(item.doc_id) if item.doc_id is not None else None,
        "voucher_id": str(voucher_id),
    }
    events.emit(ctx, REVERSED_EVENT, _doc(item), payload, occurred_on=on)


def _today(ctx: CommandContext) -> date:
    return ctx.now.astimezone(clock.TAIPEI).date()


def match(
    ctx: CommandContext,
    debit_item_id: uuid.UUID,
    credit_item_id: uuid.UUID,
    amount: int,
    *,
    source_kind: str,
    source_id: str,
    matched_on: date | None = None,
    period: str | None = None,
) -> int:
    """沖帳配對（收付款、互抵），回傳配對 id。`period` 是沖帳記在的總帳期間（預設沖帳日的月份）。"""
    if source_kind == REVERSAL_SOURCE:
        raise ValueError("沖回的配對由過帳沖回傳票時建立，不能直接呼叫")
    return _match(
        ctx,
        debit_item_id,
        credit_item_id,
        amount,
        source_kind=source_kind,
        source_id=source_id,
        matched_on=matched_on,
        period=period,
        reversal_voucher_id=None,
    )


def _match(
    ctx: CommandContext,
    debit_item_id: uuid.UUID,
    credit_item_id: uuid.UUID,
    amount: int,
    *,
    source_kind: str,
    source_id: str,
    matched_on: date | None,
    period: str | None,
    reversal_voucher_id: uuid.UUID | None,
) -> int:
    company_id = ctx.require_workspace().id
    on = matched_on or _today(ctx)
    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
        raise Problem(422, "payload_invalid", "沖帳金額要大於 0 元")
    if debit_item_id == credit_item_id:
        raise Problem(422, "payload_invalid", "同一筆項目不能自己沖自己")
    locked = _lock(ctx.db, company_id, [debit_item_id, credit_item_id])
    debit, credit = locked.get(debit_item_id), locked.get(credit_item_id)
    if debit is None or credit is None:
        raise _missing()
    if (
        debit.dc != "debit"
        or credit.dc != "credit"
        or debit.account_id != credit.account_id
        or (debit.party_kind, debit.party_id) != (credit.party_kind, credit.party_id)
    ):
        raise Problem(
            422,
            "payload_invalid",
            "這兩筆項目不能互相沖：要是同一個科目、同一個往來對象，而且一筆在借方、一筆在貸方",
        )
    target = period or periods.period_of(on)
    periods.guard(ctx, on, period=target)
    # 原始單據（應收是借方、應付是貸方）先檢查，訊息才會說「這張應收只剩…」
    document, other = (debit, credit) if debit.side == RECEIVABLE else (credit, debit)
    if amount > document.open_amount:
        raise _exceeds(document, amount, document=True)
    if amount > other.open_amount:
        raise _exceeds(other, amount, document=False)
    row = ItemMatchRow(
        company_id=company_id,
        debit_item_id=debit.id,
        credit_item_id=credit.id,
        amount=amount,
        source_kind=source_kind,
        source_id=source_id,
        matched_on=on,
        period=target,
        created_at=ctx.now,
    )
    ctx.db.add(row)
    for item in (debit, credit):
        item.settled_amount += amount
        if item.settled_amount == item.amount:
            item.status = SETTLED
            if reversal_voucher_id is not None:
                _emit_reversed(ctx, item, on, reversal_voucher_id)
            else:
                _emit(ctx, SETTLED_EVENT, item, on, settled=True)
        ctx.db.add(item)
    ctx.db.flush()
    assert row.id is not None
    return row.id


def unmatch(ctx: CommandContext, match_id: int) -> None:
    company_id = ctx.require_workspace().id
    stmt = (
        select(ItemMatchRow)
        .where(ItemMatchRow.company_id == company_id, ItemMatchRow.id == match_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    row = ctx.db.execute(stmt).scalars().first()
    if row is None:
        raise Problem(404, "record_missing", "找不到這筆沖帳紀錄")
    if row.voided_at is not None:
        raise Problem(409, "doc_status", "這筆沖帳已經取消了")
    if row.source_kind == REVERSAL_SOURCE:
        raise Problem(
            409,
            "doc_status",
            "這筆沖帳是沖回傳票產生的，不能取消；要恢復原本的帳請重新開一張傳票",
        )
    today = _today(ctx)
    # 檢查原配對記在的總帳期間（不是今天的月份）
    periods.guard(ctx, row.matched_on, period=row.period)
    # 先找出兩個項目的沖回對象，與這兩個項目一起依 id 排序一次加列鎖（與其他沖帳同一個順序）
    pair_ids = [row.debit_item_id, row.credit_item_id]
    ids = set(pair_ids)
    for item_id in pair_ids:
        ids |= {link.counterpart for link in _reversal_links(ctx, company_id, item_id)}
    locked = _lock(ctx.db, company_id, list(ids))
    row.voided_at = ctx.now
    ctx.db.add(row)
    ctx.db.flush()
    for item in (locked[row.debit_item_id], locked[row.credit_item_id]):
        was_settled = item.status == SETTLED
        item.settled_amount -= row.amount
        item.status = OPEN
        ctx.db.add(item)
        _rematch_reversal(ctx, item, row, locked)
        if was_settled and item.status == OPEN:
            _emit(ctx, REOPENED_EVENT, item, today, settled=False)
        elif not was_settled and item.status == SETTLED:
            _emit_reversed(ctx, item, row.matched_on, _reversal_voucher(ctx, item))
    ctx.db.flush()


def has_active_matches(db: Session, company_id: uuid.UUID, item_ids: list[uuid.UUID]) -> bool:
    """這些項目有沒有未取消的沖帳配對（任何來源，含沖回）。"""
    if not item_ids:
        return False
    stmt = (
        select(ItemMatchRow.id)
        .where(
            ItemMatchRow.company_id == company_id,
            ItemMatchRow.voided_at.is_(None),  # type: ignore[union-attr]
            ItemMatchRow.debit_item_id.in_(item_ids)  # type: ignore[attr-defined]
            | ItemMatchRow.credit_item_id.in_(item_ids),  # type: ignore[attr-defined]
        )
        .limit(1)
    )
    return db.execute(stmt).first() is not None


def reversal_counterparts(
    ctx: CommandContext, company_id: uuid.UUID, item_ids: set[uuid.UUID]
) -> set[uuid.UUID]:
    """這些項目的沖回對象（給呼叫端一次把要動到的項目全部排序加鎖）。"""
    out: set[uuid.UUID] = set()
    for item_id in item_ids:
        out |= {link.counterpart for link in _reversal_links(ctx, company_id, item_id)}
    return out


def _reversal_matches(
    ctx: CommandContext, company_id: uuid.UUID, item_id: uuid.UUID
) -> list[ItemMatchRow]:
    """項目身上未取消的沖回配對（原項目與沖回傳票產生的項目之間）。"""
    stmt = (
        select(ItemMatchRow)
        .where(
            ItemMatchRow.company_id == company_id,
            ItemMatchRow.source_kind == REVERSAL_SOURCE,
            ItemMatchRow.voided_at.is_(None),  # type: ignore[union-attr]
            (ItemMatchRow.debit_item_id == item_id) | (ItemMatchRow.credit_item_id == item_id),
        )
        .order_by(ItemMatchRow.id)
    )
    return list(ctx.db.execute(stmt).scalars())


@dataclass(frozen=True)
class _Link:
    """項目的沖回對象：沖回傳票同一列建立的項目（或反過來，原傳票同一列的項目）。"""

    counterpart: uuid.UUID
    # 沖回傳票
    voucher_id: uuid.UUID
    voucher_date: date
    period: str


# 原傳票的項目 → 沖回傳票同一列的項目；沖回傳票的項目 → 原傳票同一列的項目
_LINKS = text(
    """
    SELECT rl.open_item_id AS counterpart, rv.id AS voucher_id, rv.voucher_date, rv.period
    FROM acc_open_item i
    JOIN acc_voucher_line ol ON ol.company_id = i.company_id AND ol.id = i.origin_voucher_line_id
    JOIN acc_voucher ov ON ov.company_id = ol.company_id AND ov.id = ol.voucher_id
    JOIN acc_voucher rv ON rv.company_id = ov.company_id AND rv.id = ov.reversed_by_voucher_id
    JOIN acc_voucher_line rl ON rl.company_id = rv.company_id AND rl.voucher_id = rv.id
        AND rl.seq = ol.seq
    WHERE i.company_id = :c AND i.id = :i AND rv.status = 'posted'
        AND rl.open_item_id IS NOT NULL
    UNION
    SELECT ol.open_item_id, rv.id, rv.voucher_date, rv.period
    FROM acc_open_item i
    JOIN acc_voucher_line rl ON rl.company_id = i.company_id AND rl.id = i.origin_voucher_line_id
    JOIN acc_voucher rv ON rv.company_id = rl.company_id AND rv.id = rl.voucher_id
    JOIN acc_voucher_line ol ON ol.company_id = rv.company_id
        AND ol.voucher_id = rv.reverses_voucher_id AND ol.seq = rl.seq
    WHERE i.company_id = :c AND i.id = :i AND rv.status = 'posted'
        AND ol.open_item_id IS NOT NULL
    """
)


def _reversal_links(ctx: CommandContext, company_id: uuid.UUID, item_id: uuid.UUID) -> list[_Link]:
    """項目的沖回對象，依沖回日期、傳票排序（見模組說明）。"""
    rows = ctx.db.execute(_LINKS, {"c": company_id, "i": item_id}).all()
    links = [_Link(r.counterpart, r.voucher_id, r.voucher_date, r.period) for r in rows]
    return sorted(links, key=lambda link: (link.voucher_date, str(link.voucher_id)))


def _reversal_voucher(ctx: CommandContext, item: OpenItemRow) -> uuid.UUID:
    found = _reversal_matches(ctx, item.company_id, item.id)
    return uuid.UUID(found[-1].source_id)


def _rematch_reversal(
    ctx: CommandContext,
    item: OpenItemRow,
    voided: ItemMatchRow,
    locked: dict[uuid.UUID, OpenItemRow],
) -> None:
    """取消沖帳後，項目的單據若已經沖回，把重新打開的金額與沖回傳票同一列產生、還沒沖完的項目
    再配對（沖回的配對）。新配對記在沖回傳票與被取消配對之中較晚的日期（與它的期間），該期間
    不能已鎖定。

    例如應收 10,500 收了 4,000 後出貨被沖回（沖回項目剩 4,000），之後收款單作廢：不這樣做，
    客戶身上會留下互相抵銷的一借一貸兩筆未沖項目，原應收也會多一筆「重新打開」的事件。
    應收在沖回前已經全部收完（沖回時沒有留下沖回配對）也一樣。
    沖回對象已在 `unmatch` 一起加鎖（`locked`）；鎖定期間新出現的對象（只有並行時才可能）另外加鎖。
    """
    for link in _reversal_links(ctx, item.company_id, item.id):
        if item.open_amount <= 0:
            return
        other = (
            locked.get(link.counterpart)
            or _lock(ctx.db, item.company_id, [link.counterpart])[link.counterpart]
        )
        amount = min(item.open_amount, other.open_amount)
        if amount <= 0:
            continue
        if link.voucher_date >= voided.matched_on:
            on, period = link.voucher_date, link.period
        else:
            on, period = voided.matched_on, voided.period
        periods.guard(ctx, on, period=period)
        debit, credit = (item, other) if item.dc == "debit" else (other, item)
        ctx.db.add(
            ItemMatchRow(
                company_id=item.company_id,
                debit_item_id=debit.id,
                credit_item_id=credit.id,
                amount=amount,
                source_kind=REVERSAL_SOURCE,
                source_id=str(link.voucher_id),
                matched_on=on,
                period=period,
                created_at=ctx.now,
            )
        )
        for target in (item, other):
            target.settled_amount += amount
            if target.settled_amount == target.amount:
                target.status = SETTLED
            ctx.db.add(target)
        if other.status == SETTLED:
            _emit_reversed(ctx, other, on, link.voucher_id)
