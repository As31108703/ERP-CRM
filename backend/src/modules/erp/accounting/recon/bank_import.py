"""銀行對帳單匯入（匯入種類 `bank_statement`，`recon:write`）。

上傳參數 `{bank_account_id?}`。欄位：交易日（必填）、摘要、支出、存入、金額、餘額、備註、
對方帳號、交易序號、帳號（欄位位置存在 `imp_format`，同樣表頭的檔案第二次直接辨識）。接受
`.csv`、`.xlsx` 與 `.txt`（網銀常見的定位字元或逗號分隔文字檔）。

**帳戶**：上傳時選了帳戶就是它（檔案的帳號欄只留數字後與它不同時每列 error
`bank_account_mismatch`）；沒選時以帳號欄只留數字後**完全相等**比對 `acc_bank_account.account_no`；
公司只有一個銀行帳戶時預設它；都沒有時 error `bank_account_unknown`。

**金額**：有「金額」欄時用它（負數是支出）；否則是 `|存入| − |支出|`。「金額」與「存入／支出」
兩欄都沒有指定時每列 error `amount_column_missing`；金額或餘額有小數 error `amount_not_integer`；
沒有金額的列 error `amount_missing`。

**順序與餘額**：檔案依交易日新到舊排列時（第一列晚於最後一列）反過來看。相鄰兩列都有餘額時，
後一列的餘額要等於前一列的餘額加這一列的金額，否則 warning `balance_gap`（`{row_no, expected,
actual}`）；檔案的第一筆接不上上次匯入的最後餘額時 warning `balance_not_continuous`。

**身分**（`line_key`）：有交易序號時是 `txn:交易日:序號`；否則是
`sha256(帳戶|交易日|金額|交易後餘額|摘要|同組重複序號)`（同一份檔案內這五項都相同的列依序編號，所以同日同額同摘要的兩筆都保留）。帳戶內已經
匯入過的列是 `existing`（確認時略過）。

**確認**：同一份檔案（`file_sha256`）已匯入過 409 `statement_duplicate`；沒有任何新的交易 409
`statement_nothing_new`。建立 `acc_bank_statement` 與明細（`unmatched`），先配對等待中的轉帳，
再自動比對；結果 `CommitResult(statement id, {"statement_id"})`。
"""

import hashlib
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from src.core.problem import Problem
from src.core.text import digits_only
from src.modules.erp.accounting.coa.entity import AccBankAccountRow
from src.modules.erp.accounting.recon import bank_match, bank_resolve
from src.modules.erp.accounting.recon.entity import BankLineRow, BankStatementRow
from src.modules.erp.accounting.voucher.messages import slash_date
from src.platform.context import CommandContext
from src.platform.fileimport.entity import ImpBatchRow, ImpRowRow
from src.platform.fileimport.kinds import (
    CommitResult,
    FieldDef,
    ImportKind,
    NormalizedRow,
    RowResult,
    register_kind,
    typed_values,
)

KIND = "bank_statement"
PERMISSION = "recon:write"
TEXT_MAX = 500

FIELDS = (
    FieldDef("date", "交易日", True, "date"),
    FieldDef("summary", "摘要", False, "text"),
    FieldDef("withdrawal", "支出", False, "number"),
    FieldDef("deposit", "存入", False, "number"),
    FieldDef("amount", "金額", False, "number"),
    FieldDef("balance", "餘額", False, "number"),
    FieldDef("memo", "備註", False, "text"),
    FieldDef("counterparty_account", "對方帳號", False, "text"),
    FieldDef("bank_txn_no", "交易序號", False, "text"),
    FieldDef("account_no", "帳號", False, "text"),
)

MESSAGES = {
    "amount_column_missing": ("沒有指定金額欄：請指定「存入」和「支出」兩欄，或單一的「金額」欄"),
    "amount_not_integer": "這份對帳單有小數金額，外幣帳戶第一版不支援",
    "amount_missing": "這一列沒有金額（存入和支出都是空的或 0），不是交易的話請略過這一列",
    "balance_gap": (
        "餘額接不上前一列（應為 {expected:,}，檔案是 {actual:,}），這裡可能少了交易，請確認匯出期間"
    ),
    "balance_not_continuous": (
        "第一筆的餘額接不上上次匯入的最後餘額（上次是 {expected:,}，這次推算是 {actual:,}），"
        "中間可能漏了一段，請確認匯出期間"
    ),
    "bank_account_unknown": (
        "看不出這份對帳單是哪個帳戶的：請在上面選帳戶，或把檔案裡的帳號欄指定為「帳號」"
    ),
    "bank_account_mismatch": (
        "這一列的帳號是 {value}，和選的帳戶「{account_name}」不同；請確認檔案是不是選錯帳戶"
    ),
    "bank_account_mixed": "這一列的帳號是 {value}，和同一份檔案的其他列不同；一次請只匯入一個帳戶",
}


# --- 參數與帳戶 -------------------------------------------------------------------------------


def _bank(ctx: CommandContext, raw: object) -> AccBankAccountRow:
    company_id = ctx.require_workspace().id
    try:
        key = uuid.UUID(str(raw))
    except ValueError:
        raise Problem(422, "payload_invalid", "銀行帳戶的識別碼格式不正確") from None
    row = ctx.db.get(AccBankAccountRow, {"company_id": company_id, "id": key})
    if row is None:
        raise Problem(404, "record_missing", "找不到這個銀行帳戶，可能不屬於這家公司")
    if row.archived_at is not None:
        raise Problem(409, "record_archived", f"「{row.display_name}」已經封存，請改選其他帳戶")
    return row


def _params(ctx: CommandContext, body: dict[str, Any]) -> dict[str, Any]:
    if not set(body) <= {"bank_account_id"}:
        raise Problem(422, "payload_invalid", "參數不符：只能指定銀行帳戶")
    raw = body.get("bank_account_id")
    if raw in (None, ""):
        return {"bank_account_id": None}
    return {"bank_account_id": str(_bank(ctx, raw).id)}


def _active_banks(ctx: CommandContext) -> list[AccBankAccountRow]:
    company_id = ctx.require_workspace().id
    stmt = select(AccBankAccountRow).where(
        AccBankAccountRow.company_id == company_id,
        AccBankAccountRow.archived_at.is_(None),  # type: ignore[union-attr]
    )
    return list(ctx.db.execute(stmt.order_by(AccBankAccountRow.created_at)).scalars())


# --- 列的解讀 ---------------------------------------------------------------------------------


@dataclass
class _Row:
    row_no: int
    txn_date: date
    amount: int
    balance: int | None
    summary: str | None
    memo: str | None
    counterparty: str | None
    txn_no: str | None
    account_digits: str
    # (等級, 代碼, 參數)；沒有狀況時為 None
    problem: tuple[str, str, dict[str, Any]] | None = None
    bank: AccBankAccountRow | None = None
    line_key: str = ""


def _text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:TEXT_MAX] or None


def _integer(value: Decimal | None) -> int | None:
    return None if value is None else int(value)


def _fraction(value: Decimal | None) -> bool:
    return value is not None and value != value.to_integral_value()


def _parse(mapping: dict[str, int], row_no: int, values: dict[str, Any]) -> _Row:
    raw = {k: values.get(k) for k in ("amount", "withdrawal", "deposit", "balance")}
    row = _Row(
        row_no=row_no,
        txn_date=values["date"],
        amount=0,
        balance=None,
        summary=_text(values.get("summary")),
        memo=_text(values.get("memo")),
        counterparty=_text(values.get("counterparty_account")),
        txn_no=_text(values.get("bank_txn_no")),
        account_digits=digits_only(str(values.get("account_no") or "")),
    )
    if "amount" not in mapping and not {"withdrawal", "deposit"} <= set(mapping):
        row.problem = ("error", "amount_column_missing", {})
        return row
    for key, value in raw.items():
        if _fraction(value):
            row.problem = ("error", "amount_not_integer", {"field": key, "value": str(value)})
            return row
    if "amount" in mapping:
        row.amount = _integer(raw["amount"]) or 0
    else:
        row.amount = abs(_integer(raw["deposit"]) or 0) - abs(_integer(raw["withdrawal"]) or 0)
    row.balance = _integer(raw["balance"])
    if row.amount == 0:
        field = "amount" if "amount" in mapping else "deposit"
        row.problem = ("error", "amount_missing", {"field": field})
    return row


def _resolve_banks(ctx: CommandContext, batch: ImpBatchRow, rows: list[_Row]) -> None:
    """每一列的帳戶（見模組說明）；有問題的列記下 error。"""
    picked_id = batch.params.get("bank_account_id")
    banks = _active_banks(ctx)
    by_digits = {b.account_no: b for b in banks}
    picked = next((b for b in banks if str(b.id) == picked_id), None) if picked_id else None
    if picked_id and picked is None:
        # 上傳之後帳戶被封存：沿用存的 id 讀出（確認時 `_bank` 會再擋）
        picked = _bank(ctx, picked_id)
    default = picked or (banks[0] if len(banks) == 1 else None)
    first: AccBankAccountRow | None = None
    for row in rows:
        if row.problem is not None and row.problem[0] == "error":
            continue
        digits = row.account_digits
        if picked is not None:
            if digits and digits != picked.account_no:
                row.problem = (
                    "error",
                    "bank_account_mismatch",
                    {"field": "account_no", "value": digits, "account_name": picked.display_name},
                )
                continue
            bank = picked
        elif digits:
            found = by_digits.get(digits)
            if found is None:
                row.problem = ("error", "bank_account_unknown", {"field": "account_no"})
                continue
            bank = found
        elif default is not None:
            bank = default
        else:
            row.problem = ("error", "bank_account_unknown", {})
            continue
        if first is None:
            first = bank
        elif bank.id != first.id:
            row.problem = ("error", "bank_account_mixed", {"field": "account_no", "value": digits})
            continue
        row.bank = bank


def _chronological(rows: list[_Row]) -> list[_Row]:
    """檔案依交易日新到舊排列（第一列晚於最後一列）時反過來。"""
    if len(rows) > 1 and rows[0].txn_date > rows[-1].txn_date:
        return list(reversed(rows))
    return list(rows)


def line_key(bank_id: uuid.UUID, row: _Row, dup: int) -> str:
    if row.txn_no:
        # 銀行的交易序號常常每天重新編，帶上交易日才不會把不同天的同號交易當成同一筆
        return f"txn:{row.txn_date.isoformat()}:{row.txn_no}"[:200]
    parts = [
        str(bank_id),
        row.txn_date.isoformat(),
        str(row.amount),
        "" if row.balance is None else str(row.balance),
        row.summary or "",
        str(dup),
    ]
    return "sha256:" + hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _keys(rows: list[_Row]) -> None:
    counts: dict[tuple[Any, ...], int] = {}
    for row in rows:
        assert row.bank is not None
        group = (row.bank.id, row.txn_date, row.amount, row.balance, row.summary)
        counts[group] = counts.get(group, 0) + 1
        row.line_key = line_key(row.bank.id, row, counts[group])


def _existing(ctx: CommandContext, bank_id: uuid.UUID, keys: list[str]) -> set[str]:
    if not keys:
        return set()
    stmt = select(BankLineRow.line_key).where(
        BankLineRow.company_id == ctx.require_workspace().id,
        BankLineRow.bank_account_id == bank_id,
        BankLineRow.line_key.in_(keys),  # type: ignore[attr-defined]
    )
    return set(ctx.db.execute(stmt).scalars())


def last_line(ctx: CommandContext, bank_id: uuid.UUID, before: date) -> BankLineRow | None:
    """帳戶在 `before`（含）之前最後一筆已匯入的明細（交易日、匯入順序）。"""
    stmt = (
        select(BankLineRow)
        .where(
            BankLineRow.company_id == ctx.require_workspace().id,
            BankLineRow.bank_account_id == bank_id,
            BankLineRow.txn_date <= before,
        )
        .order_by(BankLineRow.txn_date.desc(), BankLineRow.seq.desc())  # type: ignore[attr-defined, union-attr]
        .limit(1)
    )
    return ctx.db.execute(stmt).scalars().first()


@dataclass
class _Plan:
    bank: AccBankAccountRow | None
    rows: list[_Row]
    # 依交易先後排列、帳戶已確定的列（含 existing）
    ordered: list[_Row]
    existing: set[str]


def _plan(
    ctx: CommandContext, batch: ImpBatchRow, items: list[tuple[int, dict[str, Any]]]
) -> _Plan:
    rows = [_parse(batch.mapping, row_no, values) for row_no, values in items]
    _resolve_banks(ctx, batch, rows)
    usable = [r for r in rows if r.problem is None and r.bank is not None]
    ordered = _chronological(usable)
    bank = ordered[0].bank if ordered else None
    if bank is None:
        return _Plan(None, rows, [], set())
    _keys(ordered)
    existing = _existing(ctx, bank.id, [r.line_key for r in ordered])
    _balance_checks(ctx, bank, ordered, existing)
    return _Plan(bank, rows, ordered, existing)


def _balance_checks(
    ctx: CommandContext, bank: AccBankAccountRow, ordered: list[_Row], existing: set[str]
) -> None:
    prev: _Row | None = None
    for row in ordered:
        if prev is not None and prev.balance is not None and row.balance is not None:
            expected = prev.balance + row.amount
            if row.balance != expected and row.line_key not in existing:
                row.problem = (
                    "warning",
                    "balance_gap",
                    {
                        "row_no": row.row_no,
                        "expected": expected,
                        "actual": row.balance,
                        "field": "balance",
                    },
                )
        prev = row
    first = ordered[0]
    if first.line_key in existing or first.balance is None:
        return
    before = last_line(ctx, bank.id, first.txn_date)
    if before is None or before.balance is None:
        return
    actual = first.balance - first.amount
    if actual != before.balance:
        first.problem = (
            "warning",
            "balance_not_continuous",
            {"row_no": first.row_no, "expected": before.balance, "actual": actual},
        )


def _precheck(
    ctx: CommandContext, batch: ImpBatchRow, rows: list[NormalizedRow]
) -> list[RowResult]:
    plan = _plan(ctx, batch, [(r.row_no, r.values) for r in rows])
    out: list[RowResult] = []
    for row in plan.rows:
        if row.problem is not None and row.problem[0] == "error":
            out.append(RowResult(row.row_no, "error", row.problem[1], row.problem[2]))
        elif row.line_key and row.line_key in plan.existing:
            out.append(RowResult(row.row_no, "existing", "line_existing", {}))
        elif row.problem is not None:
            level = row.problem[0]
            out.append(RowResult(row.row_no, level, row.problem[1], row.problem[2]))  # type: ignore[arg-type]
    return out


def _notices(ctx: CommandContext, batch: ImpBatchRow, rows: list[ImpRowRow]) -> list[str]:
    out: list[str] = []
    picked = batch.params.get("bank_account_id")
    banks = _active_banks(ctx)
    bank = next((b for b in banks if str(b.id) == picked), None) if picked else None
    if bank is None and not picked and "account_no" not in batch.mapping and len(banks) == 1:
        bank = banks[0]
    if bank is not None:
        out.append(f"這份對帳單會匯入「{bank.display_name}」")
    existing = sum(1 for r in rows if r.level == "existing" and not r.skipped)
    if existing:
        out.append(f"有 {existing} 筆交易之前已經匯入過，這次不會重複匯入")
    return out


# --- 確認 ------------------------------------------------------------------------------------


def _duplicate(ctx: CommandContext, sha: str) -> BankStatementRow | None:
    stmt = select(BankStatementRow).where(
        BankStatementRow.company_id == ctx.require_workspace().id,
        BankStatementRow.file_sha256 == sha,
    )
    return ctx.db.execute(stmt).scalars().first()


def _lock_bank(ctx: CommandContext, bank_id: uuid.UUID) -> None:
    """同一個帳戶的匯入依序進行（line_key 的重複判斷與寫入之間不會插進另一份檔案）。"""
    ctx.db.execute(
        select(AccBankAccountRow)
        .where(
            AccBankAccountRow.company_id == ctx.require_workspace().id,
            AccBankAccountRow.id == bank_id,
        )
        .with_for_update()
    )


def _commit(ctx: CommandContext, batch: ImpBatchRow, rows: list[ImpRowRow]) -> CommitResult:
    found = _duplicate(ctx, batch.file_sha256)
    if found is not None:
        raise Problem(
            409,
            "statement_duplicate",
            f"這份對帳單已經匯入過了（{slash_date(found.period_from)}～"
            f"{slash_date(found.period_to)}），不用再匯入",
        )
    items = [(r.row_no, typed_values(STATEMENT_KIND, r.values)) for r in rows]
    plan = _plan(ctx, batch, items)
    if plan.bank is None or not plan.ordered:
        raise Problem(409, "statement_nothing_new", "這份對帳單沒有可以匯入的交易")
    bank = _bank(ctx, plan.bank.id)
    _lock_bank(ctx, bank.id)
    existing = _existing(ctx, bank.id, [r.line_key for r in plan.ordered])
    new = [r for r in plan.ordered if r.line_key not in existing]
    if not new:
        raise Problem(
            409, "statement_nothing_new", "這份對帳單的交易之前都已經匯入過了，不用再匯入"
        )
    first, last = plan.ordered[0], plan.ordered[-1]
    company_id = ctx.require_workspace().id
    if first.balance is not None:
        opening = first.balance - first.amount
    else:
        before = last_line(ctx, bank.id, first.txn_date)
        opening = before.balance if before is not None and before.balance is not None else 0
    running = opening
    for row in plan.ordered:
        running += row.amount
        if row.balance is None:
            row.balance = running
        running = row.balance
    statement = BankStatementRow(
        company_id=company_id,
        id=uuid.uuid4(),
        bank_account_id=bank.id,
        period_from=first.txn_date,
        period_to=last.txn_date,
        opening_balance=opening,
        closing_balance=last.balance if last.balance is not None else running,
        file_sha256=batch.file_sha256,
        file_name=batch.file_name,
        batch_id=batch.id,
        line_count=len(new),
        imported_by=ctx.account.id if ctx.account is not None else None,
        imported_at=ctx.now,
    )
    ctx.db.add(statement)
    ctx.db.flush()
    lines: list[BankLineRow] = []
    for n, row in enumerate(new, start=1):
        line = BankLineRow(
            company_id=company_id,
            id=uuid.uuid4(),
            statement_id=statement.id,
            bank_account_id=bank.id,
            line_no=n,
            txn_date=row.txn_date,
            amount=row.amount,
            balance=row.balance,
            summary=row.summary,
            memo=row.memo,
            counterparty_account=row.counterparty,
            bank_txn_no=row.txn_no,
            line_key=row.line_key,
            created_at=ctx.now,
            updated_at=ctx.now,
        )
        ctx.db.add(line)
        ctx.db.flush()
        lines.append(line)
    bank_resolve.pair_transfers(ctx, lines)
    bank_match.run(ctx, lines)
    return CommitResult(str(statement.id), {"statement_id": str(statement.id)})


STATEMENT_KIND = ImportKind(
    kind=KIND,
    module="accounting",
    permission=PERMISSION,
    read_permission=PERMISSION,
    label="銀行對帳單",
    fields=FIELDS,
    max_rows=20000,
    params=_params,
    precheck=_precheck,
    commit=_commit,
    template_columns=("交易日", "摘要", "支出", "存入", "餘額", "備註", "對方帳號"),
    messages={**MESSAGES, "line_existing": "這筆交易之前已經匯入過，這次不會重複匯入"},
    notices=_notices,
    extensions=(".csv", ".xlsx", ".txt"),
)

register_kind(STATEMENT_KIND)
