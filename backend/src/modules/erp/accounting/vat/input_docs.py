"""進項憑證（細部設計 §5.8，`acc_input_doc`）。

權威鍵是（賣方統編, 憑證號碼）：同一組只能有一張有效的憑證（409 `input_doc_taken`，訊息
「發票 {號碼}（賣方 {統編}）已經登錄過了，在 {來源單據}」）；作廢的不佔號碼。

**格式代號**（401 的法規規則，使用者只選白話的發票種類，`INVOICE_FORMAT_LABELS`）：
`triplicate`、`computer` → 21；`cash_register_duplicate`、`other_with_tax` → 22；
`cash_register_triplicate`、`e_invoice` → 25。進貨退出或折讓：原憑證 21、25 → 23，22 → 24
（`allowance_code`）。扣抵代號預設 1（進貨及費用）。所屬期別預設依憑證日期
（`periods.default_period`：已申報的期別順延到下一期）。
**金額含稅**（`amount_includes_tax`，Ruling T19-m4，法規待查證）：只有格式 22 可以勾；勾了的憑證在
媒體檔寫含稅金額、稅額 0（二聯式收銀機發票、交通票根），沒勾的照未稅與稅額寫。改成其他格式時清掉。

**來源單據（多對一，`acc_input_doc_source`）**：一張發票可以對到好幾張來源單據（月結彙開的發票
對到好幾張進貨單或委外完工入庫單）。每張來源單據最多掛在一張有效的憑證上。
- 事件自動建立的憑證（`merges`）：金額是有效來源的合計。同賣方、同號碼的另一張來源到了 → 加上
  它的金額並記連結；來源作廢 → 扣掉它的金額，沒有來源了憑證作廢。
- 手動登錄或費用單建立的憑證：金額是使用者登錄的；之後同一張發票的來源單據只記連結（不改金額）。
  建立它的費用單作廢時憑證作廢。

**自動建立**（`engine.register_after`，與事件的傳票同一個交易）：
- `purchasing.receipt_posted` 有供應商發票號碼時：金額取事件的未稅合計與稅額，格式預設 25；
- `purchasing.supplier_invoice_set`：進貨單已過帳後補填號碼。金額取這張進貨單已入帳傳票的
  `input_vat`（稅額）與其他借方（存貨／費用）合計；傳票還沒產生時取進貨事件的金額。同一張進貨單
  改號碼時：憑證只有它一張來源就直接改號碼，否則從原憑證拿掉再掛到新號碼。進貨單有了憑證時，之前
  已過帳的進貨退出單一併建立退出折讓（`pending_allowances`）。供應商沒有合法統編時這筆事件入帳
  失敗（422 `input_doc_seller_missing`，列在入帳待處理），補上統編後重新入帳；
- `purchasing.subcontract_fee_posted` 有發票號碼時（格式預設 25）；
- `purchasing.return_posted`：原進貨單有進項憑證時建立格式 23／24 的退出折讓（號碼是退出單號，
  `original_doc_id` 連原憑證）；
- 上面這些來源的作廢（反向事件）從憑證拿掉那張來源。
有傳票的事件（進貨、委外加工費、退出）賣方沒有合法統編時不建立、不讓傳票失敗，在傳票加提醒
`input_doc_not_created`；進貨單繼續列在 `missing_supplier_invoices`（`reason` 說明原因）。

**命令**（`accounting:write`）：`input_doc.create`（手動登錄）、`input_doc.update`（自動建立的只能
改格式、扣抵代號、所屬期別與「金額含稅」；手動的全部可改）、`input_doc.void`（只限手動登錄的；自動建立的跟著
來源單據作廢）。所屬期別已申報時不能改（409 `vat_period_filed`），所屬期別不能早於憑證日期的期別。

**查詢**：`list_out`（`GET /input-docs`）、`missing_supplier_invoices(db, company_id, yyyymm)`。
"""

import unicodedata
import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import BigInteger, Column, Date, select
from sqlalchemy import text as sql
from sqlmodel import Field, Session, SQLModel

from src.core import clock
from src.core.problem import Problem
from src.modules.company import tax_id as tax_ids
from src.modules.erp.accounting import settings as acc_settings
from src.modules.erp.accounting.coa.service import RoleAccounts
from src.modules.erp.accounting.posting import engine, rules
from src.modules.erp.accounting.vat import periods
from src.modules.erp.accounting.voucher import display, messages
from src.modules.erp.accounting.voucher import service as voucher_service
from src.modules.erp.accounting.voucher.entity import VoucherRow
from src.modules.erp.common import docs, master, routes
from src.modules.erp.parties import service as parties
from src.modules.erp.purchasing.entity import ReceiptRow, ReturnRow
from src.modules.erp.purchasing.receipts import invoice_no
from src.platform import audit
from src.platform.context import CommandContext
from src.platform.events import BusinessEventRow

TABLE = "acc_input_doc"
PREFIX = "input_doc"
MANUAL = "manual"
ACTIVE = "active"
VOIDED = "voided"
STATUS_LABELS = {ACTIVE: "有效", VOIDED: "已作廢"}
DOC_NO_MAX = 30
VOID_REASON_MAX = docs.VOID_REASON_MAX

# 白話的發票種類（`GET /erp/options` 的 `invoice_formats`；費用單接受的值）
INVOICE_FORMAT_LABELS: dict[str, str] = {
    "e_invoice": "電子發票",
    "triplicate": "三聯式手開發票",
    "computer": "三聯式電腦打的發票",
    "cash_register_triplicate": "三聯式收銀機發票",
    "cash_register_duplicate": "二聯式收銀機發票（有打統編）",
    "other_with_tax": "其他有寫稅額的憑證（例如水電費、電話費帳單）",
}
# 法規規則：白話選項 → 401 格式代號
FORMAT_CODE_OF: dict[str, str] = {
    "triplicate": "21",
    "computer": "21",
    "cash_register_duplicate": "22",
    "other_with_tax": "22",
    "cash_register_triplicate": "25",
    "e_invoice": "25",
}
# 401 格式代號的白話名稱（清單的「格式」欄）
FORMAT_CODE_LABELS: dict[str, str] = {
    "21": "三聯式發票",
    "22": "二聯式收銀機發票或有稅額的其他憑證",
    "23": "進貨退出或折讓（三聯式、電子發票）",
    "24": "進貨退出或折讓（二聯式、其他憑證）",
    "25": "收銀機三聯式或電子發票",
}
# 扣抵代號（401 的法規代號）
DEDUCTION_LABELS: dict[str, str] = {
    "1": "進貨及費用",
    "2": "固定資產",
    "3": "不得扣抵的進貨及費用",
    "4": "不得扣抵的固定資產",
}
# 自動建立的預設格式（使用者之後可以改）
AUTO_FORMAT = "25"
# 「金額含稅」註記（Ruling T19-m4，法規待查證）：格式 22 裡二聯式收銀機發票與交通票根只印含稅
# 金額，媒體檔寫含稅金額、稅額 0；其他載有稅額的憑證照未稅與稅額寫。註記是登錄時勾選的事實，
# 只有格式 22 可以勾（`GET /erp/options` 的 `invoice_formats[].tax_included_label` 不是 null
# 的種類；`tax_included_default` 是選這個種類時的預設勾選）
TAX_INCLUDED_FORMAT = "22"
TAX_INCLUDED_LABEL = "金額含稅（二聯式收銀機發票、火車高鐵等交通票根只印含稅金額時勾選）"
TAX_INCLUDED_DEFAULT: frozenset[str] = frozenset({"cash_register_duplicate"})


def invoice_format_options() -> list[dict[str, Any]]:
    """`GET /erp/options` 的 `invoice_formats`：`[{value, label, tax_included_label,
    tax_included_default}]`。"""
    return [
        {
            "value": value,
            "label": label,
            "tax_included_label": (
                TAX_INCLUDED_LABEL if FORMAT_CODE_OF[value] == TAX_INCLUDED_FORMAT else None
            ),
            "tax_included_default": value in TAX_INCLUDED_DEFAULT,
        }
        for value, label in INVOICE_FORMAT_LABELS.items()
    ]


def tax_included(value: object, format_code: str) -> bool:
    """「金額含稅」註記：沒給是 False；只有格式 22 可以是 True（否則 422）。"""
    if value in (None, False):
        return False
    if value is not True:
        raise Problem(422, "payload_invalid", "「金額含稅」只能選是或否")
    if format_code != TAX_INCLUDED_FORMAT:
        raise Problem(
            422,
            "payload_invalid",
            "只有二聯式收銀機發票或其他有寫稅額的憑證可以勾選「金額含稅」",
        )
    return True


WARN_NOT_CREATED = "input_doc_not_created"
messages.register_warning(
    WARN_NOT_CREATED,
    "供應商資料沒有合法的統一編號，沒有自動建立進項憑證；請在供應商資料補上統一編號，"
    "再到進貨單補填一次供應商發票",
)
# 使用者登錄的憑證來源（金額照登錄的，不併入其他來源）
EXPENSE_SOURCE = "acc_expense"
USER_SOURCES = frozenset({MANUAL, EXPENSE_SOURCE})


def deductible(code: str) -> bool:
    """扣抵代號 1、2 可以扣抵；3、4 不得扣抵。"""
    return code in ("1", "2")


def allowance_code(original: str) -> str:
    """退出折讓的格式代號：原憑證 21、25 → 23，22 → 24。"""
    return "24" if original == "22" else "23"


class InputDocRow(SQLModel, table=True):
    __tablename__ = TABLE

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    doc_no: str
    seller_tax_id: str
    doc_date: date = Field(sa_column=Column(Date, nullable=False))
    format_code: str
    net: int = Field(sa_column=Column(BigInteger, nullable=False))
    tax: int = Field(sa_column=Column(BigInteger, nullable=False))
    deduction_code: str = "1"
    vat_period: str
    source_kind: str
    source_id: uuid.UUID | None = None
    source_doc_no: str | None = None
    original_doc_id: uuid.UUID | None = None
    # 金額含稅（格式 22 的二聯式收銀機發票與交通票根；媒體檔寫含稅金額、稅額 0）
    amount_includes_tax: bool = False
    status: str = ACTIVE
    void_reason: str | None = None
    row_version: int = 1
    created_at: datetime = master.tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = master.tz(nullable=False)  # type: ignore[assignment]


class InputDocSourceRow(SQLModel, table=True):
    __tablename__ = "acc_input_doc_source"

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    input_doc_id: uuid.UUID
    source_kind: str
    source_id: uuid.UUID
    source_doc_no: str | None = None
    net: int = Field(sa_column=Column(BigInteger, nullable=False))
    tax: int = Field(sa_column=Column(BigInteger, nullable=False))
    status: str = ACTIVE
    created_at: datetime = master.tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = master.tz(nullable=False)  # type: ignore[assignment]


audit.register_target(PREFIX, "進項憑證")
audit.register_table(
    TABLE,
    (
        "doc_no",
        "seller_tax_id",
        "doc_date",
        "format_code",
        "net",
        "tax",
        "deduction_code",
        "vat_period",
        "amount_includes_tax",
        "status",
        "void_reason",
    ),
)


# --- 共用 -------------------------------------------------------------------------------------


def _invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


def cycle_of(db: Session, company_id: uuid.UUID) -> str:
    return acc_settings.get(db, company_id).vat_cycle


# 平台手續費的發票（大平台進項發票匯入時與撥款扣的手續費相符，自動建立；來源是匯入的那一列）
PLATFORM_FEE_SOURCE = "platform_fee"


def source_label(kind: str, doc_no: str | None) -> str:
    """「費用單 EX-202611-0001」；手動登錄的是「手動登錄的進項憑證」。"""
    if kind == MANUAL:
        return "手動登錄的進項憑證"
    if kind == PLATFORM_FEE_SOURCE:
        return "平台手續費的發票"
    try:
        noun = docs.doc_table(kind).label
    except KeyError:
        noun = "其他單據"
    return f"{noun} {doc_no}" if doc_no else noun


def find_active(
    db: Session, company_id: uuid.UUID, seller_tax_id: str, doc_no: str
) -> InputDocRow | None:
    stmt = select(InputDocRow).where(
        InputDocRow.company_id == company_id,
        InputDocRow.seller_tax_id == seller_tax_id,
        InputDocRow.doc_no == doc_no,
        InputDocRow.status == ACTIVE,
    )
    return db.execute(stmt).scalars().first()


def taken(row: InputDocRow) -> Problem:
    where = source_label(row.source_kind, row.source_doc_no)
    return Problem(
        409,
        "input_doc_taken",
        f"發票 {row.doc_no}（賣方 {row.seller_tax_id}）已經登錄過了，在 {where}",
        detail={
            "input_doc_id": str(row.id),
            "source_kind": row.source_kind,
            "source_id": str(row.source_id) if row.source_id else None,
            "source_doc_no": row.source_doc_no,
        },
    )


def merges(row: InputDocRow) -> bool:
    """事件自動建立的憑證（進貨、委外加工費、退出折讓）：金額是有效來源的合計，同一張發票的
    其他來源單據會併進來。手動登錄或費用單建立的憑證，金額是使用者登錄的，來源只記連結。"""
    return row.source_kind not in USER_SOURCES


def _active_link(
    db: Session, company_id: uuid.UUID, source_kind: str, source_id: uuid.UUID
) -> InputDocSourceRow | None:
    stmt = select(InputDocSourceRow).where(
        InputDocSourceRow.company_id == company_id,
        InputDocSourceRow.source_kind == source_kind,
        InputDocSourceRow.source_id == source_id,
        InputDocSourceRow.status == ACTIVE,
    )
    return db.execute(stmt).scalars().first()


def links_of(db: Session, row: InputDocRow) -> list[InputDocSourceRow]:
    """憑證的有效來源，依連上的先後。"""
    stmt = (
        select(InputDocSourceRow)
        .where(
            InputDocSourceRow.company_id == row.company_id,
            InputDocSourceRow.input_doc_id == row.id,
            InputDocSourceRow.status == ACTIVE,
        )
        .order_by(InputDocSourceRow.created_at, InputDocSourceRow.id)
    )
    return list(db.execute(stmt).scalars())


def for_source(
    db: Session, company_id: uuid.UUID, source_kind: str, source_id: uuid.UUID
) -> InputDocRow | None:
    """來源單據目前掛著的有效進項憑證。"""
    link = _active_link(db, company_id, source_kind, source_id)
    if link is None:
        return None
    row = db.get(InputDocRow, {"company_id": company_id, "id": link.input_doc_id})
    return row if row is not None and row.status == ACTIVE else None


def _add_link(
    ctx: CommandContext,
    row: InputDocRow,
    source_kind: str,
    source_id: uuid.UUID,
    source_doc_no: str | None,
    net: int,
    tax: int,
) -> None:
    ctx.db.add(
        InputDocSourceRow(
            company_id=row.company_id,
            id=uuid.uuid4(),
            input_doc_id=row.id,
            source_kind=source_kind,
            source_id=source_id,
            source_doc_no=source_doc_no,
            net=net,
            tax=tax,
            status=ACTIVE,
            created_at=ctx.now,
            updated_at=ctx.now,
        )
    )
    ctx.db.flush()


def link_source(
    ctx: CommandContext,
    row: InputDocRow,
    source_kind: str,
    source_id: uuid.UUID,
    source_doc_no: str | None,
    net: int,
    tax: int,
) -> None:
    """把另一張來源單據掛到既有的憑證：自動建立的憑證加上它的金額，其他的只記連結。"""
    hold_period(ctx.db, row)
    _add_link(ctx, row, source_kind, source_id, source_doc_no, net, tax)
    if merges(row):
        row.net += net
        row.tax += tax
        _touch(ctx, row)
        ctx.db.flush()


def create(
    ctx: CommandContext,
    *,
    doc_no: str,
    seller_tax_id: str,
    doc_date: date,
    format_code: str,
    net: int,
    tax: int,
    source_kind: str,
    source_id: uuid.UUID | None,
    source_doc_no: str | None,
    original_doc_id: uuid.UUID | None = None,
    deduction_code: str = "1",
    vat_period: str | None = None,
    amount_includes_tax: bool = False,
) -> InputDocRow:
    """建立一張有效的進項憑證（來源單據一併記連結）；（賣方統編, 號碼）已有有效憑證時 409
    `input_doc_taken`。"""
    company_id = ctx.require_workspace().id
    existing = find_active(ctx.db, company_id, seller_tax_id, doc_no)
    if existing is not None:
        raise taken(existing)
    cycle = cycle_of(ctx.db, company_id)
    row = InputDocRow(
        company_id=company_id,
        id=uuid.uuid4(),
        doc_no=doc_no,
        seller_tax_id=seller_tax_id,
        doc_date=doc_date,
        format_code=format_code,
        net=net,
        tax=tax,
        deduction_code=deduction_code,
        amount_includes_tax=amount_includes_tax and format_code == TAX_INCLUDED_FORMAT,
        # 指定的期別已申報時順延到之後第一個還沒申報的期別（例如撥款晚確認、平台手續費的發票
        # 所屬期別已申報；施行細則第 29 條：當期未申報的進項憑證可延到以後期別扣抵）
        vat_period=(
            periods.open_from(ctx.db, company_id, vat_period, cycle, lock=True)
            if vat_period
            else periods.default_period(ctx.db, company_id, doc_date, cycle, lock=True)
        ),
        source_kind=source_kind,
        source_id=source_id,
        source_doc_no=source_doc_no,
        original_doc_id=original_doc_id,
        status=ACTIVE,
        created_at=ctx.now,
        updated_at=ctx.now,
    )
    ctx.db.add(row)
    ctx.db.flush()
    if source_id is not None:
        _add_link(ctx, row, source_kind, source_id, source_doc_no, net, tax)
    return row


def _touch(ctx: CommandContext, row: InputDocRow) -> None:
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)


def void_row(ctx: CommandContext, row: InputDocRow, reason: str) -> None:
    """憑證作廢，它的來源連結一併作廢（那些來源單據回到「沒有進項憑證」）。"""
    row.status = VOIDED
    row.void_reason = reason[:VOID_REASON_MAX]
    _touch(ctx, row)
    for link in links_of(ctx.db, row):
        link.status = VOIDED
        link.updated_at = ctx.now
        ctx.db.add(link)
    ctx.db.flush()


def _detach(ctx: CommandContext, link: InputDocSourceRow, reason: str) -> InputDocRow | None:
    """拿掉一張來源：自動建立的憑證扣掉它的金額，沒有來源了就作廢；建立憑證的費用單作廢時
    憑證跟著作廢；手動登錄的憑證只拿掉連結。回傳受影響的憑證。"""
    link.status = VOIDED
    link.updated_at = ctx.now
    ctx.db.add(link)
    ctx.db.flush()
    row = ctx.db.get(InputDocRow, {"company_id": link.company_id, "id": link.input_doc_id})
    if row is None or row.status != ACTIVE:
        return None
    hold_period(ctx.db, row)
    own = (row.source_kind, row.source_id) == (link.source_kind, link.source_id)
    if not merges(row):
        if own:
            void_row(ctx, row, reason)
        return row
    row.net = max(row.net - link.net, 0)
    row.tax = max(row.tax - link.tax, 0)
    remaining = links_of(ctx.db, row)
    if not remaining:
        void_row(ctx, row, reason)
        return row
    if own:
        # 建立憑證的那張來源作廢了：來源欄改成還在的第一張
        first = remaining[0]
        row.source_kind, row.source_id = first.source_kind, first.source_id
        row.source_doc_no = first.source_doc_no
    _touch(ctx, row)
    ctx.db.flush()
    return row


def void_for_source(
    ctx: CommandContext, source_kind: str, source_id: uuid.UUID, reason: str
) -> list[uuid.UUID]:
    """來源單據作廢：從它掛著的憑證拿掉（見 `_detach`），回傳受影響的憑證 id。"""
    company_id = ctx.require_workspace().id
    out: list[uuid.UUID] = []
    while (link := _active_link(ctx.db, company_id, source_kind, source_id)) is not None:
        row = _detach(ctx, link, reason)
        if row is not None:
            out.append(row.id)
    return out


def hold_period(db: Session, row: InputDocRow) -> None:
    """不擋、但以共享鎖讀憑證所屬期別列：來源單據作廢等一定要完成的寫入（Task 10 偏差 4、5）
    也和標記已申報排隊，標記已申報才看得到這筆變動（準備後的變動檢查擋下，Task 19 I1）。"""
    periods.is_filed(db, row.company_id, row.vat_period, lock=True)


def require_period_open(db: Session, company_id: uuid.UUID, row: InputDocRow) -> None:
    if periods.is_filed(db, company_id, row.vat_period, lock=True):
        raise periods.filed_problem(row.vat_period, cycle_of(db, company_id))


# --- 自動建立（事件之後） ---------------------------------------------------------------------


def _valid_tax_id(value: object) -> str | None:
    try:
        return tax_ids.validate(value)
    except Problem:
        return None


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _date(value: object, fallback: date) -> date:
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return fallback
    return fallback


def _payload(event: BusinessEventRow) -> dict[str, Any]:
    return dict(event.payload) if isinstance(event.payload, dict) else {}


def _net_of(payload: dict[str, Any]) -> int:
    by_tax = payload.get("net_by_tax")
    if isinstance(by_tax, dict):
        return sum(_int(v) for v in by_tax.values())
    return _int(payload.get("net"))


def _warn(ctx: CommandContext, voucher_id: uuid.UUID | None) -> None:
    if voucher_id is None:
        return
    voucher = voucher_service.load(ctx, voucher_id)
    codes = list(voucher.warnings or [])
    if WARN_NOT_CREATED not in codes:
        voucher.warnings = [*codes, WARN_NOT_CREATED]
        ctx.db.add(voucher)
        ctx.db.flush()


def _redate(ctx: CommandContext, row: InputDocRow, doc_date: date) -> None:
    """憑證日期改了：申報期別早於新日期的期別時改成新日期的預設期別。"""
    row.doc_date = doc_date
    cycle = cycle_of(ctx.db, row.company_id)
    if row.vat_period < periods.period_of(doc_date, cycle):
        row.vat_period = periods.default_period(ctx.db, row.company_id, doc_date, cycle, lock=True)


def _auto(
    ctx: CommandContext,
    voucher_id: uuid.UUID | None,
    *,
    doc_no: str | None,
    seller: object,
    doc_date: date,
    net: int,
    tax: int,
    source_kind: str,
    source_id: uuid.UUID,
    source_doc_no: str | None,
    format_code: str = AUTO_FORMAT,
    original_doc_id: uuid.UUID | None = None,
    strict: bool = False,
) -> InputDocRow | None:
    """事件自動建立進項憑證，或掛到同一張發票（同賣方、同號碼）已有的憑證。賣方沒有合法統編時
    不建立：有傳票時在傳票加提醒，回傳 None。

    `strict`（補填供應商發票，事件沒有傳票）：會改到所屬期別已申報的憑證（再補填改了號碼、日期或
    金額，或掛到已申報期別的同一張發票）時 409 `vat_period_filed`，事件列在入帳待處理（Task 10
    M8）；重新開啟那一期後再按「重新入帳」。有傳票的事件（進貨入帳等）不在這裡擋，入帳不能因此
    失敗（Task 10 偏差 4、5），差異在營業稅第 4 步說明。"""

    def guard(row: InputDocRow) -> None:
        if strict:
            require_period_open(ctx.db, row.company_id, row)
        else:
            hold_period(ctx.db, row)

    if doc_no is None or net < 0 or tax < 0:
        return None
    seller_tax_id = _valid_tax_id(seller)
    if seller_tax_id is None:
        _warn(ctx, voucher_id)
        return None
    company_id = ctx.require_workspace().id
    existing = find_active(ctx.db, company_id, seller_tax_id, doc_no)
    link = _active_link(ctx.db, company_id, source_kind, source_id)
    if link is not None:
        mine = ctx.db.get(InputDocRow, {"company_id": company_id, "id": link.input_doc_id})
        assert mine is not None
        if existing is not None and existing.id == mine.id:
            # 同一張發票再補填一次（例如改日期）：更新這張來源的金額
            single = len(links_of(ctx.db, mine)) == 1
            if (link.net, link.tax) != (net, tax) or (single and mine.doc_date != doc_date):
                guard(mine)
            if merges(mine):
                mine.net += net - link.net
                mine.tax += tax - link.tax
            link.net, link.tax = net, tax
            ctx.db.add(link)
            if single:
                _redate(ctx, mine, doc_date)
            _touch(ctx, mine)
            ctx.db.flush()
            return mine
        guard(mine)
        if existing is None and merges(mine) and len(links_of(ctx.db, mine)) == 1:
            # 改號碼、這張憑證只有這一張來源：直接改號碼，不另建
            mine.doc_no, mine.seller_tax_id = doc_no, seller_tax_id
            mine.net, mine.tax = net, tax
            link.net, link.tax = net, tax
            ctx.db.add(link)
            _redate(ctx, mine, doc_date)
            _touch(ctx, mine)
            ctx.db.flush()
            return mine
        _detach(ctx, link, f"{source_label(source_kind, source_doc_no)} 改了發票號碼")
    if existing is not None:
        guard(existing)
        link_source(ctx, existing, source_kind, source_id, source_doc_no, net, tax)
        return existing
    return create(
        ctx,
        doc_no=doc_no,
        seller_tax_id=seller_tax_id,
        doc_date=doc_date,
        format_code=format_code,
        net=net,
        tax=tax,
        source_kind=source_kind,
        source_id=source_id,
        source_doc_no=source_doc_no,
        original_doc_id=original_doc_id,
    )


def _void_reason(event: BusinessEventRow) -> str:
    return f"{source_label(event.doc_kind or '', event.doc_no)} 作廢"


def _reversed(ctx: CommandContext, event: BusinessEventRow) -> bool:
    """反向事件（來源單據作廢）：從它掛著的進項憑證拿掉。"""
    if event.reverses_event_id is None:
        return False
    if event.doc_kind is not None and event.doc_id is not None:
        void_for_source(ctx, event.doc_kind, event.doc_id, _void_reason(event))
    return True


def _latest_event(
    ctx: CommandContext, event_type: str, doc_id: uuid.UUID
) -> BusinessEventRow | None:
    """單據最新一筆（不是反向的）事件。"""
    return (
        ctx.db.execute(
            select(BusinessEventRow)
            .where(
                BusinessEventRow.company_id == ctx.require_workspace().id,
                BusinessEventRow.event_type == event_type,
                BusinessEventRow.doc_id == doc_id,
                BusinessEventRow.reverses_event_id.is_(None),  # type: ignore[union-attr]
            )
            .order_by(BusinessEventRow.id.desc())  # type: ignore[attr-defined]
        )
        .scalars()
        .first()
    )


def _allowance(
    ctx: CommandContext,
    voucher_id: uuid.UUID | None,
    original: InputDocRow,
    *,
    return_id: uuid.UUID,
    return_no: str | None,
    return_date: date,
    payload: dict[str, Any],
) -> None:
    _auto(
        ctx,
        voucher_id,
        doc_no=return_no,
        seller=original.seller_tax_id,
        doc_date=return_date,
        net=_net_of(payload),
        tax=_int(payload.get("tax")),
        source_kind=ReturnRow.__tablename__,
        source_id=return_id,
        source_doc_no=return_no,
        format_code=allowance_code(original.format_code),
        original_doc_id=original.id,
    )


def pending_allowances(ctx: CommandContext, receipt_id: uuid.UUID, original: InputDocRow) -> None:
    """進貨單（較晚）有了進項憑證：之前已過帳、還沒有退出折讓的進貨退出單，這時一併建立。"""
    company_id = ctx.require_workspace().id
    returns = ctx.db.execute(
        select(ReturnRow)
        .where(
            ReturnRow.workspace_id == company_id,
            ReturnRow.receipt_id == receipt_id,
            ReturnRow.status == docs.POSTED,
        )
        .order_by(ReturnRow.doc_date, ReturnRow.doc_no)
    ).scalars()
    for ret in list(returns):
        if _active_link(ctx.db, company_id, ReturnRow.__tablename__, ret.id) is not None:
            continue
        event = _latest_event(ctx, rules.PURCHASE_RETURN, ret.id)
        if event is None:
            continue
        _allowance(
            ctx,
            None,
            original,
            return_id=ret.id,
            return_no=ret.doc_no,
            return_date=ret.doc_date,
            payload=_payload(event),
        )


def on_receipt_posted(
    ctx: CommandContext, event: BusinessEventRow, voucher_id: uuid.UUID | None
) -> None:
    if _reversed(ctx, event) or event.doc_kind is None or event.doc_id is None:
        return
    p = _payload(event)
    _auto(
        ctx,
        voucher_id,
        doc_no=_text(p.get("supplier_invoice_no")),
        seller=p.get("supplier_tax_id"),
        doc_date=_date(p.get("supplier_invoice_date"), event.occurred_on),
        net=_net_of(p),
        tax=_int(p.get("tax")),
        source_kind=event.doc_kind,
        source_id=event.doc_id,
        source_doc_no=event.doc_no,
    )


def on_subcontract_fee_posted(
    ctx: CommandContext, event: BusinessEventRow, voucher_id: uuid.UUID | None
) -> None:
    on_receipt_posted(ctx, event, voucher_id)


def receipt_amounts(ctx: CommandContext, receipt_id: uuid.UUID) -> tuple[int, int] | None:
    """進貨單已入帳傳票的（存貨＋費用, 進項稅額）；還沒入帳時取進貨事件的金額。"""
    company_id = ctx.require_workspace().id
    voucher = (
        ctx.db.execute(
            select(VoucherRow)
            .where(
                VoucherRow.company_id == company_id,
                VoucherRow.source_doc_kind == ReceiptRow.__tablename__,
                VoucherRow.source_doc_id == receipt_id,
                VoucherRow.source_event_type == rules.RECEIPT,
                VoucherRow.status == messages.POSTED,
                VoucherRow.reverses_voucher_id.is_(None),  # type: ignore[union-attr]
                VoucherRow.reversed_by_voucher_id.is_(None),  # type: ignore[union-attr]
            )
            .order_by(VoucherRow.seq.desc())  # type: ignore[union-attr]
        )
        .scalars()
        .first()
    )
    if voucher is not None:
        vat_id = RoleAccounts(ctx.db, company_id).get("input_vat")
        lines = voucher_service.lines_of(ctx.db, company_id, voucher.id)
        tax = sum(line.debit - line.credit for line in lines if line.account_id == vat_id)
        net = sum(line.debit for line in lines if line.account_id != vat_id)
        return net, tax
    event = _latest_event(ctx, rules.RECEIPT, receipt_id)
    if event is None:
        return None
    p = _payload(event)
    return _net_of(p), _int(p.get("tax"))


def seller_missing(receipt_no: str) -> Problem:
    return Problem(
        422,
        "input_doc_seller_missing",
        f"進貨單 {receipt_no} 已補填供應商發票號碼，但供應商資料沒有合法的統一編號，系統沒辦法建立"
        "進項憑證。請在供應商資料補上統一編號後，按「重新入帳」",
    )


def on_supplier_invoice_set(
    ctx: CommandContext, event: BusinessEventRow, voucher_id: uuid.UUID | None
) -> None:
    if event.reverses_event_id is not None or event.doc_id is None:
        return
    company_id = ctx.require_workspace().id
    receipt = ctx.db.get(ReceiptRow, {"workspace_id": company_id, "id": event.doc_id})
    if receipt is None or receipt.status != docs.POSTED:
        return
    amounts = receipt_amounts(ctx, receipt.id)
    if amounts is None:
        return
    p = _payload(event)
    number = _text(p.get("invoice_no"))
    profile = parties.find_profile(ctx.db, company_id, receipt.supplier_id)
    seller = profile.tax_id if profile is not None else None
    if number is not None and _valid_tax_id(seller) is None:
        # 沒有傳票可以加提醒：讓這筆事件列在入帳待處理，補上統編後重新入帳
        raise seller_missing(receipt.doc_no)
    row = _auto(
        ctx,
        voucher_id,
        doc_no=number,
        seller=seller,
        doc_date=_date(p.get("invoice_date"), receipt.doc_date),
        net=amounts[0],
        tax=amounts[1],
        source_kind=ReceiptRow.__tablename__,
        source_id=receipt.id,
        source_doc_no=receipt.doc_no,
        strict=True,
    )
    if row is not None:
        pending_allowances(ctx, receipt.id, row)


def on_return_posted(
    ctx: CommandContext, event: BusinessEventRow, voucher_id: uuid.UUID | None
) -> None:
    if _reversed(ctx, event) or event.doc_kind is None or event.doc_id is None:
        return
    p = _payload(event)
    try:
        receipt_id = uuid.UUID(str(p.get("receipt_id")))
    except ValueError:
        return
    company_id = ctx.require_workspace().id
    original = for_source(ctx.db, company_id, ReceiptRow.__tablename__, receipt_id)
    if original is None:
        # 原進貨單還沒有進項憑證：等補填供應商發票時一併建立（`pending_allowances`）
        return
    _allowance(
        ctx,
        voucher_id,
        original,
        return_id=event.doc_id,
        return_no=event.doc_no,
        return_date=event.occurred_on,
        payload=p,
    )


engine.register_after(rules.RECEIPT, on_receipt_posted)
engine.register_after(rules.SUPPLIER_INVOICE, on_supplier_invoice_set)
engine.register_after(rules.SUBCONTRACT_FEE, on_subcontract_fee_posted)
engine.register_after(rules.PURCHASE_RETURN, on_return_posted)


# --- 欄位 -------------------------------------------------------------------------------------


def normalize_doc_no(value: object, invoice_format: str | None) -> str:
    """統一發票（`other_with_tax` 以外）：2 個英文字母加 8 位數字（NFKC、去空白、轉大寫）；
    其他憑證：1–30 個英數字或連字號。"""
    if invoice_format != "other_with_tax":
        return invoice_no(value)
    text = unicodedata.normalize("NFKC", value).strip().upper() if isinstance(value, str) else ""
    if (
        not text
        or len(text) > DOC_NO_MAX
        or not all(c.isascii() and (c.isalnum() or c == "-") for c in text)
    ):
        raise Problem(
            422, "invoice_no_invalid", f"憑證號碼請填 {DOC_NO_MAX} 個以內的英文字母、數字或連字號"
        )
    return text


def normalize_tax_id(value: object) -> str:
    text = unicodedata.normalize("NFKC", value).strip() if isinstance(value, str) else value
    return tax_ids.validate(text)


def invoice_format(value: object) -> str:
    if not isinstance(value, str) or value not in INVOICE_FORMAT_LABELS:
        raise _invalid("請選擇發票是哪一種")
    return value


def _amount(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise Problem(422, "amount_not_integer", f"{label}要填整數元")
    if not 0 <= value < voucher_service.AMOUNT_MAX:
        raise _invalid(f"{label}要是 0 或以上，而且在允許的範圍內")
    return value


def _period(db: Session, company_id: uuid.UUID, value: object, doc_date: date) -> str:
    cycle = cycle_of(db, company_id)
    period = periods.parse(value, cycle)
    if period is None:
        raise _invalid("申報期別的格式不正確，例如 11512（115 年 11–12 月）")
    if period < periods.period_of(doc_date, cycle):
        raise _invalid("申報期別不能早於憑證日期所在的期別（只能延後扣抵）")
    if periods.is_filed(db, company_id, period, lock=True):
        raise periods.filed_problem(period, cycle)
    return period


def _deduction(value: object) -> str:
    if not isinstance(value, str) or value not in DEDUCTION_LABELS:
        raise _invalid("請選擇扣抵代號")
    return value


# --- 命令 -------------------------------------------------------------------------------------

CREATE_KEYS = frozenset(
    {
        "doc_no",
        "seller_tax_id",
        "doc_date",
        "invoice_format",
        "original_doc_id",
        "net",
        "tax",
        "deduction_code",
        "vat_period",
        "amount_includes_tax",
    }
)
AUTO_KEYS = frozenset({"invoice_format", "deduction_code", "vat_period", "amount_includes_tax"})


def _load(ctx: CommandContext, rid: object, version: int | None) -> InputDocRow:
    company_id = ctx.require_workspace().id
    try:
        key = uuid.UUID(str(rid))
    except ValueError:
        raise Problem(404, "record_missing", "找不到這張進項憑證") from None
    stmt = select(InputDocRow).where(InputDocRow.company_id == company_id, InputDocRow.id == key)
    if version is not None:
        stmt = stmt.with_for_update()
    row = ctx.db.execute(stmt.execution_options(populate_existing=True)).scalars().first()
    if row is None:
        raise Problem(404, "record_missing", "找不到這張進項憑證，可能不屬於這家公司")
    if version is not None and row.row_version != version:
        raise master.stale(row.row_version)
    return row


def _original(ctx: CommandContext, raw: object) -> InputDocRow:
    original_id = master.id_value(raw, "original_doc_id", code="payload_invalid")
    if original_id is None:
        raise _invalid("請選擇原來的發票")
    original = _load(ctx, original_id, None)
    if original.status != ACTIVE or original.format_code in ("23", "24"):
        raise _invalid("退出或折讓要連到一張有效的發票")
    return original


def create_command(
    ctx: CommandContext, body: dict[str, Any], _rid: str | None = None, _v: int | None = None
) -> str:
    """`input_doc.create`：手動登錄一張進項憑證（例如沒有經過系統的費用發票）。"""
    master.require_module(ctx, "accounting")
    if not set(body) <= CREATE_KEYS:
        raise _invalid("欄位不正確")
    company_id = ctx.require_workspace().id
    original = None
    if body.get("original_doc_id") not in (None, ""):
        if body.get("invoice_format") not in (None, ""):
            raise _invalid("退出或折讓的格式由原來的發票決定，不用選發票種類")
        original = _original(ctx, body.get("original_doc_id"))
        fmt, code = None, allowance_code(original.format_code)
        doc_no = master.text_value(
            body.get("doc_no"), field="doc_no", max_len=DOC_NO_MAX, code="payload_invalid"
        )
        if doc_no is None:
            raise _invalid("請填退出或折讓證明單的號碼")
        seller = original.seller_tax_id
    else:
        fmt = invoice_format(body.get("invoice_format"))
        code = FORMAT_CODE_OF[fmt]
        doc_no = normalize_doc_no(body.get("doc_no"), fmt)
        seller = normalize_tax_id(body.get("seller_tax_id"))
    day = routes.parse_date(body.get("doc_date"), "payload_invalid", "憑證日期的格式不正確")
    net = _amount(body.get("net"), "未稅金額")
    tax = _amount(body.get("tax"), "稅額")
    deduction = _deduction(body.get("deduction_code", "1"))
    vat_period = (
        _period(ctx.db, company_id, body.get("vat_period"), day)
        if body.get("vat_period") not in (None, "")
        else None
    )
    row = create(
        ctx,
        doc_no=doc_no,
        seller_tax_id=seller,
        doc_date=day,
        format_code=code,
        net=net,
        tax=tax,
        source_kind=MANUAL,
        source_id=None,
        source_doc_no=None,
        original_doc_id=original.id if original is not None else None,
        deduction_code=deduction,
        vat_period=vat_period,
        amount_includes_tax=tax_included(body.get("amount_includes_tax"), code),
    )
    if periods.is_filed(ctx.db, company_id, row.vat_period, lock=True):
        raise periods.filed_problem(row.vat_period, cycle_of(ctx.db, company_id))
    return str(row.id)


def update_command(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    """`input_doc.update`：body 有出現的欄位才改。"""
    master.require_module(ctx, "accounting")
    company_id = ctx.require_workspace().id
    row = _load(ctx, rid, version)
    if row.status != ACTIVE:
        raise Problem(409, "doc_status", "這張進項憑證已經作廢，不能修改")
    allowed = CREATE_KEYS - {"original_doc_id"} if row.source_kind == MANUAL else AUTO_KEYS
    if not set(body) <= CREATE_KEYS - {"original_doc_id"}:
        raise _invalid("欄位不正確")
    if not set(body) <= allowed:
        raise _invalid(
            f"這張憑證由{source_label(row.source_kind, row.source_doc_no)}自動建立，"
            "號碼、日期與金額請在原單據修改；這裡只能改發票種類、扣抵代號、申報期別與「金額含稅」"
        )
    require_period_open(ctx.db, company_id, row)
    allowance = row.format_code in ("23", "24")
    if "invoice_format" in body:
        if allowance:
            raise _invalid("退出或折讓的格式由原來的發票決定，不用選發票種類")
        fmt = invoice_format(body["invoice_format"])
        row.format_code = FORMAT_CODE_OF[fmt]
    else:
        fmt = None
    if "amount_includes_tax" in body:
        row.amount_includes_tax = tax_included(body["amount_includes_tax"], row.format_code)
    elif row.format_code != TAX_INCLUDED_FORMAT:
        # 改成其他格式：註記只對格式 22 有意義
        row.amount_includes_tax = False
    if "doc_no" in body:
        if allowance:
            number = master.text_value(
                body["doc_no"], field="doc_no", max_len=DOC_NO_MAX, code="payload_invalid"
            )
            if number is None:
                raise _invalid("請填退出或折讓證明單的號碼")
            row.doc_no = number
        else:
            row.doc_no = normalize_doc_no(body["doc_no"], fmt or _format_of(row))
    if "seller_tax_id" in body:
        if allowance:
            raise _invalid("退出或折讓的賣方與原來的發票相同")
        row.seller_tax_id = normalize_tax_id(body["seller_tax_id"])
    if "doc_date" in body:
        row.doc_date = routes.parse_date(
            body["doc_date"], "payload_invalid", "憑證日期的格式不正確"
        )
    if "net" in body:
        row.net = _amount(body["net"], "未稅金額")
    if "tax" in body:
        row.tax = _amount(body["tax"], "稅額")
    if "deduction_code" in body:
        code = _deduction(body["deduction_code"])
        if row.source_kind == EXPENSE_SOURCE and deductible(code) != deductible(row.deduction_code):
            # 費用單的傳票依扣抵與否記進項稅額或費用（Task 10 C5）：改變扣抵與否要重開費用
            raise Problem(
                409,
                "doc_has_downstream",
                "扣抵代號會改變費用的傳票（能不能扣抵決定稅額記進項稅額還是費用），"
                "請作廢費用單後重新登錄",
            )
        row.deduction_code = code
    if "vat_period" in body:
        row.vat_period = _period(ctx.db, company_id, body["vat_period"], row.doc_date)
    elif row.vat_period < periods.period_of(row.doc_date, cycle_of(ctx.db, company_id)):
        raise _invalid("申報期別不能早於憑證日期所在的期別，請一併修改申報期別")
    other = find_active(ctx.db, company_id, row.seller_tax_id, row.doc_no)
    if other is not None and other.id != row.id:
        raise taken(other)
    _touch(ctx, row)
    ctx.db.flush()
    return str(row.id)


def _format_of(row: InputDocRow) -> str:
    """號碼檢查用：格式 22 可能是「其他有寫稅額的憑證」，號碼不一定是發票字軌。"""
    return "other_with_tax" if row.format_code == "22" else "e_invoice"


def void_command(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    """`input_doc.void {reason}`：只限手動登錄的憑證。"""
    master.require_module(ctx, "accounting")
    if not set(body) <= {"reason"}:
        raise _invalid("欄位不正確")
    reason = docs.void_reason(body.get("reason"))
    company_id = ctx.require_workspace().id
    row = _load(ctx, rid, version)
    if row.status != ACTIVE:
        raise Problem(409, "doc_status", "這張進項憑證已經作廢")
    if row.source_kind != MANUAL:
        where = source_label(row.source_kind, row.source_doc_no)
        raise Problem(
            409,
            "doc_has_downstream",
            f"這張憑證由{where}自動建立，請作廢{where}，憑證會跟著作廢",
        )
    require_period_open(ctx.db, company_id, row)
    void_row(ctx, row, reason)
    return str(row.id)


# --- 查詢 -------------------------------------------------------------------------------------

COLUMNS = [
    {"key": "doc_no", "label": "發票號碼", "numeric": False},
    {"key": "seller_tax_id", "label": "賣方統編", "numeric": False},
    {"key": "doc_date", "label": "日期", "numeric": False},
    {"key": "format", "label": "格式", "numeric": False},
    {"key": "net", "label": "未稅金額", "numeric": True},
    {"key": "tax", "label": "稅額", "numeric": True},
    {"key": "deduction", "label": "扣抵", "numeric": False},
    {"key": "source", "label": "來源", "numeric": False},
    {"key": "status", "label": "狀態", "numeric": False},
]


def _actions(ctx: CommandContext, row: InputDocRow) -> list[dict[str, str]]:
    if row.status != ACTIVE:
        return []
    out = []
    if routes.may_run(ctx, f"{PREFIX}.update"):
        out.append({"verb": "update", "label": "修改進項憑證"})
    if row.source_kind == MANUAL and routes.may_run(ctx, f"{PREFIX}.void"):
        out.append({"verb": "void", "label": "作廢進項憑證"})
    return out


def item_out(ctx: CommandContext, row: InputDocRow) -> dict[str, Any]:
    status_label = STATUS_LABELS[row.status]
    sources = [
        {
            "kind": link.source_kind,
            "id": str(link.source_id),
            "doc_no": link.source_doc_no,
            "label": source_label(link.source_kind, link.source_doc_no),
            "net": link.net,
            "tax": link.tax,
        }
        for link in links_of(ctx.db, row)
    ]
    return {
        "id": str(row.id),
        "status": row.status,
        "status_label": status_label,
        "row_version": row.row_version,
        "vat_period": row.vat_period,
        "format_code": row.format_code,
        "deduction_code": row.deduction_code,
        "amount_includes_tax": row.amount_includes_tax,
        # 可以勾「金額含稅」時的說明（格式 22），其他格式 null
        "tax_included_label": (
            TAX_INCLUDED_LABEL if row.format_code == TAX_INCLUDED_FORMAT else None
        ),
        "source_kind": row.source_kind,
        "source_id": str(row.source_id) if row.source_id else None,
        "original_doc_id": str(row.original_doc_id) if row.original_doc_id else None,
        "actions": _actions(ctx, row),
        "cells": {
            "doc_no": row.doc_no,
            "seller_tax_id": row.seller_tax_id,
            "doc_date": row.doc_date.isoformat(),
            "format": f"{row.format_code} {FORMAT_CODE_LABELS[row.format_code]}"
            + ("（金額含稅）" if row.amount_includes_tax else ""),
            "net": row.net,
            "tax": row.tax,
            "deduction": f"{row.deduction_code} {DEDUCTION_LABELS[row.deduction_code]}",
            "source": "、".join(s["label"] for s in sources)
            or source_label(row.source_kind, row.source_doc_no),
            "status": status_label,
        },
        "sources": sources,
    }


def missing_supplier_invoices(
    db: Session, company_id: uuid.UUID, yyyymm: str
) -> list[dict[str, Any]]:
    """這個月已過帳、沒作廢、沒有掛在有效進項憑證上的進貨單 `[{receipt_id, doc_no,
    supplier_name, total, reason}]`（`total` 是進貨事件的含稅總額；`reason` 說明為什麼還沒有憑證），
    依日期與單號。"""
    start, end = docs.month_range(yyyymm)
    rows = db.execute(
        sql(
            "SELECT r.id, r.doc_no, r.supplier_id, r.supplier_invoice_no,"
            " (SELECT (e.payload->>'total')::bigint FROM evt_business_event e"
            "   WHERE e.company_id = r.workspace_id AND e.event_type = :t AND e.doc_id = r.id"
            "   AND e.reverses_event_id IS NULL ORDER BY e.id DESC LIMIT 1) AS total,"
            " (SELECT p.tax_id FROM party_trade_profile p WHERE p.company_id = r.workspace_id"
            "   AND p.party_id = r.supplier_id) AS supplier_tax_id,"
            " EXISTS (SELECT 1 FROM acc_input_doc_source s WHERE s.company_id = r.workspace_id"
            "   AND s.source_kind = 'pur_receipt' AND s.source_id = r.id"
            "   AND s.status = 'voided') AS had_doc"
            " FROM pur_receipt r"
            " WHERE r.workspace_id = :c AND r.status = 'posted'"
            " AND r.doc_date >= :s AND r.doc_date < :e"
            " AND NOT EXISTS (SELECT 1 FROM acc_input_doc_source s"
            "   WHERE s.company_id = r.workspace_id AND s.source_kind = 'pur_receipt'"
            "   AND s.source_id = r.id AND s.status = 'active')"
            " ORDER BY r.doc_date, r.doc_no"
        ),
        {"c": company_id, "t": rules.RECEIPT, "s": start, "e": end},
    ).all()
    names = display.party_names(db, company_id, {("supplier", r.supplier_id) for r in rows})
    return [
        {
            "receipt_id": str(r.id),
            "doc_no": r.doc_no,
            "supplier_name": names.get(("supplier", r.supplier_id)),
            "total": int(r.total or 0),
            "reason": _missing_reason(r.supplier_invoice_no, r.supplier_tax_id, r.had_doc),
        }
        for r in rows
    ]


def _missing_reason(invoice_no: str | None, supplier_tax_id: str | None, had_doc: bool) -> str:
    """為什麼這張進貨單還沒有進項憑證（Task 10 R1-m2：原本掛的憑證作廢了，不是統編的問題）。"""
    if not invoice_no:
        return "還沒有補上供應商發票號碼"
    if _valid_tax_id(supplier_tax_id) is None:
        return (
            f"已填發票號碼 {invoice_no}，但供應商資料沒有合法的統一編號；補上統一編號後到入帳待處理"
            "重新入帳，或再補填一次發票"
        )
    if had_doc:
        return (
            f"已填發票號碼 {invoice_no}，但原本連到的進項憑證已經作廢（例如費用單或手動登錄的憑證"
            "作廢了）；請到進貨單再補填一次供應商發票，系統會重新建立進項憑證"
        )
    return f"已填發票號碼 {invoice_no}，進項憑證還沒建立；請到入帳待處理確認這張進貨單的入帳"


def list_out(
    ctx: CommandContext, vat_period: str | None, status: str | None, missing: bool
) -> dict[str, Any]:
    company_id = ctx.require_workspace().id
    cycle = cycle_of(ctx.db, company_id)
    today = ctx.now.astimezone(clock.TAIPEI).date()
    period = vat_period or periods.period_of(today, cycle)
    stmt = select(InputDocRow).where(
        InputDocRow.company_id == company_id, InputDocRow.vat_period == period
    )
    if status is not None:
        stmt = stmt.where(InputDocRow.status == status)
    stmt = stmt.order_by(InputDocRow.doc_date, InputDocRow.doc_no, InputDocRow.id)
    rows = list(ctx.db.execute(stmt).scalars())
    missing_rows: list[dict[str, Any]] = []
    if missing:
        for month in periods.months_of(period, cycle):
            missing_rows += missing_supplier_invoices(ctx.db, company_id, month)
    explanation = None
    if missing_rows:
        explanation = (
            f"共 {len(missing_rows)} 張還沒有進項憑證（每張的原因列在旁邊），處理好之後"
            "進項稅額才能在這一期的營業稅申報扣抵"
        )
    create_actions = []
    if routes.may_run(ctx, "import.input_invoice.upload"):
        create_actions.append(
            {
                "verb": "import",
                "label": "匯入大平台進項發票",
                "to": f"/erp/accounting/input-docs/import?vat_period={period}",
            }
        )
    return {
        "vat_period": period,
        "period_label": periods.label(period, cycle),
        "columns": COLUMNS,
        "items": [item_out(ctx, row) for row in rows],
        "missing_receipts": missing_rows,
        "missing_receipts_explanation": explanation,
        "create_actions": create_actions,
    }
