"""費用單（`EX`／`acc_expense`，命令前綴 `expense`，`expense:write`；細部設計 §5.5）。

- 費用類別就是科目本身（`account_id`）：可入帳、未封存、類別是營業費用；公司啟用製造時另含
  有工費類別（`cost_class`：直接人工、製造費用）的科目。其他科目 422 `payload_invalid`。
  `categories` 列出可選的科目（`GET /expense-categories`），本公司最近 90 天用過的排前面（依次數；
  次數只算這個人看得到的費用單，範圍同 `scope`，沒有 `accounting:read` 時只算自己建立的）。
- 欄位：`doc_date`、`account_id`、`description`、`amount`（含稅元，> 0）、`evidence`
  （`invoice`｜`receipt`；發票要有 `invoice_format`、`invoice_no`、`seller_tax_id`，可帶
  `invoice_date`、`deduction_code` 與 `amount_includes_tax`（金額含稅，只有格式 22 的
  種類可以勾））、`paid`
  （`paid` 要有 `pay_from`：`bank` 另要 `bank_account_id`，或 `cash`；`unpaid` 可填 `supplier_id`，
  沒有時是「其他」）、`attachment_ids`、`notes`。建立時另可帶 `bank_line_id`、`import_row_id`
  （只在建立時寫入，修改不會變）。
- 確認（`post`）：有發票時以 `split_inclusive(amount, "taxable")` 拆出未稅與稅額，借費用科目未稅、
  借 `input_vat` 稅額，並建立進項憑證（格式依發票種類，`vat.input_docs`）；收據全額借費用。
  已付款貸銀行帳戶的科目或 `cash`；未付款貸 `other_payable`（有供應商時帶往來對象，產生應付
  未沖項目，之後由付款單沖）。從進項發票匯入建立的（`import_row_id`）：未稅與稅額取匯入那一列，
  確認時檢查賣方統編、發票號碼相同且 `amount == 未稅 + 稅額`（否則 409 `import_row_mismatch`），
  並把那一列連到這張進項憑證（`register_import_rows` 由進項發票匯入的 Task 登記）。
- 作廢：草稿直接作廢；已確認的沖回傳票並作廢進項憑證（匯入的那一列回到「還沒入帳」）。未付款
  的應付已經被付款單沖掉、或進項憑證所屬期別已申報時不能作廢（`void.reason` 說明）。
- 誰看得到、誰能動（Ruling FINAL-I2-expense）：每個角色都能登記費用（`expense:write`），但沒有
  `accounting:read` 時清單、明細與附件只看得到自己建立的費用單（別人的與別家公司的一樣 404
  `doc_missing`，例如薪資不會被業務、倉管看到）；修改、確認、作廢別人建立的費用單要
  `accounting:write`（`visible`、`manageable`、`scope`）。
- `bank_line_id`：只有「已付款、從銀行帳戶付」的費用可以對到銀行明細（否則 409
  `bank_line_mismatch`，建立與確認時都檢查）；明細本身的檢查（還沒對上、沒有被別張單據占用、
  同帳戶、同方向、金額 `amount` 相同）在建立與確認時由 `recon.links.check` 做；確認時把明細
  標為對上這張費用單，作廢已確認的費用單時放回「還沒對上」。
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from sqlalchemy import BigInteger, Column, Date, func, select
from sqlmodel import Field

from src.core import clock
from src.core.problem import Problem
from src.core.tax import split_inclusive
from src.modules.erp import date_guard
from src.modules.erp.accounting import settings as acc_settings
from src.modules.erp.accounting.arap import common
from src.modules.erp.accounting.archive import attachments
from src.modules.erp.accounting.coa import roles, templates
from src.modules.erp.accounting.coa.entity import AccountRow
from src.modules.erp.accounting.coa.service import RoleAccounts
from src.modules.erp.accounting.recon import links
from src.modules.erp.accounting.vat import input_docs, periods
from src.modules.erp.accounting.voucher import messages, open_items
from src.modules.erp.accounting.voucher import service as voucher_service
from src.modules.erp.accounting.voucher.service import LineIn, VoucherIn
from src.modules.erp.common import docs, master
from src.modules.erp.common.docs import DocHeader
from src.platform import audit, permissions
from src.platform.context import CommandContext

KIND = "acc_expense"
PREFIX = "expense"
ATTACH = "expense"
MANUFACTURING = "manufacturing"
DESCRIPTION_MAX = 200
RECENT_DAYS = 90
COST_HINT = "這筆會在月底分攤到工單成本"

INVOICE = "invoice"
RECEIPT = "receipt"
EVIDENCE = (INVOICE, RECEIPT)
PAID = "paid"
UNPAID = "unpaid"
BANK = "bank"
CASH = "cash"


class ExpenseRow(DocHeader, table=True):
    __tablename__ = KIND

    account_id: uuid.UUID
    description: str
    amount: int = Field(sa_type=BigInteger)
    evidence: str
    invoice_format: str | None = None
    invoice_no: str | None = None
    seller_tax_id: str | None = None
    paid: str
    pay_from: str | None = None
    bank_account_id: uuid.UUID | None = None
    supplier_id: uuid.UUID | None = None
    deduction_code: str = "1"
    invoice_date: date | None = Field(default=None, sa_column=Column(Date, nullable=True))
    # 發票金額含稅（格式 22 的二聯式收銀機發票、交通票根；確認時帶到進項憑證，Ruling T19-m4）
    amount_includes_tax: bool = False
    bank_line_id: uuid.UUID | None = None
    import_row_id: uuid.UUID | None = None


docs.register_doc_table(KIND, ExpenseRow, code="EX", label="費用單", action_prefix=PREFIX)
links.register_doc(KIND, ExpenseRow, "/erp/money/expenses", "費用單")
audit.register_table(
    KIND,
    (
        "doc_date",
        "status",
        "account_id",
        "description",
        "amount",
        "evidence",
        "invoice_format",
        "invoice_no",
        "seller_tax_id",
        "paid",
        "pay_from",
        "bank_account_id",
        "supplier_id",
        "deduction_code",
        "invoice_date",
        "amount_includes_tax",
        "notes",
        "void_reason",
    ),
)

# 費用發票的扣抵選項（`GET /erp/options` 的 `deduction_codes`）：值是 401 的扣抵代號；不能扣抵
# 時（營業稅法第 19 條，例如交際費、員工私人用途）稅額計入費用，不記進項稅額
DEDUCTIBLE = "1"
NON_DEDUCTIBLE = "3"
DEDUCTION_LABELS: dict[str, str] = {
    DEDUCTIBLE: "可以扣抵（一般的進貨與費用）",
    NON_DEDUCTIBLE: "不能扣抵（例如交際費、送禮、員工私人用途）",
}


# --- 進項發票匯入的連結（由進項發票匯入的 Task 登記） ----------------------------------------


@dataclass(frozen=True)
class ImportRow:
    seller_tax_id: str
    invoice_no: str
    net: int
    tax: int


@dataclass(frozen=True)
class ImportRowHooks:
    """`load(ctx, row_id)`：匯入的那一列（不存在 404；已連結或已拒絕 409）；
    `link(ctx, row_id, input_doc_id)`：費用確認後連到它建立的進項憑證；
    `unlink(ctx, row_id)`：費用作廢時那一列回到「還沒入帳」。"""

    load: Callable[[CommandContext, uuid.UUID], ImportRow]
    link: Callable[[CommandContext, uuid.UUID, uuid.UUID], None]
    unlink: Callable[[CommandContext, uuid.UUID], None]


_IMPORT_ROWS: list[ImportRowHooks] = []


def register_import_rows(hooks: ImportRowHooks) -> None:
    _IMPORT_ROWS[:] = [hooks]


def _import_hooks() -> ImportRowHooks:
    if not _IMPORT_ROWS:
        raise Problem(
            409,
            "import_row_mismatch",
            "這張費用是從大平台進項發票建立的，但進項發票匯入還沒有啟用，請把費用作廢後重新登錄",
        )
    return _IMPORT_ROWS[0]


# --- 費用類別 ---------------------------------------------------------------------------------


def _making(ctx: CommandContext) -> bool:
    return MANUFACTURING in ctx.require_workspace().modules


def eligible(account: AccountRow, making: bool) -> bool:
    return (
        account.postable
        and account.archived_at is None
        and (account.category == roles.EXPENSE or (making and account.cost_class is not None))
    )


def category_label(ctx: CommandContext, account: AccountRow) -> str:
    """「店面房租（租金支出）」：自己（或最近的上層科目）在官方表上的名稱與科目名稱不同時，
    括號帶官方名稱；相同時只有名稱（官方科目的名稱不能改，所以多半是使用者加的細項）。"""
    key = acc_settings.get(ctx.db, account.company_id).coa_template
    table = templates.official_by_code(key)
    current: AccountRow | None = account
    for _ in range(10):
        if current is None:
            break
        official = table.get(current.template_code or current.code)
        if official is not None:
            return (
                account.name
                if official.name == account.name
                else (f"{account.name}（{official.name}）")
            )
        if current.parent_id is None:
            break
        current = ctx.db.get(
            AccountRow, {"company_id": current.company_id, "id": current.parent_id}
        )
    return account.name


def hint_of(account: AccountRow | None) -> str | None:
    return COST_HINT if account is not None and account.cost_class is not None else None


def categories(ctx: CommandContext) -> list[dict[str, Any]]:
    company_id = ctx.require_workspace().id
    making = _making(ctx)
    accounts = [
        a
        for a in ctx.db.execute(
            select(AccountRow).where(AccountRow.company_id == company_id).order_by(AccountRow.code)
        ).scalars()
        if eligible(a, making)
    ]
    since = ctx.now.astimezone(clock.TAIPEI).date() - timedelta(days=RECENT_DAYS)
    counts = dict(
        ctx.db.execute(  # type: ignore[arg-type]
            scope(
                ctx,
                select(ExpenseRow.account_id, func.count())
                .where(
                    ExpenseRow.workspace_id == company_id,
                    ExpenseRow.status != docs.VOIDED,
                    ExpenseRow.doc_date >= since,
                )
                .group_by(ExpenseRow.account_id),
            )
        ).all()
    )
    order = sorted(
        range(len(accounts)), key=lambda i: (-counts.get(accounts[i].id, 0), accounts[i].code)
    )
    return [
        {
            "account_id": str(accounts[i].id),
            "code": accounts[i].code,
            "label": category_label(ctx, accounts[i]),
            "explanation": accounts[i].explanation,
            "recent": counts.get(accounts[i].id, 0) > 0,
            "hint": hint_of(accounts[i]),
        }
        for i in order
    ]


def _category(ctx: CommandContext, raw: object) -> AccountRow:
    account_id = master.id_value(raw, "account_id", code="payload_invalid")
    if account_id is None:
        raise common.invalid("請選擇費用類別")
    company_id = ctx.require_workspace().id
    account = ctx.db.get(AccountRow, {"company_id": company_id, "id": account_id})
    if account is None:
        raise common.record_missing("費用類別")
    if not eligible(account, _making(ctx)):
        raise common.invalid(
            f"「{account.code} {account.name}」不是可以登記費用的科目，請從費用類別清單選擇"
        )
    return account


# --- 解析 -------------------------------------------------------------------------------------

BASE_KEYS = frozenset(
    {
        "doc_date",
        "account_id",
        "description",
        "amount",
        "evidence",
        "invoice_format",
        "invoice_no",
        "seller_tax_id",
        "paid",
        "pay_from",
        "bank_account_id",
        "supplier_id",
        "attachment_ids",
        "deduction_code",
        "invoice_date",
        "amount_includes_tax",
        "notes",
    }
)
CREATE_KEYS = BASE_KEYS | {"bank_line_id", "import_row_id"}


def _blank(value: object) -> bool:
    return value in (None, "")


@dataclass
class Parsed:
    fields: dict[str, Any]
    attachment_ids: list[uuid.UUID]


def _parse(ctx: CommandContext, body: dict[str, Any], creating: bool) -> Parsed:
    common.only_keys(body, CREATE_KEYS if creating else BASE_KEYS)
    when = common.doc_date(ctx, body.get("doc_date"), KIND, common.ONLY_OPENING)
    account = _category(ctx, body.get("account_id"))
    description = common.text(body.get("description"), "description", DESCRIPTION_MAX)
    if description is None:
        raise common.invalid(f"請簡單說明這筆花在什麼地方（{DESCRIPTION_MAX} 字以內）")
    total = common.amount(body.get("amount"), "金額", positive=True)
    evidence = body.get("evidence")
    if evidence not in EVIDENCE:
        raise common.invalid("請選擇憑證：有統一發票，或只有收據")
    fields: dict[str, Any] = {
        "doc_date": when,
        "account_id": account.id,
        "description": description,
        "amount": total,
        "evidence": evidence,
        "invoice_format": None,
        "invoice_no": None,
        "seller_tax_id": None,
        "deduction_code": DEDUCTIBLE,
        "invoice_date": None,
        "amount_includes_tax": False,
        "notes": common.notes(body),
    }
    if evidence == INVOICE:
        fmt = input_docs.invoice_format(body.get("invoice_format"))
        fields["invoice_format"] = fmt
        fields["invoice_no"] = input_docs.normalize_doc_no(body.get("invoice_no"), fmt)
        fields["seller_tax_id"] = input_docs.normalize_tax_id(body.get("seller_tax_id"))
        code = body.get("deduction_code", DEDUCTIBLE)
        if code in (None, ""):
            code = DEDUCTIBLE
        if code not in DEDUCTION_LABELS:
            raise common.invalid("請選擇這張發票能不能扣抵")
        fields["deduction_code"] = code
        fields["amount_includes_tax"] = input_docs.tax_included(
            body.get("amount_includes_tax"), input_docs.FORMAT_CODE_OF[fmt]
        )
        if not _blank(body.get("invoice_date")):
            day = common.date_value(body.get("invoice_date"), "發票日期")
            cycle = input_docs.cycle_of(ctx.db, ctx.require_workspace().id)
            if periods.period_of(day, cycle) > periods.period_of(when, cycle):
                # 發票日期決定進項憑證的申報期別：打錯成很久以後，扣抵會延到錯的期別
                # （Task 10 R1-m4）
                raise common.invalid(
                    "發票日期不能晚於費用日期所在的營業稅期；先付款、之後才拿到發票的話，"
                    "請在拿到發票後再登錄這筆費用"
                )
            fields["invoice_date"] = day
    elif (
        not all(
            _blank(body.get(k))
            for k in ("invoice_format", "invoice_no", "seller_tax_id", "invoice_date")
        )
        or body.get("deduction_code") not in (None, "", DEDUCTIBLE)
        or body.get("amount_includes_tax") not in (None, False)
    ):
        raise common.invalid("只有收據時不用填發票種類、發票號碼、賣方統編、發票日期與扣抵")
    paid = body.get("paid")
    if paid not in (PAID, UNPAID):
        raise common.invalid("請選擇已經付款，或還沒付")
    fields.update({"paid": paid, "pay_from": None, "bank_account_id": None, "supplier_id": None})
    if paid == PAID:
        pay_from = body.get("pay_from")
        if pay_from not in (BANK, CASH):
            raise common.invalid("請選擇從哪個帳戶付的：銀行帳戶或現金")
        fields["pay_from"] = pay_from
        if pay_from == BANK:
            fields["bank_account_id"] = common.bank_account(ctx, body.get("bank_account_id")).id
        elif not _blank(body.get("bank_account_id")):
            raise common.invalid("用現金付時不用選銀行帳戶")
        if not _blank(body.get("supplier_id")):
            raise common.invalid("已經付款的費用不用選供應商")
    else:
        if not _blank(body.get("pay_from")) or not _blank(body.get("bank_account_id")):
            raise common.invalid("還沒付款時不用選從哪個帳戶付")
        if not _blank(body.get("supplier_id")):
            _kind, fields["supplier_id"] = common.party(
                ctx, "supplier", body.get("supplier_id"), ("supplier",), "供應商"
            )
    ids = attachments.parse_ids(body.get("attachment_ids"))
    attachments.require_all(ctx, ids)
    if creating:
        for key in ("bank_line_id", "import_row_id"):
            if not _blank(body.get(key)):
                fields[key] = master.id_value(body.get(key), key, code="payload_invalid")
        if fields.get("bank_line_id") is not None:
            _check_bank_line(fields["paid"], fields["pay_from"])
            _check_line(ctx, fields["bank_line_id"], None, fields["bank_account_id"], total)
        if fields.get("import_row_id") is not None:
            if evidence != INVOICE:
                raise _import_mismatch(IMPORT_NEEDS_INVOICE)
            if _IMPORT_ROWS:
                row = _IMPORT_ROWS[0].load(ctx, fields["import_row_id"])
                _same_invoice(row, fields["seller_tax_id"], fields["invoice_no"])
    return Parsed(fields, ids)


IMPORT_NEEDS_INVOICE = "這筆費用是從大平台進項發票建立的，要選「有統一發票」"


def _same_invoice(row: ImportRow, seller_tax_id: str | None, invoice_no: str | None) -> None:
    if (row.seller_tax_id, row.invoice_no) != (seller_tax_id, invoice_no):
        raise _import_mismatch(
            f"這張費用的發票號碼或賣方統編和大平台的發票（{row.invoice_no}，賣方 "
            f"{row.seller_tax_id}）不同，請改回一樣的再確認"
        )


def _keep_import_invoice(doc: "ExpenseRow", fields: dict[str, Any]) -> None:
    """從大平台進項發票建立的費用（`import_row_id` 建立時就固定）：修改草稿不能把憑證、發票種類、
    賣方統編或發票號碼改離那一張發票（422）。"""
    if doc.import_row_id is None:
        return
    if fields["evidence"] != INVOICE:
        raise Problem(422, "import_row_mismatch", IMPORT_NEEDS_INVOICE)
    keys = ("invoice_format", "seller_tax_id", "invoice_no")
    if any(fields[k] != getattr(doc, k) for k in keys):
        raise Problem(
            422,
            "import_row_mismatch",
            "這筆費用是從大平台進項發票建立的，發票種類、賣方統編與發票號碼不能改；"
            "不是這張發票的話，請作廢這筆費用重新登錄",
        )


def _check_bank_line(paid: str, pay_from: str | None) -> None:
    if paid != PAID or pay_from != BANK:
        raise Problem(
            409,
            "bank_line_mismatch",
            "這筆銀行明細是從銀行帳戶付出的錢，費用要選「已經付款、從銀行帳戶付」",
        )


def _check_line(
    ctx: CommandContext,
    line_id: uuid.UUID,
    doc_id: uuid.UUID | None,
    bank_account_id: uuid.UUID | None,
    amount: int,
) -> Any:
    """銀行明細本身的檢查（費用的銀行金額是付出的 `amount`）。"""
    return links.check(
        ctx,
        line_id,
        kind=KIND,
        doc_id=doc_id,
        bank_method=True,
        bank_account_id=bank_account_id,
        movement=-amount,
    )


def _import_mismatch(message: str) -> Problem:
    return Problem(409, "import_row_mismatch", message)


# --- 誰看得到、誰能動 ---------------------------------------------------------------------------

READ_ALL = "accounting:read"
MANAGE_ALL = "accounting:write"


def _own(ctx: CommandContext, doc: "ExpenseRow") -> bool:
    me = docs.account_id(ctx)
    return me is not None and doc.created_by == me


def visible(ctx: CommandContext, doc: "ExpenseRow") -> bool:
    """有 `accounting:read`，或是自己建立的費用單。"""
    return permissions.has(ctx.roles, READ_ALL) or _own(ctx, doc)


def manageable(ctx: CommandContext, doc: "ExpenseRow") -> bool:
    """修改、確認、作廢：自己建立的，或有 `accounting:write`。"""
    return _own(ctx, doc) or permissions.has(ctx.roles, MANAGE_ALL)


def scope(ctx: CommandContext, stmt: Any) -> Any:
    """清單的範圍：沒有 `accounting:read` 時只列自己建立的。"""
    if permissions.has(ctx.roles, READ_ALL):
        return stmt
    me = docs.account_id(ctx)
    if me is None:
        return stmt.where(False)
    return stmt.where(ExpenseRow.created_by == me)


def _load(ctx: CommandContext, doc_id: str, version: int) -> "ExpenseRow":
    """命令要動的費用單：先確認看得到（看不到與不存在一樣 404，不比對版本也不加鎖），
    再加列鎖比對版本；別人建立的另要 `accounting:write`（403）。"""
    if not visible(ctx, docs.load(ctx, ExpenseRow, doc_id)):
        raise docs.doc_missing()
    doc = docs.load(ctx, ExpenseRow, doc_id, expect_version=version)
    if not manageable(ctx, doc):
        raise Problem(
            403, "permission_denied", "這張費用單是別人登記的，要由記帳士或老闆修改、確認或作廢"
        )
    return doc


# --- 命令 -------------------------------------------------------------------------------------


def create(ctx: CommandContext, body: dict[str, Any]) -> str:
    p = _parse(ctx, body, creating=True)
    doc = docs.new_doc(ctx, ExpenseRow, **p.fields)
    ctx.db.add(doc)
    ctx.db.flush()
    attachments.link_many(ctx, ATTACH, doc.id, p.attachment_ids)
    return str(doc.id)


def update(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    doc = _load(ctx, doc_id, version)
    docs.require_status(doc, docs.DRAFT, verb="修改")
    p = _parse(ctx, body, creating=False)
    _keep_import_invoice(doc, p.fields)
    for key, value in p.fields.items():
        setattr(doc, key, value)
    attachments.replace_links(ctx, ATTACH, doc.id, p.attachment_ids)
    docs.touch(ctx, doc)
    return str(doc.id)


def _split(ctx: CommandContext, doc: ExpenseRow) -> tuple[int, int, ImportRow | None]:
    """（未稅, 稅額, 匯入那一列）：收據全額是費用；發票以含稅拆；從匯入建立的取那一列
    （`import_row_id` 有值時一律檢查，不論草稿改成什麼）。"""
    if doc.import_row_id is not None and doc.evidence != INVOICE:
        raise _import_mismatch(IMPORT_NEEDS_INVOICE)
    if doc.evidence != INVOICE:
        return doc.amount, 0, None
    if doc.import_row_id is None:
        net, tax, _total = split_inclusive(doc.amount, "taxable")
        return net, tax, None
    row = _import_hooks().load(ctx, doc.import_row_id)
    _same_invoice(row, doc.seller_tax_id, doc.invoice_no)
    if doc.amount != row.net + row.tax:
        raise _import_mismatch(
            f"這張費用的金額 {common.yuan(doc.amount)} 元和大平台的發票（未稅 "
            f"{common.yuan(row.net)} 元＋稅額 {common.yuan(row.tax)} 元＝"
            f"{common.yuan(row.net + row.tax)} 元）不同，請改成一樣的金額再確認"
        )
    return row.net, row.tax, row


def _money_line(ctx: CommandContext, doc: ExpenseRow, memo: str) -> LineIn:
    company_id = ctx.require_workspace().id
    if doc.paid == PAID and doc.pay_from == BANK:
        bank = common.bank_account(ctx, str(doc.bank_account_id))
        return LineIn(account_id=bank.account_id, credit=doc.amount, memo=memo)
    role = RoleAccounts(ctx.db, company_id)
    if doc.paid == PAID:
        return LineIn(account_id=role.get("cash"), credit=doc.amount, memo=memo)
    return LineIn(
        account_id=role.get("other_payable"),
        credit=doc.amount,
        party_kind="supplier" if doc.supplier_id is not None else None,
        party_id=doc.supplier_id,
        memo=memo,
        invoice_no=doc.invoice_no,
        due_date=doc.doc_date,
    )


def post(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    common.only_keys(body, frozenset())
    doc = _load(ctx, doc_id, version)
    docs.require_status(doc, docs.DRAFT, verb="確認")
    company_id = ctx.require_workspace().id
    date_guard.check(ctx, doc.doc_date, KIND, only=common.ONLY_ACCOUNTING)
    account = _category(ctx, str(doc.account_id))
    if doc.supplier_id is not None and (
        voucher_service.party_kind_of(ctx.db, company_id, doc.supplier_id) != "supplier"
    ):
        raise common.record_missing("供應商")
    line = None
    if doc.bank_line_id is not None:
        _check_bank_line(doc.paid, doc.pay_from)
        line = _check_line(ctx, doc.bank_line_id, doc.id, doc.bank_account_id, doc.amount)
    net, tax, imported = _split(ctx, doc)
    memo = f"費用 {doc.doc_no} {doc.description}"[: voucher_service.MEMO_MAX]
    if doc.deduction_code == NON_DEDUCTIBLE:
        # 不能扣抵：稅額計入費用，不記進項稅額（營業稅法第 19 條）
        lines = [LineIn(account_id=account.id, debit=net + tax, memo=memo)]
    else:
        lines = [LineIn(account_id=account.id, debit=net, memo=memo)]
    if tax and doc.deduction_code != NON_DEDUCTIBLE:
        input_vat = RoleAccounts(ctx.db, company_id).get("input_vat")
        lines.append(LineIn(account_id=input_vat, debit=tax, memo=memo))
    lines.append(_money_line(ctx, doc, memo))
    voucher_id = voucher_service.create_and_post(
        ctx,
        VoucherIn(
            voucher_date=doc.doc_date,
            summary=_summary(ctx, doc, net, tax),
            lines=lines,
            kind=messages.AUTO,
            source_kind=KIND,
            source_id=str(doc.id),
            source_doc_kind=KIND,
            source_doc_id=doc.id,
            source_doc_no=doc.doc_no,
        ),
    )
    if doc.evidence == INVOICE:
        assert doc.invoice_format is not None and doc.invoice_no is not None
        assert doc.seller_tax_id is not None
        row = input_docs.create(
            ctx,
            doc_no=doc.invoice_no,
            seller_tax_id=doc.seller_tax_id,
            doc_date=doc.invoice_date or doc.doc_date,
            format_code=input_docs.FORMAT_CODE_OF[doc.invoice_format],
            net=net,
            tax=tax,
            deduction_code=doc.deduction_code,
            source_kind=KIND,
            source_id=doc.id,
            source_doc_no=doc.doc_no,
            amount_includes_tax=doc.amount_includes_tax,
        )
        if imported is not None and doc.import_row_id is not None:
            _import_hooks().link(ctx, doc.import_row_id, row.id)
    if line is not None:
        links.mark_matched(
            ctx, line, kind=KIND, doc_id=doc.id, doc_no=doc.doc_no, voucher_id=voucher_id
        )
    docs.mark_posted(ctx, doc)
    return str(doc.id)


def _summary(ctx: CommandContext, doc: ExpenseRow, net: int, tax: int) -> str:
    pay = payment_label(ctx, doc)
    if tax and doc.deduction_code == NON_DEDUCTIBLE:
        text = (
            f"費用 {doc.doc_no} {doc.description}：{common.yuan(net + tax)} 元"
            f"（發票稅額 {common.yuan(tax)} 元不能扣抵，計入費用），{pay}"
        )
    elif tax:
        text = (
            f"費用 {doc.doc_no} {doc.description}：未稅 {common.yuan(net)} 元、"
            f"進項稅額 {common.yuan(tax)} 元，{pay}"
        )
    else:
        text = f"費用 {doc.doc_no} {doc.description}：{common.yuan(doc.amount)} 元，{pay}"
    if len(text) > voucher_service.SUMMARY_MAX:
        text = text[: voucher_service.SUMMARY_MAX - 1] + "…"
    return text


def _input_doc(ctx: CommandContext, doc: ExpenseRow) -> input_docs.InputDocRow | None:
    return input_docs.for_source(ctx.db, doc.workspace_id, KIND, doc.id)


def blockers(ctx: CommandContext, doc: ExpenseRow) -> list[docs.VoidBlocker]:
    if doc.status != docs.POSTED:
        return []
    out: list[docs.VoidBlocker] = []
    if common.used_elsewhere(ctx.db, doc.workspace_id, KIND, doc.id):
        out.append(
            docs.VoidBlocker(
                "這筆費用已經用付款單付掉了，請先作廢那張付款單，再作廢這張費用單",
                alternative_kind=None,
            )
        )
    row = _input_doc(ctx, doc)
    if row is not None and periods.is_filed(ctx.db, doc.workspace_id, row.vat_period, lock=True):
        cycle = input_docs.cycle_of(ctx.db, doc.workspace_id)
        out.append(
            docs.VoidBlocker(
                f"這張發票已經在{periods.label(row.vat_period, cycle)}的營業稅申報扣抵，"
                "不能作廢；請記帳士處理"
            )
        )
    return out


def void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    common.only_keys(body, frozenset({"reason"}))
    reason = docs.void_reason(body.get("reason"))
    doc = _load(ctx, doc_id, version)
    docs.require_status(doc, docs.DRAFT, docs.POSTED, verb="作廢")
    if doc.status == docs.POSTED:
        company_id = doc.workspace_id
        voucher = common.posted_voucher(ctx.db, company_id, KIND, doc.id)
        if voucher is not None:
            # 先鎖住費用產生的應付項目，再判斷有沒有被付款單沖掉（與並行的付款同一個加鎖順序）
            ids = [i.id for i in common.voucher_items(ctx.db, company_id, voucher.id)]
            open_items.lock_items(ctx.db, company_id, ids)
        docs.ensure_voidable(blockers(ctx, doc))
        common.undo(ctx, KIND, doc, reason)
        links.release(ctx, KIND, doc.id)
        input_docs.void_for_source(ctx, KIND, doc.id, f"費用單 {doc.doc_no} 作廢：{reason}")
        if doc.import_row_id is not None and doc.evidence == INVOICE and _IMPORT_ROWS:
            _IMPORT_ROWS[0].unlink(ctx, doc.import_row_id)
    docs.mark_voided(ctx, doc, reason)
    return str(doc.id)


# --- 輸出 -------------------------------------------------------------------------------------


def _supplier_name(ctx: CommandContext, doc: ExpenseRow) -> str | None:
    return common.party_name(ctx.db, doc.workspace_id, "supplier", doc.supplier_id)


def payment_label(ctx: CommandContext, doc: ExpenseRow) -> str:
    if doc.paid == PAID and doc.pay_from == CASH:
        return "已用現金付"
    if doc.paid == PAID:
        name = common.bank_name(ctx.db, doc.workspace_id, doc.bank_account_id)
        return f"已從{name or '銀行帳戶'}付"
    name = _supplier_name(ctx, doc)
    return f"還沒付，付給{name}" if name else "還沒付"


def _account(ctx: CommandContext, doc: ExpenseRow) -> AccountRow | None:
    return ctx.db.get(AccountRow, {"company_id": doc.workspace_id, "id": doc.account_id})


def _actions(doc: ExpenseRow) -> tuple[dict[str, str] | None, list[dict[str, str]]]:
    if doc.status != docs.DRAFT:
        return None, []
    return {"verb": "post", "label": "確認費用"}, [
        {"verb": "update", "label": "修改費用"},
        {"verb": "void", "label": "作廢費用"},
    ]


def out(ctx: CommandContext, doc: ExpenseRow) -> dict[str, Any]:
    account = _account(ctx, doc)
    next_action, secondary = _actions(doc)
    may_manage = manageable(ctx, doc)
    if not may_manage:
        next_action, secondary = None, []
    data = docs.header_out(
        doc,
        lines=[],
        flow=[],
        void=docs.void_out(
            blockers(ctx, doc),
            allowed_status=may_manage and doc.status in (docs.DRAFT, docs.POSTED),
        ),
        next_action=next_action,
    )
    row = _input_doc(ctx, doc)
    data.update(
        {
            "status_label": docs.status_label(doc),
            "secondary_actions": secondary,
            "account_id": str(doc.account_id),
            "category_label": category_label(ctx, account) if account is not None else "",
            "description": doc.description,
            "amount": doc.amount,
            "evidence": doc.evidence,
            "invoice_format": doc.invoice_format,
            "invoice_format_label": (
                input_docs.INVOICE_FORMAT_LABELS[doc.invoice_format]
                if doc.invoice_format is not None
                else None
            ),
            "invoice_no": doc.invoice_no,
            "seller_tax_id": doc.seller_tax_id,
            "invoice_date": doc.invoice_date.isoformat() if doc.invoice_date else None,
            "amount_includes_tax": doc.amount_includes_tax,
            "deduction_code": doc.deduction_code if doc.evidence == INVOICE else None,
            "deduction_label": (
                DEDUCTION_LABELS[doc.deduction_code] if doc.evidence == INVOICE else None
            ),
            "paid": doc.paid,
            "pay_from": doc.pay_from,
            "bank_account_id": str(doc.bank_account_id) if doc.bank_account_id else None,
            "bank_account_name": common.bank_name(ctx.db, doc.workspace_id, doc.bank_account_id),
            "supplier_id": str(doc.supplier_id) if doc.supplier_id else None,
            "supplier_name": _supplier_name(ctx, doc),
            "payment_label": payment_label(ctx, doc),
            "hint": hint_of(account),
            "bank_line_id": str(doc.bank_line_id) if doc.bank_line_id else None,
            "import_row_id": str(doc.import_row_id) if doc.import_row_id else None,
            "input_doc_id": str(row.id) if row is not None else None,
            "vouchers": common.vouchers_of(ctx.db, doc.workspace_id, KIND, doc.id),
            "attachments": attachments.of_owner(ctx.db, doc.workspace_id, ATTACH, doc.id),
        }
    )
    return data


def summary(ctx: CommandContext, doc: ExpenseRow) -> dict[str, Any]:
    account = _account(ctx, doc)
    return {
        "id": str(doc.id),
        "doc_no": doc.doc_no,
        "doc_date": doc.doc_date.isoformat(),
        "status": doc.status,
        "party_name": _supplier_name(ctx, doc) if doc.paid == UNPAID else None,
        "total": doc.amount,
        "description": doc.description,
        "category_label": category_label(ctx, account) if account is not None else "",
        "payment_label": payment_label(ctx, doc),
        "row_version": doc.row_version,
    }
