"""銀行明細的人工處理（命令都要 `recon:write`，沒有 `If-Match-Record`；明細以 `FOR UPDATE`
鎖住）。

- `confirm_matches(ctx, statement_id, {suggestion_ids})`（`bank_statement.confirm_matches`）：
  全部或全部不做——任何一個建議已經不在（明細處理過或重新比對過）、帳款的未沖金額變了，
  409 `suggestion_stale`；明細已經處理或被草稿占用 409 `bank_line_taken`；同一筆明細選兩個
  建議 422。`receipt`／`payment` 建立並確認收款或付款單（日期、金額、帳戶帶入明細的，
  `bank_line_id` 連到明細，確認時明細標為對上）；`clear_payment` 只把明細標為對上已登錄的
  單據（不再產生傳票）。其他種類（例如 Task 16 的 `platform_payout`）由 `register_confirm` 登記。
- `resolve_line(ctx, line_id, {action, to_bank_account_id?, channel_account_id?})`
  （`bank_statement.resolve_line`）：直接產生傳票（自動傳票，來源 `acc_bank_line`）並把明細標為
  對上這張傳票。`bank_fee` 借 `bank_fee`／貸銀行；`interest_income` 借銀行／貸 `interest_income`；
  `vat_payment` 借 `vat_payable`／貸銀行；`transfer` 借另一個帳戶、貸本帳戶，另一個帳戶已經
  匯入（或之後匯入）的同額相反、交易日相差 3 天內的明細自動對上同一張傳票
  （`pair_transfers`）。方向不對 409 `bank_line_mismatch`。其他動作由 `register_resolver` 登記。
- `ignore_line(ctx, line_id, {reason})`（`bank_statement.ignore_line`）：原因必填（422
  `reason_required`）。
- `rematch(ctx, statement_id)`（`bank_statement.rematch`）：重新計算還沒對上的明細的建議。
"""

import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from sqlalchemy import select

from src.core.problem import Problem
from src.modules.erp.accounting.arap import cashdoc, payments, receipts
from src.modules.erp.accounting.arap import common as arap_common
from src.modules.erp.accounting.coa.entity import AccBankAccountRow
from src.modules.erp.accounting.coa.service import RoleAccounts
from src.modules.erp.accounting.recon import bank_match, links
from src.modules.erp.accounting.recon.entity import (
    IGNORED,
    MATCHED,
    UNMATCHED,
    BankLineRow,
    BankStatementRow,
    BankSuggestionRow,
)
from src.modules.erp.accounting.voucher import messages, open_items
from src.modules.erp.accounting.voucher import service as voucher_service
from src.modules.erp.accounting.voucher.entity import OpenItemRow, VoucherRow
from src.modules.erp.accounting.voucher.messages import slash_date, yuan
from src.modules.erp.accounting.voucher.service import LineIn, VoucherIn
from src.modules.erp.common import docs
from src.platform.context import CommandContext

VOUCHER_KIND = "acc_voucher"
SOURCE_KIND = "acc_bank_line"
TRANSFER_DAYS = 3
REASON_MAX = 200

# 明細動作的白話（前端照登；`receipt`／`payment`／`expense` 由前端開單據）
ACTION_LABELS: dict[str, str] = {
    "receipt": "這是客戶付款",
    "payment": "這是付給供應商",
    "expense": "這是費用",
    "bank_fee": "銀行手續費",
    "interest_income": "利息收入",
    "vat_payment": "繳營業稅",
    "transfer": "轉到自己的另一個帳戶",
    "platform_payout": "平台撥款",
    "ignore": "忽略",
}
ACTION_HINTS: dict[str, str] = {
    "bank_fee": "會記成銀行手續費（費用），這筆明細就對上了",
    "interest_income": "會記成利息收入，這筆明細就對上了",
    "vat_payment": "會記成繳納營業稅（沖掉應付營業稅），這筆明細就對上了",
    "transfer": "錢還是公司的，只是換一個帳戶放；另一個帳戶匯入對帳單時，那邊的存入會自動對上",
    "ignore": "這筆明細不記帳，也不算在對不上的筆數裡；請寫下原因",
}
DEPOSIT_ACTIONS = ("interest_income",)
WITHDRAWAL_ACTIONS = ("bank_fee", "vat_payment", "transfer")

ConfirmFn = Callable[[CommandContext, BankLineRow, BankSuggestionRow], None]
ResolveFn = Callable[[CommandContext, BankLineRow, dict[str, Any]], None]
_CONFIRM: dict[str, ConfirmFn] = {}
_RESOLVERS: dict[str, ResolveFn] = {}


def register_confirm(kind: str, fn: ConfirmFn) -> None:
    _CONFIRM[kind] = fn


def register_resolver(action: str, fn: ResolveFn) -> None:
    """登記其他處理方式（例如 Task 16 的 `platform_payout`）；登記了才出現在明細的動作上。"""
    _RESOLVERS[action] = fn


def has_resolver(action: str) -> bool:
    return action in _RESOLVERS


def invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


def stale() -> Problem:
    return Problem(
        409,
        "suggestion_stale",
        "對帳建議已經更新（明細可能已經處理過，或帳款有變動），請重新整理後再確認",
    )


def statement_missing() -> Problem:
    return Problem(404, "record_missing", "找不到這份對帳單，可能不屬於這家公司")


def load_statement(ctx: CommandContext, raw: object) -> BankStatementRow:
    try:
        key = raw if isinstance(raw, uuid.UUID) else uuid.UUID(str(raw))
    except ValueError:
        raise statement_missing() from None
    row = ctx.db.get(BankStatementRow, {"company_id": ctx.require_workspace().id, "id": key})
    if row is None:
        raise statement_missing()
    return row


def _ids(raw: object) -> list[uuid.UUID]:
    if not isinstance(raw, list) or not raw:
        raise invalid("請選擇要確認的對帳建議")
    out: list[uuid.UUID] = []
    for value in raw:
        try:
            out.append(uuid.UUID(str(value)))
        except ValueError:
            raise invalid("對帳建議的識別碼格式不正確") from None
    if len(set(out)) != len(out):
        raise invalid("同一個對帳建議只能選一次")
    return out


def _lock_lines(ctx: CommandContext, ids: list[uuid.UUID]) -> dict[uuid.UUID, BankLineRow]:
    """依 id 排序加列鎖（與其他處理明細的命令同一個順序）。"""
    return {i: links.lock_line(ctx, i) for i in sorted(set(ids))}


# --- 確認建議 ---------------------------------------------------------------------------------


def confirm_matches(ctx: CommandContext, statement_id: str, body: dict[str, Any]) -> str:
    if set(body) != {"suggestion_ids"}:
        raise invalid("參數不符：請送出要確認的對帳建議")
    ids = _ids(body["suggestion_ids"])
    statement = load_statement(ctx, statement_id)
    company_id = statement.company_id
    rows = list(
        ctx.db.execute(
            select(BankSuggestionRow).where(
                BankSuggestionRow.company_id == company_id,
                BankSuggestionRow.id.in_(ids),  # type: ignore[attr-defined]
            )
        ).scalars()
    )
    if len(rows) != len(ids):
        raise stale()
    if len({r.line_id for r in rows}) != len(rows):
        raise invalid("同一筆明細只能選一個對帳建議")
    lines = _lock_lines(ctx, [r.line_id for r in rows])
    for line in lines.values():
        if line.statement_id != statement.id:
            raise stale()
        links.ensure_free(ctx, line)
    # 鎖住明細之後再讀一次：建議可能在等鎖的時候被重新比對換掉
    still = {
        r.id
        for r in ctx.db.execute(
            select(BankSuggestionRow).where(
                BankSuggestionRow.company_id == company_id,
                BankSuggestionRow.id.in_(ids),  # type: ignore[attr-defined]
            )
        ).scalars()
    }
    if still != set(ids):
        raise stale()
    for row in sorted(rows, key=lambda r: lines[r.line_id].line_no):
        fn = _CONFIRM.get(row.kind)
        if fn is None:
            raise stale()
        fn(ctx, lines[row.line_id], row)
    return str(statement.id)


def _confirm_settle(ctx: CommandContext, line: BankLineRow, s: BankSuggestionRow) -> None:
    """沖帳款的建議：建立並確認收款單（存入）或付款單（支出）。"""
    company_id = line.company_id
    item_ids = [uuid.UUID(str(i)) for i in s.open_item_ids]
    locked = open_items.lock_items(ctx.db, company_id, item_ids)
    items: list[OpenItemRow] = [locked[i] for i in item_ids if i in locked]
    if len(items) != len(item_ids) or any(i.status != open_items.OPEN for i in items):
        raise stale()
    amount = abs(line.amount)
    if sum(i.amount - i.settled_amount for i in items) != amount:
        raise stale()
    parties = {(i.party_kind, i.party_id) for i in items}
    if len(parties) != 1:
        raise stale()
    party_kind, party_id = parties.pop()
    incoming = line.amount > 0
    spec = receipts.SPEC if incoming else payments.SPEC
    body = {
        "party_kind": party_kind,
        "party_id": str(party_id) if party_id is not None else None,
        "doc_date": line.txn_date.isoformat(),
        "method": arap_common.BANK,
        "amount": amount,
        "fee": 0,
        "allocations": [
            {"open_item_id": str(i.id), "amount": i.amount - i.settled_amount} for i in items
        ],
        "bank_account_id": str(line.bank_account_id),
        "bank_line_id": str(line.id),
        "notes": f"銀行對帳：{slash_date(line.txn_date)} {line.summary or ''}".strip()[:200],
    }
    doc_id = cashdoc.create(ctx, spec, body)
    doc = docs.load(ctx, spec.model, doc_id)
    cashdoc.post(ctx, spec, {}, doc_id, doc.row_version)


def _movement(kind: str, doc: Any) -> int | None:
    """已登錄單據在銀行帳戶的金額（存入為正）；不是從銀行進出的單據為 None。"""
    if kind == receipts.KIND:
        return doc.amount if doc.method == arap_common.BANK else None
    if kind == payments.KIND:
        return -(doc.amount + doc.fee) if doc.method == arap_common.BANK else None
    if getattr(doc, "pay_from", None) == arap_common.BANK and doc.paid == "paid":
        return -doc.amount
    return None


def _confirm_clear(ctx: CommandContext, line: BankLineRow, s: BankSuggestionRow) -> None:
    """已登錄的單據：只把明細標為對上它（單據確認時已經產生傳票）。"""
    linked = links.linked_doc(s.doc_kind or "")
    if linked is None or s.doc_id is None:
        raise stale()
    doc = ctx.db.get(linked.model, {"workspace_id": line.company_id, "id": s.doc_id})
    if doc is None or doc.status != docs.POSTED or doc.bank_account_id != line.bank_account_id:
        raise stale()
    if _movement(linked.kind, doc) != line.amount or doc.bank_line_id is not None:
        raise stale()
    taken = ctx.db.execute(
        select(BankLineRow.id).where(
            BankLineRow.company_id == line.company_id,
            BankLineRow.matched_kind == linked.kind,
            BankLineRow.matched_id == doc.id,
        )
    ).first()
    if taken is not None:
        raise stale()
    voucher = arap_common.posted_voucher(ctx.db, line.company_id, linked.kind, doc.id)
    links.mark_matched(
        ctx,
        line,
        kind=linked.kind,
        doc_id=doc.id,
        doc_no=doc.doc_no,
        voucher_id=voucher.id if voucher is not None else None,
    )


register_confirm("receipt", _confirm_settle)
register_confirm("payment", _confirm_settle)
register_confirm("clear_payment", _confirm_clear)


# --- 直接處理 ---------------------------------------------------------------------------------


def _bank(ctx: CommandContext, bank_id: uuid.UUID) -> AccBankAccountRow:
    row = ctx.db.get(AccBankAccountRow, {"company_id": ctx.require_workspace().id, "id": bank_id})
    if row is None:
        raise links.line_missing()
    return row


def _summary(text: str) -> str:
    return (
        text
        if len(text) <= voucher_service.SUMMARY_MAX
        else text[: voucher_service.SUMMARY_MAX - 1] + "…"
    )


def _post(ctx: CommandContext, line: BankLineRow, summary: str, lines: list[LineIn]) -> VoucherRow:
    voucher_id = voucher_service.create_and_post(
        ctx,
        VoucherIn(
            voucher_date=line.txn_date,
            summary=_summary(summary),
            lines=lines,
            kind=messages.AUTO,
            source_kind=SOURCE_KIND,
            source_id=str(line.id),
        ),
    )
    voucher = voucher_service.load(ctx, voucher_id)
    return voucher


def _direction(line: BankLineRow, action: str) -> None:
    if action in DEPOSIT_ACTIONS and line.amount < 0:
        raise links.mismatch(f"這筆明細是付出去的錢，不能記成「{ACTION_LABELS[action]}」")
    if action in WITHDRAWAL_ACTIONS and line.amount > 0:
        raise links.mismatch(f"這筆明細是存入的錢，不能記成「{ACTION_LABELS[action]}」")


def _memo(line: BankLineRow) -> str:
    return f"銀行明細 {slash_date(line.txn_date)} {line.summary or ''}".strip()[
        : voucher_service.MEMO_MAX
    ]


def _quick(ctx: CommandContext, line: BankLineRow, action: str) -> None:
    role = RoleAccounts(ctx.db, line.company_id)
    bank = _bank(ctx, line.bank_account_id)
    amount = abs(line.amount)
    memo = _memo(line)
    if action == "bank_fee":
        entries = [
            LineIn(account_id=role.get("bank_fee"), debit=amount, memo=memo),
            LineIn(account_id=bank.account_id, credit=amount, memo=memo),
        ]
    elif action == "interest_income":
        entries = [
            LineIn(account_id=bank.account_id, debit=amount, memo=memo),
            LineIn(account_id=role.get("interest_income"), credit=amount, memo=memo),
        ]
    else:
        entries = [
            LineIn(account_id=role.get("vat_payable"), debit=amount, memo=memo),
            LineIn(account_id=bank.account_id, credit=amount, memo=memo),
        ]
    label = ACTION_LABELS[action]
    voucher = _post(
        ctx,
        line,
        f"{label}：{bank.display_name} {slash_date(line.txn_date)} {yuan(amount)} 元",
        entries,
    )
    links.mark_matched(
        ctx,
        line,
        kind=VOUCHER_KIND,
        doc_id=voucher.id,
        doc_no=voucher.doc_no,
        voucher_id=voucher.id,
        note=label,
    )


def _transfer(ctx: CommandContext, line: BankLineRow, body: dict[str, Any]) -> None:
    raw = body.get("to_bank_account_id")
    if raw in (None, ""):
        raise invalid("請選擇轉到哪個帳戶")
    target = arap_common.bank_account(ctx, raw)
    if target.id == line.bank_account_id:
        raise invalid("請選擇另一個帳戶（不能轉給同一個帳戶）")
    source = _bank(ctx, line.bank_account_id)
    amount = abs(line.amount)
    memo = _memo(line)
    voucher = _post(
        ctx,
        line,
        f"轉帳：{source.display_name} 轉到 {target.display_name} "
        f"{slash_date(line.txn_date)} {yuan(amount)} 元",
        [
            LineIn(account_id=target.account_id, debit=amount, memo=memo),
            LineIn(account_id=source.account_id, credit=amount, memo=memo),
        ],
    )
    links.mark_matched(
        ctx,
        line,
        kind=VOUCHER_KIND,
        doc_id=voucher.id,
        doc_no=voucher.doc_no,
        voucher_id=voucher.id,
        note=f"轉到 {target.display_name}",
    )
    line.transfer_to_bank_account_id = target.id
    ctx.db.add(line)
    ctx.db.flush()
    counterpart = _counterpart(ctx, line, voucher.id)
    if counterpart is not None:
        _pair(ctx, counterpart, line, source.display_name)


def resolve_line(ctx: CommandContext, line_id: str, body: dict[str, Any]) -> str:
    if not set(body) <= {"action", "to_bank_account_id", "channel_account_id"}:
        raise invalid("參數不符")
    action = body.get("action")
    if not isinstance(action, str) or not action:
        raise invalid("請選擇這筆明細要怎麼處理")
    line = links.lock_line(ctx, line_id)
    links.ensure_free(ctx, line)
    if action in _RESOLVERS:
        _RESOLVERS[action](ctx, line, body)
        return str(line.id)
    if action not in (*DEPOSIT_ACTIONS, *WITHDRAWAL_ACTIONS):
        raise invalid("不認得這個處理方式")
    _direction(line, action)
    if action == "transfer":
        _transfer(ctx, line, body)
    else:
        if body.get("to_bank_account_id") not in (None, ""):
            raise invalid("只有轉帳要選帳戶")
        _quick(ctx, line, action)
    return str(line.id)


# --- 轉帳的另一邊 -----------------------------------------------------------------------------


def _counterpart(
    ctx: CommandContext, source: BankLineRow, voucher_id: uuid.UUID
) -> BankLineRow | None:
    """另一個帳戶裡同額相反、交易日相差 3 天內、還沒對上也沒被草稿占用的明細（日期最近、
    先匯入的優先）。"""
    assert source.transfer_to_bank_account_id is not None
    used = ctx.db.execute(
        select(BankLineRow.id).where(
            BankLineRow.company_id == source.company_id,
            BankLineRow.bank_account_id == source.transfer_to_bank_account_id,
            BankLineRow.voucher_id == voucher_id,
        )
    ).first()
    if used is not None:
        return None
    stmt = select(BankLineRow).where(
        BankLineRow.company_id == source.company_id,
        BankLineRow.bank_account_id == source.transfer_to_bank_account_id,
        BankLineRow.status == UNMATCHED,
        BankLineRow.amount == -source.amount,
        BankLineRow.txn_date.between(  # type: ignore[attr-defined]
            source.txn_date - timedelta(days=TRANSFER_DAYS),
            source.txn_date + timedelta(days=TRANSFER_DAYS),
        ),
    )
    found = list(ctx.db.execute(stmt).scalars())
    reserved = links.reserved_by(ctx.db, source.company_id, [f.id for f in found])
    found = [f for f in found if f.id not in reserved]
    found.sort(key=lambda f: (abs((f.txn_date - source.txn_date).days), f.seq or 0))
    return found[0] if found else None


def _pair(ctx: CommandContext, line: BankLineRow, source: BankLineRow, from_name: str) -> None:
    locked = links.lock_line(ctx, line.id)
    if locked.status != UNMATCHED:
        return
    links.mark_matched(
        ctx,
        locked,
        kind=VOUCHER_KIND,
        doc_id=source.voucher_id,  # type: ignore[arg-type]
        doc_no=source.matched_doc_no,
        voucher_id=source.voucher_id,
        note=f"從 {from_name} 轉入",
    )


def pair_transfers(ctx: CommandContext, lines: list[BankLineRow]) -> None:
    """新匯入的存入明細：另一個帳戶已經記成「轉到這個帳戶」、同額相反、交易日相差 3 天內，
    而且那張傳票還沒對到這個帳戶的明細時，自動對上同一張傳票。"""
    for line in lines:
        if line.amount <= 0 or line.status != UNMATCHED:
            continue
        stmt = select(BankLineRow).where(
            BankLineRow.company_id == line.company_id,
            BankLineRow.transfer_to_bank_account_id == line.bank_account_id,
            BankLineRow.status == MATCHED,
            BankLineRow.amount == -line.amount,
            BankLineRow.txn_date.between(  # type: ignore[attr-defined]
                line.txn_date - timedelta(days=TRANSFER_DAYS),
                line.txn_date + timedelta(days=TRANSFER_DAYS),
            ),
        )
        sources = sorted(
            ctx.db.execute(stmt).scalars(),
            key=lambda s: (abs((s.txn_date - line.txn_date).days), s.seq or 0),
        )
        for source in sources:
            if source.voucher_id is None:
                continue
            used = ctx.db.execute(
                select(BankLineRow.id).where(
                    BankLineRow.company_id == line.company_id,
                    BankLineRow.bank_account_id == line.bank_account_id,
                    BankLineRow.voucher_id == source.voucher_id,
                )
            ).first()
            if used is not None:
                continue
            _pair(ctx, line, source, _bank(ctx, source.bank_account_id).display_name)
            break


# --- 忽略與重新比對 ---------------------------------------------------------------------------


def ignore_line(ctx: CommandContext, line_id: str, body: dict[str, Any]) -> str:
    if not set(body) <= {"reason"}:
        raise invalid("參數不符")
    reason = body.get("reason")
    text = reason.strip() if isinstance(reason, str) else ""
    if not text:
        raise Problem(422, "reason_required", "請填寫忽略的原因（例如：沖正交易，和另一筆成對）")
    if len(text) > REASON_MAX:
        raise invalid(f"原因最多 {REASON_MAX} 個字")
    line = links.lock_line(ctx, line_id)
    links.ensure_free(ctx, line)
    line.status = IGNORED
    line.note = text
    line.row_version += 1
    line.updated_at = ctx.now
    ctx.db.add(line)
    bank_match.clear(ctx.db, line.company_id, [line.id])
    ctx.db.flush()
    return str(line.id)


def rematch(ctx: CommandContext, statement_id: str, body: dict[str, Any]) -> str:
    if body:
        raise invalid("參數不符")
    statement = load_statement(ctx, statement_id)
    stmt = (
        select(BankLineRow)
        .where(
            BankLineRow.company_id == statement.company_id,
            BankLineRow.statement_id == statement.id,
            BankLineRow.status == UNMATCHED,
        )
        .order_by(BankLineRow.id)
        .with_for_update()
    )
    lines = list(ctx.db.execute(stmt).scalars())
    bank_match.run(ctx, lines)
    return str(statement.id)
