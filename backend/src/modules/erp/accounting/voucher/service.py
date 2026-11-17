"""傳票的建立、修改、過帳與作廢（細部設計 §5.3）。

- `create_draft(ctx, v)`：草稿（沒有單號）。檢查欄位、科目與往來對象屬於本公司、開帳日；
- `update_draft(ctx, voucher_id, v, expect_version)`：整份取代草稿的表頭與明細；
- `post(ctx, voucher_id, *, expect_version=None)`：過帳。依序檢查（第一個不通過的拋出）：
  至少兩列 → 科目屬於本公司（404 `record_missing`）、可入帳且未封存（422
  `account_not_postable`）→ `requires_party` 的科目帶往來對象（422 `party_required`）→ 往來對象
  屬於本公司（404 `record_missing`）→ 借貸合計相等且大於 0（422 `voucher_unbalanced`）→
  `periods.guard`（409 `period_locked`）→ `date_guard.check(only={"opening_date", "gl_locked"})`。
  在同一個交易取單號（`JV-yyyymm-nnnn`）、寫狀態、累加 `acc_balance`、建立未沖項目；
  過帳者以記帳士身分操作時直接標為已確認；
- `create_and_post(ctx, v)`：建立並過帳（入帳引擎、沖回與調整用）；
- `void_draft(ctx, voucher_id, reason, expect_version)`：作廢草稿（不產生任何帳）；
- `register_after_post(fn)`：其他模組在傳票過帳（同一個交易）之後要做的事，例如入帳引擎把
  「手動完成」的草稿過帳時標記事件已入帳。只能新增。

製單者：一般帳號為 `account`；系統身分（`ctx.actor_kind == "system"`）為 `system`，記下代表的
帳號 `on_behalf_of_account_id`；`original_actor_account_id` 是原本觸發事件的人（資訊用；代表的
帳號已不在公司而改以純系統身分入帳時，這裡仍保留他的 id）。
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from sqlalchemy import delete, select, text
from sqlmodel import Session

from src.core.problem import Problem
from src.modules.erp import date_guard
from src.modules.erp.accounting import settings as acc_settings
from src.modules.erp.accounting.coa import service as coa
from src.modules.erp.accounting.coa.entity import AccountRow
from src.modules.erp.accounting.voucher import balance, display, messages, open_items, periods
from src.modules.erp.accounting.voucher.entity import VoucherLineRow, VoucherRow
from src.modules.erp.common import docs, master
from src.modules.erp.common.sequence import next_doc_no
from src.platform import audit
from src.platform.context import CommandContext

DOC_CODE = "JV"
DOC_KIND = "acc_voucher"
SUMMARY_MAX = 200
MEMO_MAX = 200
TEXT_MAX = 50
LINES_MAX = 500
AMOUNT_MAX = 10**13
ONLY_ACCOUNTING = frozenset({date_guard.OPENING_DATE, date_guard.GL_LOCKED})
ONLY_OPENING = frozenset({date_guard.OPENING_DATE})

audit.register_table(
    VoucherRow.__tablename__,
    ("doc_no", "voucher_date", "summary", "status", "review_status", "reversed_by_voucher_id"),
)
audit.register_target("voucher", "傳票")

# 過帳之後（同一個交易）要執行的掛鉤：`fn(ctx, voucher)`
_AFTER_POST: list[Callable[[CommandContext, VoucherRow], None]] = []


def register_after_post(fn: Callable[[CommandContext, VoucherRow], None]) -> None:
    """登記傳票過帳之後要執行的處理（只能新增；同一個函式重複登記只算一次）。"""
    if fn not in _AFTER_POST:
        _AFTER_POST.append(fn)


@dataclass
class LineIn:
    account_id: uuid.UUID
    debit: int = 0
    credit: int = 0
    party_kind: str | None = None
    party_id: uuid.UUID | None = None
    memo: str | None = None
    invoice_no: str | None = None
    due_date: date | None = None
    channel_order_no: str | None = None


@dataclass
class VoucherIn:
    voucher_date: date
    summary: str
    lines: list[LineIn]
    kind: str = messages.MANUAL
    source_kind: str = "manual"
    source_id: str | None = None
    source_seq: int = 1
    source_doc_kind: str | None = None
    source_doc_id: uuid.UUID | None = None
    source_doc_no: str | None = None
    source_event_type: str | None = None
    period: str | None = None
    correction_of: uuid.UUID | None = None
    original_actor_account_id: uuid.UUID | None = None
    warnings: list[str] = field(default_factory=list)


# --- 錯誤 -------------------------------------------------------------------------------------


def invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


def record_missing(what: str = "科目") -> Problem:
    return Problem(404, "record_missing", f"找不到這個{what}，可能已被刪除或不屬於這家公司")


def _not_postable(account: AccountRow, children: list[AccountRow]) -> Problem:
    if account.archived_at is not None:
        message = f"『{account.code} {account.name}』已經封存，不能再記帳，請改選其他科目"
    else:
        names = "或".join(f"『{c.code} {c.name}』" for c in children)
        message = f"『{account.code} {account.name}』底下還有細項，請改選{names}"
    return Problem(422, "account_not_postable", message, detail={"account_id": str(account.id)})


# --- 讀取 -------------------------------------------------------------------------------------


def load(
    ctx: CommandContext, voucher_id: object, *, expect_version: int | None = None
) -> VoucherRow:
    """公司範圍內的傳票；不存在或屬於其他公司 404 `doc_missing`。有 `expect_version` 時加列鎖
    並比對版本（409 `record_stale`）。"""
    return master.load_row(
        ctx,
        VoucherRow,
        {"company_id": ctx.require_workspace().id},
        voucher_id,
        docs.doc_missing(),
        expect_version=expect_version,
    )


def load_locked(ctx: CommandContext, voucher_id: object, expect_version: int | None) -> VoucherRow:
    """狀態轉換用：一律加列鎖；有 `expect_version` 時另比對版本。"""
    row = load(ctx, voucher_id, expect_version=expect_version)
    if expect_version is None:
        ctx.db.refresh(row, with_for_update=True)
    return row


def lines_of(db: Session, company_id: uuid.UUID, voucher_id: uuid.UUID) -> list[VoucherLineRow]:
    stmt = (
        select(VoucherLineRow)
        .where(VoucherLineRow.company_id == company_id, VoucherLineRow.voucher_id == voucher_id)
        .order_by(VoucherLineRow.seq)
    )
    return list(db.execute(stmt).scalars())


def require_status(row: VoucherRow, *allowed: str, verb: str) -> None:
    if row.status not in allowed:
        label = messages.STATUS_LABELS[row.status]
        raise Problem(
            409,
            "doc_status",
            f"這張傳票目前是『{label}』，不能{verb}",
            detail={"status": row.status},
        )


# --- 檢查 -------------------------------------------------------------------------------------


def party_kind_of(db: Session, company_id: uuid.UUID, party_id: uuid.UUID) -> str | None:
    """往來對象的種類，由紀錄本身決定：通路帳號（`sal_channel_account`）為 `channel`，其他依
    crm 紀錄的集合（`customers` → `customer`）。不屬於這家公司或不是往來對象時 None。"""
    if db.execute(
        text("SELECT 1 FROM sal_channel_account WHERE company_id = :c AND id = :i"),
        {"c": company_id, "i": party_id},
    ).first():
        return "channel"
    collection = db.execute(
        text("SELECT collection FROM crm_record WHERE workspace_id = :c AND id = :i"),
        {"c": company_id, "i": party_id},
    ).scalar_one_or_none()
    kind = collection.removesuffix("s") if isinstance(collection, str) else None
    return kind if kind in messages.PARTY_KINDS else None


def party_exists(db: Session, company_id: uuid.UUID, kind: str, party_id: uuid.UUID) -> bool:
    return party_kind_of(db, company_id, party_id) == kind


def _check_period(
    db: Session, company_id: uuid.UUID, d: date, period: str | None
) -> tuple[str, date]:
    """傳票的（期間, 日期）：沒有指定期間時是日期所在的月份；指定時只能是同一個月份，或決算調整期
    `yyyy13`（年度以最後一個月所在的西元年表示）：日期要在那個會計年度內，並且一律改成會計年度的
    最後一天（Task 21：決算調整的傳票日期固定是年度最後一天）。"""
    natural = periods.period_of(d)
    if period is None or period == natural:
        return natural, d
    if periods.is_adjustment(period):
        fiscal_year = int(period[:4])
        start, end = acc_settings.year_range(db, company_id, fiscal_year)
        if start <= d <= end:
            return period, end
    raise invalid(
        "傳票的期間要和日期同一個月；決算調整期的傳票日期要在那個會計年度內"
        "（記帳時一律改成年度的最後一天）"
    )


def _validate(ctx: CommandContext, v: VoucherIn) -> str:
    company_id = ctx.require_workspace().id
    summary = v.summary.strip() if isinstance(v.summary, str) else ""
    if not summary or len(summary) > SUMMARY_MAX:
        raise invalid(f"請填摘要，說明這張傳票在記什麼（{SUMMARY_MAX} 字以內）")
    v.summary = summary
    if v.kind not in messages.KIND_LABELS:
        raise ValueError(f"不認得的傳票種類：{v.kind}")
    for code in v.warnings:
        if not messages.is_warning(code):
            raise ValueError(f"沒有登記的傳票提醒：{code}")
    if not v.lines:
        raise invalid("請至少填一列明細")
    if len(v.lines) > LINES_MAX:
        raise invalid(f"一張傳票最多 {LINES_MAX} 列")
    for n, line in enumerate(v.lines, start=1):
        for amount in (line.debit, line.credit):
            if isinstance(amount, bool) or not isinstance(amount, int):
                raise Problem(422, "amount_not_integer", f"第 {n} 列的金額要填整數元")
            if not 0 <= amount < AMOUNT_MAX:
                raise invalid(f"第 {n} 列的金額不在允許的範圍")
        if (line.debit > 0) == (line.credit > 0):
            raise invalid(f"第 {n} 列要在借方或貸方其中一邊填金額（另一邊留空）")
        if (line.party_kind is None) != (line.party_id is None):
            raise invalid(f"第 {n} 列的往來對象不完整，請重新選擇")
        if line.party_kind is not None and line.party_kind not in messages.PARTY_KINDS:
            raise invalid(f"第 {n} 列的往來對象種類不正確")
    account_ids = {line.account_id for line in v.lines}
    found = set(
        ctx.db.execute(
            select(AccountRow.id).where(
                AccountRow.company_id == company_id,
                AccountRow.id.in_(account_ids),  # type: ignore[attr-defined]
            )
        ).scalars()
    )
    if account_ids - found:
        raise record_missing()
    for line in v.lines:
        if line.party_id is not None and not party_exists(
            ctx.db, company_id, line.party_kind or "", line.party_id
        ):
            raise record_missing("往來對象")
    period, v.voucher_date = _check_period(ctx.db, company_id, v.voucher_date, v.period)
    return period


def _line_rows(company_id: uuid.UUID, voucher_id: uuid.UUID, lines: list[LineIn]) -> list[Any]:
    return [
        VoucherLineRow(
            company_id=company_id,
            id=uuid.uuid4(),
            voucher_id=voucher_id,
            seq=n,
            account_id=line.account_id,
            debit=line.debit,
            credit=line.credit,
            party_kind=line.party_kind,
            party_id=line.party_id,
            memo=line.memo,
            invoice_no=line.invoice_no,
            due_date=line.due_date,
            channel_order_no=line.channel_order_no,
        )
        for n, line in enumerate(lines, start=1)
    ]


# --- 命令 -------------------------------------------------------------------------------------


def create_draft(ctx: CommandContext, v: VoucherIn) -> uuid.UUID:
    company_id = ctx.require_workspace().id
    period = _validate(ctx, v)
    date_guard.check(ctx, v.voucher_date, DOC_KIND, only=ONLY_OPENING)
    voucher_id = uuid.uuid4()
    system = ctx.actor_kind == "system"
    rows = _line_rows(company_id, voucher_id, v.lines)
    voucher = VoucherRow(
        company_id=company_id,
        id=voucher_id,
        voucher_date=v.voucher_date,
        period=period,
        kind=v.kind,
        display_type=display.display_type(rows, display.cash_bank_ids(ctx.db, company_id)),
        status=messages.DRAFT,
        review_status=messages.PENDING,
        summary=v.summary,
        source_kind=v.source_kind,
        source_id=v.source_id or str(voucher_id),
        source_seq=v.source_seq,
        source_doc_kind=v.source_doc_kind,
        source_doc_id=v.source_doc_id,
        source_doc_no=v.source_doc_no,
        source_event_type=v.source_event_type,
        correction_of_voucher_id=v.correction_of,
        prepared_by_kind="system" if system else "account",
        prepared_by_account_id=None if system or ctx.account is None else ctx.account.id,
        on_behalf_of_account_id=ctx.on_behalf_of_account_id if system else None,
        original_actor_account_id=ctx.on_behalf_of_account_id or v.original_actor_account_id,
        warnings=list(v.warnings),
        created_at=ctx.now,
        updated_at=ctx.now,
    )
    ctx.db.add(voucher)
    ctx.db.flush()
    for row in rows:
        ctx.db.add(row)
    ctx.db.flush()
    return voucher_id


def update_draft(
    ctx: CommandContext, voucher_id: object, v: VoucherIn, expect_version: int
) -> None:
    voucher = load(ctx, voucher_id, expect_version=expect_version)
    require_status(voucher, messages.DRAFT, verb="修改")
    company_id = voucher.company_id
    period = _validate(ctx, v)
    date_guard.check(ctx, v.voucher_date, DOC_KIND, only=ONLY_OPENING)
    ctx.db.execute(
        delete(VoucherLineRow)
        .where(
            VoucherLineRow.company_id == company_id,  # type: ignore[arg-type]
            VoucherLineRow.voucher_id == voucher.id,  # type: ignore[arg-type]
        )
        .execution_options(synchronize_session=False)
    )
    rows = _line_rows(company_id, voucher.id, v.lines)
    for row in rows:
        ctx.db.add(row)
    voucher.voucher_date = v.voucher_date
    voucher.period = period
    voucher.summary = v.summary
    voucher.display_type = display.display_type(rows, display.cash_bank_ids(ctx.db, company_id))
    docs.touch(ctx, voucher)
    ctx.db.flush()


def _check_lines(ctx: CommandContext, lines: list[VoucherLineRow]) -> None:
    company_id = ctx.require_workspace().id
    if len(lines) < 2:
        raise invalid("傳票至少要有兩列明細（有借方也有貸方）")
    accounts = {a.id: a for a in coa.all_accounts(ctx.db, company_id)}
    # 用到的科目加共享鎖並重新讀取：與「分細項」「封存」（會改這些科目列）互斥，過帳不會記到
    # 剛變成不可入帳或剛封存的科目，封存也不會漏看剛過帳的明細
    locked = ctx.db.execute(
        select(AccountRow)
        .where(
            AccountRow.company_id == company_id,
            AccountRow.id.in_({line.account_id for line in lines}),  # type: ignore[attr-defined]
        )
        .order_by(AccountRow.id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    ).scalars()
    accounts.update({a.id: a for a in locked})
    for line in lines:
        account = accounts.get(line.account_id)
        if account is None:
            raise record_missing()
        if account.archived_at is not None or not account.postable:
            children = [
                a for a in accounts.values() if a.parent_id == account.id and a.archived_at is None
            ]
            raise _not_postable(account, sorted(children, key=lambda a: a.code))
    for line in lines:
        account = accounts[line.account_id]
        if account.requires_party and line.party_id is None:
            raise Problem(
                422,
                "party_required",
                f"『{account.name}』要選是哪一位客戶或供應商",
                detail={"account_id": str(account.id), "seq": line.seq},
            )
    for line in lines:
        if line.party_id is not None and not party_exists(
            ctx.db, company_id, line.party_kind or "", line.party_id
        ):
            raise record_missing("往來對象")
    debit = sum(line.debit for line in lines)
    credit = sum(line.credit for line in lines)
    if debit != credit or debit <= 0:
        diff = abs(debit - credit)
        raise Problem(
            422,
            "voucher_unbalanced",
            f"借方 {messages.yuan(debit)}、貸方 {messages.yuan(credit)}，差 {messages.yuan(diff)}"
            " 元。通常是漏了一列稅額；檢查發票上的稅額有沒有記到『銷項稅額』",
            detail={"debit": debit, "credit": credit},
        )


def is_bookkeeper(ctx: CommandContext) -> bool:
    return ctx.actor_kind == "account" and (
        ctx.firm_id is not None or messages.BOOKKEEPER in ctx.roles
    )


def post_loaded(
    ctx: CommandContext,
    voucher: VoucherRow,
    *,
    reversed_items: dict[int, uuid.UUID] | None = None,
) -> None:
    """過帳已載入（並加列鎖）的草稿。`reversed_items` 見 `open_items.create_for_lines`。"""
    require_status(voucher, messages.DRAFT, verb="過帳")
    company_id = voucher.company_id
    lines = lines_of(ctx.db, company_id, voucher.id)
    _check_lines(ctx, lines)
    periods.guard(ctx, voucher.voucher_date, period=voucher.period)
    # 決算調整期的期間已在上面檢查；日期所在的月份（年度最後一個月）可能已鎖定，只檢查開帳日
    natural = voucher.period == periods.period_of(voucher.voucher_date)
    date_guard.check(
        ctx, voucher.voucher_date, DOC_KIND, only=ONLY_ACCOUNTING if natural else ONLY_OPENING
    )
    voucher.doc_no = next_doc_no(ctx, DOC_CODE, voucher.voucher_date)
    voucher.status = messages.POSTED
    voucher.posted_at = ctx.now
    voucher.posted_by = docs.account_id(ctx)
    voucher.display_type = display.display_type(lines, display.cash_bank_ids(ctx.db, company_id))
    if is_bookkeeper(ctx):
        voucher.review_status = messages.REVIEWED
        voucher.reviewed_by = docs.account_id(ctx)
        voucher.reviewed_at = ctx.now
        voucher.reviewer_firm_id = ctx.firm_id
    else:
        voucher.review_status = messages.PENDING
    docs.touch(ctx, voucher)
    ctx.db.flush()
    balance.apply(ctx.db, company_id, voucher.period, lines)
    open_items.create_for_lines(ctx, voucher, lines, reversed_items=reversed_items)
    for fn in _AFTER_POST:
        fn(ctx, voucher)


def post(ctx: CommandContext, voucher_id: object, *, expect_version: int | None = None) -> None:
    voucher = load_locked(ctx, voucher_id, expect_version)
    post_loaded(ctx, voucher)


def create_and_post(
    ctx: CommandContext,
    v: VoucherIn,
    *,
    reversed_items: dict[int, uuid.UUID] | None = None,
) -> uuid.UUID:
    voucher_id = create_draft(ctx, v)
    voucher = load(ctx, voucher_id)
    post_loaded(ctx, voucher, reversed_items=reversed_items)
    return voucher_id


def void_draft(ctx: CommandContext, voucher_id: object, reason: str, expect_version: int) -> None:
    voucher = load(ctx, voucher_id, expect_version=expect_version)
    require_status(voucher, messages.DRAFT, verb="作廢")
    text_reason = reason.strip() if isinstance(reason, str) else ""
    if not text_reason or len(text_reason) > messages.REASON_MAX:
        raise Problem(
            422,
            "reason_required",
            f"請填寫作廢原因（{messages.REASON_MAX} 字以內），日後查閱時看得到",
        )
    voucher.status = messages.VOIDED
    voucher.reason = text_reason
    voucher.voided_at = ctx.now
    voucher.voided_by = docs.account_id(ctx)
    docs.touch(ctx, voucher)
    ctx.db.flush()
