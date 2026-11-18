"""外部發票登錄（細部設計 §5.7；Task 10）：公司在本系統以外開立的發票。

來源有三種：CSV 匯入（`external_csv`，匯入種類 `einvoice_external`）、單張登錄
（`external_manual`，`POST /api/v1/einvoice/external`，例如到平台加值中心開給平台的點數發票）、
門市銷售（`store_sale`，見 `store_handler`）。外部發票 `origin = "external"`，不送加值中心、
不排任何工作、不計存證期限，但計入 401（`vat_source`）。

**比對只用發票號碼**（統一編號只做檢查碼檢查）：號碼正規化（NFKC、大寫、只留英數字）後要是
2 個英文字母＋8 位數字。號碼在「公司＋期別」內唯一（裁定 T7-c1，期別是發票日期所屬的雙月期）；
同一期已有同號碼、而且不是撤回（`withdrawn`）的發票時不登錄（`register_external` 回 None）。

**寫入的欄位**（`vat_source` 只讀發票保存的值，裁定 T12 交接）：
- `issued_at` = 發票日期的臺灣時間 00:00、`period` = 發票日期所屬期別，與號碼同一次寫入；
- `external_kind` 一定有值（資料庫也有檢查）；`kind` 依有沒有買方統編為 `b2b`／`b2c`；
- 應稅：`taxable_net`／`taxable_tax`（沒給未稅與稅額時以 `split_inclusive` 從含稅金額拆出）；
  `sales_amount`／`tax_amount` 與系統開立相同口徑（B2C 含稅、稅額 0；B2B 未稅與稅額）；
  零稅率：`zero_tax_sales_amount`（加上零稅率原因與通關註記）；免稅：`free_tax_sales_amount`；
- 門市銷售混合稅別（裁定 R-17）：依各稅別的含稅金額寫入三欄，課稅別 `9`；
- 狀態 `registered`，收銀機或檔案標示作廢的為 `voided`（計入 401 的作廢清單，金額不算）。
明細在發票還是草稿時寫入（每個有金額的稅別一列），再以一次更新寫入號碼、期別、開立時間與
狀態（明細的 trigger 只允許草稿、沒有號碼的發票寫明細；發票先以 FOR UPDATE 鎖住）。
事件 `invoice.registered`（`events.emit_registered`）。

**檢查**（`check_item`，CSV 預檢與單張登錄共用，依序回第一個問題）：`invoice_no_invalid`、
`tax_id_invalid`（統編檢查碼）、`amount_invalid`（金額不是 0 以上的整數元）、`amount_mismatch`
（未稅＋稅額≠含稅；零稅率與免稅的未稅要等於含稅、稅額 0）、`zero_tax_reason_required`（零稅率
要有 71–79 的零稅率原因）。

**CSV 匯入**（`IMPORT_KIND`）：一列一張發票，欄位見 `FIELDS`（範本表頭依裁定 R-29 列出全部
11 欄）。發票種類、課稅別、狀態、通關註記是列舉欄位：檔案的寫法由使用者在匯入畫面設定對應
（存在 `imp_format`），沒有內建對照表。預檢：上面的檢查與 `duplicate_in_file`（同一期同號碼在
檔案中第二次出現）為 error；`invoice_exists`（已登錄過）為 existing（確認時略過）；
`vat_period_filed`（公司有啟用會計、發票日期所屬的營業稅期已申報）為 warning。確認時逐列
`register_external(source_kind="external_csv", source_id=批次 id)`，批次的 `result` 是
`{registered, skipped}`。

**單張登錄**（`register_manual`）：body 是 `ExternalInvoiceIn` 的欄位加選填的 `reminder_id`；
檢查不過 422（上面的代碼），同號碼已登錄 409 `invoice_no_taken`。帶 `reminder_id` 時該提醒
（這家公司、金額大於 0，T7 修正回合 M-4）必須是 `open`（找不到 404 `record_missing`、已登錄
409 `reminder_registered`），登錄後改為 `registered` 並記下發票 id。
"""

import re
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from sqlmodel import select

from src.core.problem import Problem
from src.core.tax import TAX_TYPES, TaxType, split_inclusive
from src.modules.company import tax_id as tax_ids
from src.modules.einvoice import adjust, events, issuing
from src.modules.einvoice.entity import (
    EinvoiceLineRow,
    EinvoicePlatformReminderRow,
    EinvoiceRow,
)
from src.modules.einvoice.periods import TAIPEI, invoice_period
from src.modules.einvoice.request_mapping import MIXED, TAX_CODES, TAX_LABELS, Amounts
from src.modules.erp.einvoice_labels import CUSTOMS_MARK_LABELS
from src.modules.erp.einvoice_labels import EXTERNAL_KIND_LABELS as _KIND_LABELS
from src.platform import audit
from src.platform.context import CommandContext
from src.platform.fileimport.entity import ImpBatchRow, ImpRowRow
from src.platform.fileimport.kinds import (
    CommitResult,
    FieldDef,
    ImportKind,
    NormalizedRow,
    RowResult,
    typed_values,
)

EXTERNAL_KINDS = tuple(_KIND_LABELS)
EXTERNAL_KIND_LABELS = tuple(_KIND_LABELS.values())
SourceKind = Literal["external_csv", "external_manual", "store_sale"]
ORIGIN = "external"
PROVIDER = "external"
REGISTERED = "registered"
VOIDED = "voided"
# 發票號碼：2 個英文字母＋8 位數字
NUMBER_RE = re.compile(r"[A-Z]{2}[0-9]{8}", re.ASCII)
_NUMBER_CHARS = re.compile(r"[^0-9A-Z]", re.ASCII)
_TAX_ID_RE = re.compile(r"[0-9]{8}", re.ASCII)
ZERO_REASONS = tuple(f"7{n}" for n in range(1, 10))
CLEARANCE_MARKS = tuple(CUSTOMS_MARK_LABELS)
CLEARANCE_LABELS = tuple(CUSTOMS_MARK_LABELS.values())
AMOUNT_MAX = 10**12
TEXT_MAX = 20

MSG_NUMBER = "發票號碼「{value}」格式不正確：要是 2 個英文字母加 8 位數字，例如 AB-12345678"
MSG_TAX_ID = "買方統編「{value}」不正確，請確認 8 碼數字"
MSG_AMOUNT = "金額「{value}」不正確：要是 0 以上的整數元"
MSG_MISMATCH = "未稅金額加稅額（{net} + {tax}）不等於含稅金額 {total}"
MSG_MISMATCH_UNTAXED = "零稅率或免稅的發票沒有稅額，未稅金額要等於含稅金額 {total}"
MSG_ZERO_REASON = "零稅率的發票要填零稅率原因（71 到 79）"
MSG_TAKEN = "發票 {number} 已經登錄過了"
MSG_REMINDER_MISSING = "找不到這筆平台開立提醒"
MSG_REMINDER_DONE = "這筆提醒已經登錄過發票了"


@dataclass(frozen=True)
class ExternalInvoiceIn:
    invoice_no: str
    invoice_date: date
    external_kind: str
    tax_type: TaxType
    # 含稅總額（元）
    total: int
    net: int | None
    tax: int | None
    buyer_tax_id: str | None
    voided: bool
    customs_clearance_mark: str | None
    zero_tax_reason: str | None


@dataclass(frozen=True)
class ItemProblem:
    code: str
    params: dict[str, Any]
    message: str


def normalize_number(value: str | None) -> str | None:
    """發票號碼的比對鍵：NFKC、大寫、只留英數字（`ab-1234 5678` → `AB12345678`）。"""
    if not value:
        return None
    key = _NUMBER_CHARS.sub("", unicodedata.normalize("NFKC", value).upper())
    return key or None


def clean_text(value: object) -> str | None:
    """NFKC 後去掉前後空白；空字串為 None。"""
    if value is None:
        return None
    text = unicodedata.normalize("NFKC", str(value)).strip()
    return text or None


# --- 金額與檢查 ---------------------------------------------------------------------------


def _taxable_split(item: ExternalInvoiceIn) -> tuple[int, int] | None:
    """應稅發票的（未稅, 稅額）；給的未稅、稅額與含稅對不上時 None。"""
    net, tax = item.net, item.tax
    if net is None and tax is None:
        net, tax, _ = split_inclusive(item.total, "taxable")
    elif net is None:
        assert tax is not None
        net = item.total - tax
    elif tax is None:
        tax = item.total - net
    if net < 0 or tax < 0 or net + tax != item.total:
        return None
    return net, tax


def _mismatch(item: ExternalInvoiceIn) -> ItemProblem | None:
    if item.tax_type == "taxable":
        if _taxable_split(item) is not None:
            return None
        net = item.net if item.net is not None else item.total - (item.tax or 0)
        tax = item.tax if item.tax is not None else item.total - net
        params = {"field": "net", "net": net, "tax": tax, "total": item.total}
        return ItemProblem("amount_mismatch", params, MSG_MISMATCH.format_map(params))
    if (item.net is None or item.net == item.total) and not item.tax:
        return None
    params = {"field": "net", "net": item.net, "tax": item.tax, "total": item.total}
    return ItemProblem("amount_mismatch", params, MSG_MISMATCH_UNTAXED.format_map(params))


def check_item(item: ExternalInvoiceIn) -> ItemProblem | None:
    """CSV 預檢與單張登錄共用的檢查（見模組說明），回第一個問題。"""
    if NUMBER_RE.fullmatch(item.invoice_no) is None:
        params = {"field": "invoice_no", "value": item.invoice_no}
        return ItemProblem("invoice_no_invalid", params, MSG_NUMBER.format_map(params))
    if item.buyer_tax_id is not None:
        try:
            tax_ids.validate(item.buyer_tax_id)
        except Problem:
            params = {"field": "buyer_tax_id", "value": item.buyer_tax_id}
            return ItemProblem("tax_id_invalid", params, MSG_TAX_ID.format_map(params))
    for key in ("total", "net", "tax"):
        value = getattr(item, key)
        if value is not None and not 0 <= value <= AMOUNT_MAX:
            params = {"field": key, "value": value}
            return ItemProblem("amount_invalid", params, MSG_AMOUNT.format_map(params))
    mismatch = _mismatch(item)
    if mismatch is not None:
        return mismatch
    if item.tax_type == "zero_rated" and item.zero_tax_reason not in ZERO_REASONS:
        params = {"field": "zero_tax_reason", "value": item.zero_tax_reason}
        return ItemProblem("zero_tax_reason_required", params, MSG_ZERO_REASON)
    return None


def _amounts(taxable_net: int, taxable_tax: int, zero: int, exempt: int, kind: str) -> Amounts:
    if kind == "b2b":
        sales, tax_amount = taxable_net, taxable_tax
    else:
        sales, tax_amount = taxable_net + taxable_tax, 0
    return Amounts(
        taxable_net=taxable_net,
        taxable_tax=taxable_tax,
        zero_tax_sales_amount=zero,
        free_tax_sales_amount=exempt,
        sales_amount=sales,
        tax_amount=tax_amount,
        total_amount=sales + tax_amount + zero + exempt,
    )


def _item_amounts(item: ExternalInvoiceIn, kind: str) -> Amounts:
    if item.tax_type == "taxable":
        split = _taxable_split(item)
        if split is None:
            problem = _mismatch(item)
            assert problem is not None
            raise Problem(422, problem.code, problem.message)
        return _amounts(split[0], split[1], 0, 0, kind)
    if item.tax_type == "zero_rated":
        return _amounts(0, 0, item.total, 0, kind)
    return _amounts(0, 0, 0, item.total, kind)


def _split_amounts(split: dict[str, int], kind: str) -> Amounts:
    """門市銷售（裁定 R-17）：各稅別的含稅金額 → 發票金額；應稅以 `split_inclusive` 拆出稅額。"""
    net, tax, _ = split_inclusive(split.get("taxable", 0), "taxable")
    return _amounts(net, tax, split.get("zero_rated", 0), split.get("exempt", 0), kind)


# --- 登錄 ---------------------------------------------------------------------------------


def taken(ctx: CommandContext, number: str, period: str) -> EinvoiceRow | None:
    """同一期已有同號碼、而且不是撤回的發票（系統開立或外部登錄）。"""
    company = ctx.require_workspace()
    return ctx.db.execute(
        select(EinvoiceRow)
        .where(
            EinvoiceRow.company_id == company.id,
            EinvoiceRow.period == period,
            EinvoiceRow.number == number,
            EinvoiceRow.status != "withdrawn",
        )
        .limit(1)
    ).scalar_one_or_none()


def _tax_type_code(item: ExternalInvoiceIn, amounts: Amounts, split: dict[str, int] | None) -> str:
    if split is None:
        return TAX_CODES[item.tax_type]
    present = [
        code
        for code, amount in (
            ("1", amounts.taxable_net + amounts.taxable_tax),
            ("2", amounts.zero_tax_sales_amount),
            ("3", amounts.free_tax_sales_amount),
        )
        if amount > 0
    ]
    if len(present) > 1:
        return MIXED
    return present[0] if present else TAX_CODES[item.tax_type]


def _lines(inv: EinvoiceRow) -> list[EinvoiceLineRow]:
    """每個有金額的稅別一列（明細金額與系統開立同口徑：B2C 應稅含稅、B2B 應稅未稅）。"""
    out: list[EinvoiceLineRow] = []
    for code, amount in (
        ("1", inv.sales_amount),
        ("2", inv.zero_tax_sales_amount),
        ("3", inv.free_tax_sales_amount),
    ):
        if amount <= 0:
            continue
        out.append(
            EinvoiceLineRow(
                invoice_id=inv.id,
                seq=len(out) + 1,
                description=f"{TAX_LABELS[code]}銷售額",
                qty=Decimal(1),
                unit_price_minor=amount * 100,
                amount=amount,
                tax_type=code,
            )
        )
    return out


def register_external(
    ctx: CommandContext,
    item: ExternalInvoiceIn,
    *,
    source_kind: SourceKind,
    source_id: uuid.UUID | None,
    source_doc_no: str | None = None,
    split: dict[str, int] | None = None,
) -> EinvoiceRow | None:
    """登錄一張外部發票（見模組說明）；同一期已有同號碼的發票時回 None。

    `split`（門市銷售，裁定 R-17）是各稅別（`taxable|zero_rated|exempt`）的含稅金額，有給時
    以它決定金額與課稅別（多個稅別有金額時為 `9`），不看 `tax_type`、`net`、`tax`。"""
    if NUMBER_RE.fullmatch(item.invoice_no) is None:
        raise Problem(422, "invoice_no_invalid", MSG_NUMBER.format(value=item.invoice_no))
    if item.external_kind not in EXTERNAL_KINDS:
        raise Problem(422, "payload_invalid", "發票種類不正確")
    period = invoice_period(item.invoice_date)
    if taken(ctx, item.invoice_no, period) is not None:
        return None
    buyer = (
        item.buyer_tax_id if item.buyer_tax_id and _TAX_ID_RE.fullmatch(item.buyer_tax_id) else None
    )
    kind = "b2b" if buyer else "b2c"
    amounts = _split_amounts(split, kind) if split is not None else _item_amounts(item, kind)
    tax_type = _tax_type_code(item, amounts, split)
    has_zero = amounts.zero_tax_sales_amount > 0 or tax_type == "2"
    company = ctx.require_workspace()
    inv = EinvoiceRow(
        company_id=company.id,
        origin=ORIGIN,
        provider=PROVIDER,
        purpose="sale",
        source_kind=source_kind,
        source_id=source_id,
        source_doc_no=source_doc_no,
        kind=kind,
        buyer_tax_id=buyer,
        tax_type=tax_type,
        zero_tax_reason=item.zero_tax_reason if has_zero else None,
        customs_clearance_mark=item.customs_clearance_mark if has_zero else None,
        sales_amount=amounts.sales_amount,
        zero_tax_sales_amount=amounts.zero_tax_sales_amount,
        free_tax_sales_amount=amounts.free_tax_sales_amount,
        tax_amount=amounts.tax_amount,
        total_amount=amounts.total_amount,
        taxable_net=amounts.taxable_net,
        taxable_tax=amounts.taxable_tax,
        external_kind=item.external_kind,
        status="draft",
        created_by=ctx.account.id if ctx.account is not None else None,
        created_at=ctx.now,
        updated_at=ctx.now,
    )
    ctx.db.add(inv)
    ctx.db.flush()
    # 草稿先鎖住、寫明細，再以一次更新寫入號碼、期別、開立時間與狀態（trigger 的規則）
    locked = issuing.lock_invoice(ctx, inv.id)
    assert locked is not None
    for line in _lines(locked):
        ctx.db.add(line)
    ctx.db.flush()
    locked.number = item.invoice_no
    locked.period = period
    locked.issued_at = datetime.combine(item.invoice_date, time(), tzinfo=TAIPEI)
    locked.status = VOIDED if item.voided else REGISTERED
    issuing.touch(ctx, locked)
    ctx.db.flush()
    events.emit_registered(ctx, locked)
    return locked


# --- 單張登錄 -----------------------------------------------------------------------------

MANUAL_KEYS = frozenset(
    {
        "invoice_no",
        "invoice_date",
        "external_kind",
        "tax_type",
        "total",
        "net",
        "tax",
        "buyer_tax_id",
        "voided",
        "customs_clearance_mark",
        "zero_tax_reason",
        "reminder_id",
    }
)
_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)


def _invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


def _int(body: dict[str, Any], key: str, what: str, *, required: bool = False) -> int | None:
    value = body.get(key)
    if value is None and not required:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid(f"{what}要是整數元")
    return value


def _str(body: dict[str, Any], key: str, what: str, max_len: int = TEXT_MAX) -> str | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > max_len:
        raise _invalid(f"{what}的格式不正確")
    return clean_text(value)


def parse_manual(body: dict[str, Any]) -> tuple[ExternalInvoiceIn, uuid.UUID | None]:
    if not set(body) <= MANUAL_KEYS:
        raise _invalid("欄位不正確")
    raw_no = _str(body, "invoice_no", "發票號碼", 40)
    if raw_no is None:
        raise _invalid("請填發票號碼")
    raw_date = body.get("invoice_date")
    if not isinstance(raw_date, str) or _DATE_RE.fullmatch(raw_date) is None:
        raise _invalid("請填發票日期（YYYY-MM-DD）")
    try:
        day = date.fromisoformat(raw_date)
    except ValueError:
        raise _invalid("請填發票日期（YYYY-MM-DD）") from None
    external_kind = body.get("external_kind")
    if external_kind not in EXTERNAL_KINDS:
        raise _invalid("請選擇發票種類")
    tax_type = body.get("tax_type")
    if tax_type not in TAX_TYPES:
        raise _invalid("課稅別只能是應稅、零稅率或免稅")
    voided = body.get("voided", False)
    if not isinstance(voided, bool):
        raise _invalid("是否作廢的格式不正確")
    mark = _str(body, "customs_clearance_mark", "通關註記", 1)
    if mark is not None and mark not in CLEARANCE_MARKS:
        raise _invalid("通關註記要是 1（非經海關出口）或 2（經海關出口）")
    reminder: uuid.UUID | None = None
    raw_reminder = body.get("reminder_id")
    if raw_reminder is not None:
        try:
            reminder = uuid.UUID(str(raw_reminder))
        except ValueError:
            raise _invalid("提醒的格式不正確") from None
    total = _int(body, "total", "含稅金額", required=True)
    assert total is not None
    item = ExternalInvoiceIn(
        invoice_no=normalize_number(raw_no) or raw_no,
        invoice_date=day,
        external_kind=external_kind,
        tax_type=tax_type,
        total=total,
        net=_int(body, "net", "未稅金額"),
        tax=_int(body, "tax", "稅額"),
        buyer_tax_id=_str(body, "buyer_tax_id", "買方統編"),
        voided=voided,
        customs_clearance_mark=mark,
        zero_tax_reason=_str(body, "zero_tax_reason", "零稅率原因", 2),
    )
    return item, reminder


def _lock_reminder(ctx: CommandContext, reminder_id: uuid.UUID) -> EinvoicePlatformReminderRow:
    company = ctx.require_workspace()
    row = ctx.db.execute(
        select(EinvoicePlatformReminderRow)
        .where(
            EinvoicePlatformReminderRow.company_id == company.id,
            EinvoicePlatformReminderRow.id == reminder_id,
            EinvoicePlatformReminderRow.amount > 0,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if row is None:
        raise Problem(404, "record_missing", MSG_REMINDER_MISSING)
    if row.status != "open":
        raise Problem(409, "reminder_registered", MSG_REMINDER_DONE)
    return row


def register_manual(ctx: CommandContext, body: dict[str, Any]) -> str:
    """`einvoice.external.register`（見模組說明），回傳發票 id。"""
    item, reminder_id = parse_manual(body)
    problem = check_item(item)
    if problem is not None:
        raise Problem(422, problem.code, problem.message)
    reminder = _lock_reminder(ctx, reminder_id) if reminder_id is not None else None
    inv = register_external(ctx, item, source_kind="external_manual", source_id=None)
    if inv is None:
        raise Problem(409, "invoice_no_taken", MSG_TAKEN.format(number=item.invoice_no))
    changes: dict[str, Any] = {"number": inv.number, "external_kind": inv.external_kind}
    if reminder is not None:
        reminder.status = "registered"
        reminder.invoice_id = inv.id
        ctx.db.add(reminder)
        ctx.db.flush()
        changes["reminder_id"] = str(reminder.id)
    audit.note(ctx, target_kind="einvoice", target_id=str(inv.id), changes=changes)
    return str(inv.id)


# --- CSV 匯入 -----------------------------------------------------------------------------

KIND = "einvoice_external"
TEMPLATE_COLUMNS = (
    "發票號碼",
    "發票日期",
    "發票種類",
    "課稅別",
    "含稅金額",
    "未稅金額",
    "稅額",
    "買方統編",
    "狀態",
    "通關註記",
    "零稅率原因",
)
FIELDS = (
    FieldDef("invoice_no", "發票號碼", True, "text"),
    FieldDef("invoice_date", "發票日期", True, "date"),
    FieldDef("invoice_kind", "發票種類", True, "enum", EXTERNAL_KINDS, EXTERNAL_KIND_LABELS),
    FieldDef("tax_type", "課稅別", True, "enum", TAX_TYPES, ("應稅", "零稅率", "免稅")),
    FieldDef("total", "含稅金額", True, "number"),
    FieldDef("net", "未稅金額", False, "number"),
    FieldDef("tax", "稅額", False, "number"),
    FieldDef("buyer_tax_id", "買方統編", False, "text"),
    FieldDef("status", "狀態", False, "enum", ("valid", "voided"), ("有效", "作廢")),
    FieldDef(
        "customs_clearance_mark", "通關註記", False, "enum", CLEARANCE_MARKS, CLEARANCE_LABELS
    ),
    FieldDef("zero_tax_reason", "零稅率原因", False, "text"),
)
MESSAGES = {
    "invoice_no_invalid": MSG_NUMBER,
    "duplicate_in_file": "發票 {invoice_no} 在這份檔案裡重複出現（第 {first_row} 列已經有了）",
    "tax_id_invalid": MSG_TAX_ID,
    "amount_invalid": MSG_AMOUNT,
    "amount_mismatch": "未稅金額加稅額不等於含稅金額 {total}（零稅率與免稅沒有稅額）",
    "zero_tax_reason_required": MSG_ZERO_REASON,
    "invoice_exists": "發票 {invoice_no} 已經登錄過了，這次會略過",
    "vat_period_filed": (
        "發票 {invoice_no} 所屬的營業稅期已經申報，登錄後請記帳士確認是否要更正申報"
    ),
}


def _params(_ctx: CommandContext, body: dict[str, Any]) -> dict[str, Any]:
    if body:
        raise _invalid("外部發票匯入沒有其他參數")
    return {}


def _whole(value: Any) -> int | None:
    """數字欄 → 整數元；不是整數時拋 ValueError。"""
    if value is None:
        return None
    try:
        number = Decimal(value)
    except (InvalidOperation, TypeError):
        raise ValueError from None
    if not number.is_finite() or number != number.to_integral_value():
        raise ValueError
    return int(number)


def _row_item(v: dict[str, Any]) -> ExternalInvoiceIn | ItemProblem:
    raw_no = clean_text(v.get("invoice_no")) or ""
    amounts: dict[str, int | None] = {}
    for key in ("total", "net", "tax"):
        try:
            amounts[key] = _whole(v.get(key))
        except ValueError:
            params = {"field": key, "value": format(v.get(key), "f")}
            return ItemProblem("amount_invalid", params, MSG_AMOUNT.format_map(params))
    total = amounts["total"]
    assert total is not None
    tax_type = v["tax_type"]
    return ExternalInvoiceIn(
        invoice_no=normalize_number(raw_no) or raw_no,
        invoice_date=v["invoice_date"],
        external_kind=v["invoice_kind"],
        tax_type=tax_type,
        total=total,
        net=amounts["net"],
        tax=amounts["tax"],
        buyer_tax_id=clean_text(v.get("buyer_tax_id")),
        voided=v.get("status") == "voided",
        customs_clearance_mark=v.get("customs_clearance_mark")
        if tax_type == "zero_rated"
        else None,
        zero_tax_reason=clean_text(v.get("zero_tax_reason")),
    )


def _existing(ctx: CommandContext, keys: set[tuple[str, str]]) -> set[tuple[str, str]]:
    """已登錄（或系統開立）的（期別, 號碼）。"""
    if not keys:
        return set()
    company = ctx.require_workspace()
    numbers = sorted({number for _period, number in keys})
    rows = ctx.db.execute(
        select(EinvoiceRow.period, EinvoiceRow.number).where(
            EinvoiceRow.company_id == company.id,
            EinvoiceRow.number.in_(numbers),  # type: ignore[union-attr]
            EinvoiceRow.status != "withdrawn",
        )
    ).all()
    return {(p, n) for p, n in rows if (p, n) in keys}


def _filed_periods(ctx: CommandContext, days: set[date]) -> set[date]:
    """所屬營業稅期已申報的發票日期（公司有啟用會計時；裁定 R-28）。"""
    company = ctx.require_workspace()
    if not days or "accounting" not in (company.modules or []):
        return set()
    # 會計模組只在有啟用時才 import（電子發票只相依 sales）
    from src.modules.erp.accounting.vat import periods as vat_periods

    cycle = adjust.vat_cycle(ctx.db, company.id)
    filed: dict[str, bool] = {}
    out: set[date] = set()
    for day in days:
        period = vat_periods.period_of(day, cycle)
        if period not in filed:
            filed[period] = vat_periods.is_filed(ctx.db, company.id, period)
        if filed[period]:
            out.add(day)
    return out


def _check(
    ctx: CommandContext, rows: list[tuple[int, dict[str, Any]]]
) -> tuple[list[RowResult], list[ExternalInvoiceIn]]:
    """(有狀況的列, 要登錄的發票)。已登錄過的列（existing）不在第二份清單。"""
    results: list[RowResult] = []
    candidates: list[tuple[int, ExternalInvoiceIn]] = []
    first_row: dict[tuple[str, str], int] = {}
    for row_no, v in rows:
        item = _row_item(v)
        if isinstance(item, ItemProblem):
            results.append(RowResult(row_no, "error", item.code, item.params))
            continue
        problem = check_item(item)
        if problem is not None:
            results.append(RowResult(row_no, "error", problem.code, problem.params))
            continue
        key = (invoice_period(item.invoice_date), item.invoice_no)
        if key in first_row:
            params = {
                "field": "invoice_no",
                "invoice_no": item.invoice_no,
                "first_row": first_row[key],
            }
            results.append(RowResult(row_no, "error", "duplicate_in_file", params))
            continue
        first_row[key] = row_no
        candidates.append((row_no, item))
    existing = _existing(ctx, set(first_row))
    good: list[tuple[int, ExternalInvoiceIn]] = []
    for row_no, item in candidates:
        if (invoice_period(item.invoice_date), item.invoice_no) in existing:
            params = {"field": "invoice_no", "invoice_no": item.invoice_no}
            results.append(RowResult(row_no, "existing", "invoice_exists", params))
        else:
            good.append((row_no, item))
    filed = _filed_periods(ctx, {item.invoice_date for _n, item in good})
    for row_no, item in good:
        if item.invoice_date in filed:
            params = {"field": "invoice_date", "invoice_no": item.invoice_no}
            results.append(RowResult(row_no, "warning", "vat_period_filed", params))
    return results, [item for _n, item in good]


def _precheck(
    ctx: CommandContext, _batch: ImpBatchRow, rows: list[NormalizedRow]
) -> list[RowResult]:
    results, _good = _check(ctx, [(r.row_no, r.values) for r in rows])
    return results


def _commit(ctx: CommandContext, batch: ImpBatchRow, rows: list[ImpRowRow]) -> CommitResult:
    typed = [(r.row_no, typed_values(IMPORT_KIND, r.values)) for r in rows]
    results, good = _check(ctx, typed)
    if any(r.level == "error" for r in results):
        raise RuntimeError("確認時的資料與預檢不同")
    first: str | None = None
    registered = skipped = 0
    for item in good:
        inv = register_external(ctx, item, source_kind="external_csv", source_id=batch.id)
        if inv is None:
            skipped += 1
            continue
        registered += 1
        first = first or str(inv.id)
    skipped += sum(1 for r in results if r.level == "existing")
    return CommitResult(first or "", {"registered": registered, "skipped": skipped})


IMPORT_KIND = ImportKind(
    kind=KIND,
    module="einvoice",
    permission="einvoice:register_external",
    read_permission="einvoice:read",
    label="外部發票",
    fields=FIELDS,
    max_rows=50000,
    params=_params,
    precheck=_precheck,
    commit=_commit,
    template_columns=TEMPLATE_COLUMNS,
    messages=MESSAGES,
)
