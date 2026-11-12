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
from sqlmodel import Session

from src.core import clock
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
from src.modules.erp.accounting.voucher import corrections, messages, open_items, periods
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
UnresolveFn = Callable[[CommandContext, BankLineRow, str], None]
ResolveFn = Callable[[CommandContext, BankLineRow, dict[str, Any]], None]
# 種類 → (確認, 只檢查不寫入)；檢查在任何寫入之前跑完，過時時以 `stale()` 表示
_CONFIRM: dict[str, tuple[ConfirmFn, ConfirmFn]] = {}
# 對上的種類（`matched_kind`）→ 取消處理（例如 Task 16 的平台撥款）
_UNRESOLVERS: dict[str, UnresolveFn] = {}
_RESOLVERS: dict[str, ResolveFn] = {}


def register_confirm(kind: str, fn: ConfirmFn, check: ConfirmFn | None = None) -> None:
    """登記建議種類的確認；`check` 只檢查建議是否還成立（不成立時拋 `stale()`），在任何寫入
    之前執行，讓過時的建議可以重算後回 409。"""
    _CONFIRM[kind] = (fn, check or (lambda _ctx, _line, _row: None))


def register_unresolver(kind: str, fn: UnresolveFn) -> None:
    """登記對上種類（`matched_kind`）的取消處理；沒有登記的種類不提供「取消處理」。"""
    _UNRESOLVERS[kind] = fn


def register_resolver(action: str, fn: ResolveFn) -> None:
    """登記其他處理方式（例如 Task 16 的 `platform_payout`）；登記了才出現在明細的動作上。"""
    _RESOLVERS[action] = fn


def has_resolver(action: str) -> bool:
    return action in _RESOLVERS


def invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


STALE = "suggestion_stale"


def stale() -> Problem:
    return Problem(
        409,
        STALE,
        "有對帳建議已經過時（明細可能已經處理過，或帳款已經沖掉），系統已經重新比對；"
        "請看重新整理後的建議再確認。之後帳款有變動時，也可以按「重新比對」",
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


def _stale(statement: BankStatementRow) -> Problem:
    """建議已經過時：409，並記下要重算哪份對帳單。重算不在這個命令裡做（命令交易還持有
    列鎖，另開交易寫建議表會和自己互相等待）；路由在命令整個退回之後呼叫 `refresh_after_stale`。"""
    exc = stale()
    exc.refresh_statement = (statement.company_id, statement.id)  # type: ignore[attr-defined]
    return exc


def refresh_after_stale(engine: Any, exc: BaseException) -> None:
    """命令已經退回、連線已經放開之後，用新的交易重算那份對帳單的建議並提交，
    使用者重新整理就看到新的建議。不是過時的錯誤時什麼都不做。"""
    target = getattr(exc, "refresh_statement", None)
    if target is None:
        return
    company_id, statement_id = target
    with Session(engine, expire_on_commit=False) as db:
        lines = list(
            db.execute(
                select(BankLineRow)
                .where(
                    BankLineRow.company_id == company_id,
                    BankLineRow.statement_id == statement_id,
                    BankLineRow.status == UNMATCHED,
                )
                .order_by(BankLineRow.id)  # type: ignore[arg-type]
            ).scalars()
        )
        bank_match.run_db(db, company_id, clock.utcnow(), lines)
        db.commit()


def _lock_docs(ctx: CommandContext, rows: list[BankSuggestionRow]) -> None:
    """已登錄單據的建議：先依（種類, id）排序鎖住單據列，再鎖明細（作廢單據也是先鎖單據、
    再放回明細，加鎖順序相同）。"""
    wanted = sorted({(r.doc_kind or "", r.doc_id) for r in rows if r.doc_id is not None}, key=str)
    for kind, doc_id in wanted:
        linked = links.linked_doc(kind)
        if linked is None:
            continue
        m = linked.model
        ctx.db.execute(
            select(m)
            .where(m.workspace_id == ctx.require_workspace().id, m.id == doc_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )


def confirm_matches(ctx: CommandContext, statement_id: str, body: dict[str, Any]) -> str:
    if set(body) != {"suggestion_ids"}:
        raise invalid("參數不符：請送出要確認的對帳建議")
    ids = _ids(body["suggestion_ids"])
    statement = load_statement(ctx, statement_id)
    company_id = statement.company_id

    def load() -> list[BankSuggestionRow]:
        return list(
            ctx.db.execute(
                select(BankSuggestionRow).where(
                    BankSuggestionRow.company_id == company_id,
                    BankSuggestionRow.id.in_(ids),  # type: ignore[attr-defined]
                )
            ).scalars()
        )

    rows = load()
    if len(rows) != len(ids):
        raise _stale(statement)
    if len({r.line_id for r in rows}) != len(rows):
        raise invalid("同一筆明細只能選一個對帳建議")
    if bank_match.shared_targets(rows):
        raise invalid("選的建議中有兩筆明細要沖同一筆帳款或對上同一張單據，請只選其中一筆")
    _lock_docs(ctx, rows)
    lines = _lock_lines(ctx, [r.line_id for r in rows])
    for line in lines.values():
        if line.statement_id != statement.id:
            raise _stale(statement)
        links.ensure_free(ctx, line)
    # 鎖住明細之後再讀一次：建議可能在等鎖的時候被重新比對換掉
    if {r.id for r in load()} != set(ids):
        raise _stale(statement)
    ordered = sorted(rows, key=lambda r: lines[r.line_id].line_no)
    # 先全部檢查（還沒寫入任何東西）；過時的建議回 409，由路由在命令退回之後重算
    for row in ordered:
        entry = _CONFIRM.get(row.kind)
        if entry is None:
            raise _stale(statement)
        try:
            entry[1](ctx, lines[row.line_id], row)
        except Problem as exc:
            if exc.code == STALE:
                raise _stale(statement) from None
            raise
    for row in ordered:
        _CONFIRM[row.kind][0](ctx, lines[row.line_id], row)
    _rerun_related(ctx, statement, rows)
    return str(statement.id)


def _rerun_related(
    ctx: CommandContext, statement: BankStatementRow, confirmed: list[BankSuggestionRow]
) -> None:
    """確認後，同一份對帳單其他明細指到同樣對象的建議已經不成立：重算那些明細。"""
    used = set().union(*(bank_match.targets(r) for r in confirmed))
    others = list(
        ctx.db.execute(
            select(BankSuggestionRow)
            .join(
                BankLineRow,
                (BankLineRow.company_id == BankSuggestionRow.company_id)
                & (BankLineRow.id == BankSuggestionRow.line_id),
            )
            .where(
                BankSuggestionRow.company_id == statement.company_id,
                BankLineRow.statement_id == statement.id,
                BankLineRow.status == UNMATCHED,
            )
        ).scalars()
    )
    line_ids = sorted({r.line_id for r in others if bank_match.targets(r) & used})
    if line_ids:
        bank_match.run(ctx, [links.lock_line(ctx, i) for i in line_ids])


def _settle_items(
    ctx: CommandContext, line: BankLineRow, s: BankSuggestionRow
) -> list[OpenItemRow]:
    company_id = line.company_id
    item_ids = [uuid.UUID(str(i)) for i in s.open_item_ids]
    found = {
        i.id: i
        for i in ctx.db.execute(
            select(OpenItemRow).where(
                OpenItemRow.company_id == company_id,
                OpenItemRow.id.in_(item_ids),  # type: ignore[attr-defined]
            )
        ).scalars()
    }
    items = [found[i] for i in item_ids if i in found]
    if len(items) != len(item_ids) or any(i.status != open_items.OPEN for i in items):
        raise stale()
    if sum(i.amount - i.settled_amount for i in items) != abs(line.amount):
        raise stale()
    if len({(i.party_kind, i.party_id) for i in items}) != 1:
        raise stale()
    return items


def _check_settle(ctx: CommandContext, line: BankLineRow, s: BankSuggestionRow) -> None:
    _settle_items(ctx, line, s)


def _confirm_settle(ctx: CommandContext, line: BankLineRow, s: BankSuggestionRow) -> None:
    """沖帳款的建議：建立並確認收款單（存入）或付款單（支出）。"""
    item_ids = [uuid.UUID(str(i)) for i in s.open_item_ids]
    open_items.lock_items(ctx.db, line.company_id, item_ids)
    items = _settle_items(ctx, line, s)
    party_kind, party_id = items[0].party_kind, items[0].party_id
    incoming = line.amount > 0
    spec = receipts.SPEC if incoming else payments.SPEC
    body = {
        "party_kind": party_kind,
        "party_id": str(party_id) if party_id is not None else None,
        "doc_date": line.txn_date.isoformat(),
        "method": arap_common.BANK,
        "amount": abs(line.amount),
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


def _clear_target(ctx: CommandContext, line: BankLineRow, s: BankSuggestionRow) -> tuple[Any, Any]:
    """已登錄單據的建議還成立：單據已確認、同帳戶、金額相同、沒有被別的明細對上。單據列已經
    在 `_lock_docs` 鎖住。"""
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
            BankLineRow.status == MATCHED,
            BankLineRow.matched_kind == linked.kind,
            BankLineRow.matched_id == doc.id,
        )
    ).first()
    if taken is not None:
        raise stale()
    return linked, doc


def _check_clear(ctx: CommandContext, line: BankLineRow, s: BankSuggestionRow) -> None:
    _clear_target(ctx, line, s)


def _confirm_clear(ctx: CommandContext, line: BankLineRow, s: BankSuggestionRow) -> None:
    """已登錄的單據：只把明細標為對上它（單據確認時已經產生傳票）。"""
    linked, doc = _clear_target(ctx, line, s)
    voucher = arap_common.posted_voucher(ctx.db, line.company_id, linked.kind, doc.id)
    links.mark_matched(
        ctx,
        line,
        kind=linked.kind,
        doc_id=doc.id,
        doc_no=doc.doc_no,
        voucher_id=voucher.id if voucher is not None else None,
    )


register_confirm("receipt", _confirm_settle, _check_settle)
register_confirm("payment", _confirm_settle, _check_settle)
register_confirm("clear_payment", _confirm_clear, _check_clear)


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
            # 取消處理後可以再處理一次：同一筆明細的第幾張傳票
            source_seq=corrections.next_seq(ctx.db, line.company_id, SOURCE_KIND, str(line.id)),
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
    # 選定之後才加鎖：中間可能有人開了單據草稿占用它
    if links.reserved_by(ctx.db, locked.company_id, [locked.id]):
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


# --- 取消處理 ---------------------------------------------------------------------------------

UNRESOLVE_LABEL = "取消處理"
IGNORED_WAY = "ignored"
VOUCHER_WAY = "voucher"
CLEAR_WAY = "clear"
CUSTOM_WAY = "custom"


def _way(db: Any, line: BankLineRow) -> tuple[str, Any] | None:
    """這筆明細怎麼取消處理：（方式, 傳票或單據）；不能取消（還沒處理、或是單據帶著
    `bank_line_id` 對上的，要作廢那張單據）時 None。"""
    if line.status == IGNORED:
        return IGNORED_WAY, None
    if line.status != MATCHED or line.matched_kind is None or line.matched_id is None:
        return None
    if line.matched_kind in _UNRESOLVERS:
        return CUSTOM_WAY, None
    if line.matched_kind == VOUCHER_KIND:
        voucher = db.get(VoucherRow, {"company_id": line.company_id, "id": line.matched_id})
        if voucher is None or voucher.source_kind != SOURCE_KIND:
            return None
        return VOUCHER_WAY, voucher
    linked = links.linked_doc(line.matched_kind)
    if linked is None:
        return None
    doc = db.get(linked.model, {"workspace_id": line.company_id, "id": line.matched_id})
    if doc is None or doc.bank_line_id == line.id:
        return None
    return CLEAR_WAY, doc


def unresolve_action(db: Any, line: BankLineRow) -> dict[str, Any] | None:
    """已處理或已忽略的明細的「取消處理」動作（不含權限）；傳票所在月份已結帳時沒有。"""
    found = _way(db, line)
    if found is None:
        return None
    way, target = found
    if way == VOUCHER_WAY:
        if periods.is_locked(db, line.company_id, target.period):
            return None
        hint = f"會沖回當時產生的傳票 {target.doc_no}，這筆明細回到還沒對上"
        if line.transfer_to_bank_account_id is not None or _paired(db, line, target.id):
            hint += "（轉帳另一個帳戶的那一筆也一起回到還沒對上）"
    elif way == CLEAR_WAY:
        hint = f"只取消對上 {target.doc_no}，那張單據本身不變"
    elif way == IGNORED_WAY:
        hint = "這筆明細回到還沒對上，再決定要怎麼處理"
    else:
        hint = "這筆明細回到還沒對上"
    return {"verb": "unresolve", "label": UNRESOLVE_LABEL, "hint": hint}


def _paired(db: Any, line: BankLineRow, voucher_id: uuid.UUID) -> bool:
    return (
        db.execute(
            select(BankLineRow.id).where(
                BankLineRow.company_id == line.company_id,
                BankLineRow.voucher_id == voucher_id,
                BankLineRow.id != line.id,
            )
        ).first()
        is not None
    )


def reset_line(ctx: CommandContext, line: BankLineRow) -> None:
    line.status = UNMATCHED
    line.matched_kind = None
    line.matched_id = None
    line.matched_doc_no = None
    line.voucher_id = None
    line.transfer_to_bank_account_id = None
    line.note = None
    line.row_version += 1
    line.updated_at = ctx.now
    ctx.db.add(line)
    ctx.db.flush()


def unresolve_line(ctx: CommandContext, line_id: str, body: dict[str, Any]) -> str:
    """`bank_statement.unresolve_line {reason}`：處理過或忽略的明細回到還沒對上。處理產生的傳票
    以原日期沖回（月份已結帳時 409 `period_locked`），轉帳的兩筆明細一起放回；對上已登錄
    單據的只取消對上；單據帶著 `bank_line_id` 對上的要作廢那張單據（409）。"""
    if not set(body) <= {"reason"}:
        raise invalid("參數不符")
    reason = body.get("reason")
    text = reason.strip() if isinstance(reason, str) else ""
    if not text:
        raise Problem(
            422, "reason_required", "請填寫取消處理的原因（例如：其實是付給供應商的貨款）"
        )
    line = links.lock_line(ctx, line_id)
    found = _way(ctx.db, line)
    if found is None:
        if line.status == UNMATCHED:
            raise Problem(409, "bank_line_unresolve", "這筆明細還沒處理，不用取消")
        linked = links.linked_doc(line.matched_kind or "")
        noun = linked.noun if linked is not None else "單據"
        raise Problem(
            409,
            "bank_line_unresolve",
            f"這筆明細是{noun} {line.matched_doc_no or ''} 對上的；要取消，請作廢那張{noun}",
        )
    way, target = found
    if way == CUSTOM_WAY:
        _UNRESOLVERS[line.matched_kind or ""](ctx, line, text)
        return str(line.id)
    released = [line]
    if way == VOUCHER_WAY:
        if periods.is_locked(ctx.db, line.company_id, target.period):
            month = messages.month_label(target.period)
            raise Problem(
                409,
                "period_locked",
                f"{month}已經結帳，不能取消這筆處理；要更正請先重新開啟 {month}，"
                "或在還沒結帳的月份開傳票更正",
            )
        others = ctx.db.execute(
            select(BankLineRow.id).where(
                BankLineRow.company_id == line.company_id,
                BankLineRow.voucher_id == target.id,
                BankLineRow.id != line.id,
            )
        ).scalars()
        released += [links.lock_line(ctx, i) for i in sorted(others)]
        corrections.reverse(
            ctx,
            target.id,
            reason=f"取消銀行明細的處理：{text}"[: messages.REASON_MAX],
            voucher_date=target.voucher_date,
            source_kind=SOURCE_KIND,
            source_id=target.source_id,
        )
    for item in released:
        reset_line(ctx, item)
    bank_match.run(ctx, released)
    return str(line.id)
