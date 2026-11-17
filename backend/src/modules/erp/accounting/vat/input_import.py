"""大平台進項發票匯入與核對（細部設計 §5.8「大平台進項電子發票檔匯入」）。

**匯入種類 `input_invoice`**（`vat:prepare`，讀取 `vat:read`）：上傳參數 `{vat_period}`
（這份檔案屬於哪一期；已申報的期別 409 `vat_period_filed`）。欄位：賣方統一編號、發票號碼、
發票日期、未稅金額、稅額（必填）、格式代號、買方統一編號、賣方名稱（選填）；欄位位置第一次
由使用者點選（匯入框架的欄位設定，財政部平台檔的實際欄位名稱待查證 3）。賣方統編只有數字且
不到 8 位時左補 0（Excel 吃掉開頭的 0）。每列的問題：統編或發票號碼不正確、金額不是 0 以上
的整數、檔案內同一張發票重複（error）；發票日期不在這一期、買方統編不是本公司（warning）；這一期已經匯入過（existing：還沒處理的更新資料，
已處理的不動）。

**確認**：每張發票一列 `acc_input_import_row`（同一期同一張發票只有一列），以（賣方統編, 發票號碼）
**完全相等**比對有效的 `acc_input_doc`：金額與稅額都相同 `matched`、不同 `amount_mismatch`、沒有
`not_in_books`。接著平台手續費：賣方統編是平台的統一編號（`channel_settlement.PLATFORM_TAX_IDS`，
法規事實）而且公司有那個平台的通路帳號時，這一期該平台的手續費待對應（`acc_fee_input_pending`）
合計與平台檔同統編的發票合計（未稅與稅額）都相同 → 每張發票在該期建立進項憑證（來源
`platform_fee`），待對應的手續費連到憑證，發票列 `linked`。

**狀態是即時的**：讀取時以權威鍵重新比對（帳上後來補登錄、費用作廢等都會反映）；`rejected` 不變，
`linked` 在憑證仍有效且金額相同時維持。

**讀取** `核對結果(ctx, period)` → `{vat_period, sections:[{key, label, explanation, rows}]}`：
`not_in_books`、`amount_mismatch`、`missing_on_platform`（這一期有匯入過時，帳上有效、格式 25、
平台檔沒有的憑證，說明「這張發票在財政部平台查不到，可能是對方作廢或還沒上傳」）。`not_in_books`
每列的按鈕（依權限）：`expense`「記為費用」（連到預先填好的費用單，帶 `import_row_id`）、
`link_receipt`「這是進貨」（有候選進貨單時：同賣方、已過帳、沒有進項憑證）、`reject`「不是我們的」。

**命令**（`vat:prepare`，沒有 `If-Match-Record`）：
- `input_doc.link_receipt {receipt_id}`：建立進項憑證（金額取進貨傳票，與補填供應商發票相同），
  把發票號碼與日期補到進貨單（`purchasing.supplier_invoice_set`），之前已過帳的進貨退出一併建立
  退出折讓；發票列 `linked`。
- `input_doc.reject {reason}`：原因必填，發票列 `rejected`。
已經處理過的列（不是 `not_in_books`）409 `import_row_handled`。

**費用單的連結**（`expenses.register_import_rows`）：`load` 只接受還沒入帳的列；費用確認後 `link`
（`linked`），費用作廢 `unlink`（回到還沒入帳）。
"""

import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode

from sqlalchemy import BigInteger, Column, Date, func, select, text, tuple_
from sqlmodel import Field, Session, SQLModel

from src.core.problem import Problem
from src.modules.erp.accounting.expense import expenses
from src.modules.erp.accounting.recon import channel_settlement, fees, payouts
from src.modules.erp.accounting.recon.entity import PayoutStatementRow
from src.modules.erp.accounting.vat import input_docs, periods
from src.modules.erp.accounting.vat.input_docs import InputDocRow
from src.modules.erp.common import docs, master, routes
from src.modules.erp.parties import service as parties
from src.modules.erp.purchasing import receipts as purchasing_receipts
from src.modules.erp.purchasing.entity import ReceiptRow
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.platform import audit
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

KIND = "input_invoice"
PERMISSION = "vat:prepare"
READ = "vat:read"
TABLE = "acc_input_import_row"
PREFIX = "input_doc"
LINK_RECEIPT = f"{PREFIX}.link_receipt"
REJECT = f"{PREFIX}.reject"
PLATFORM_FEE = input_docs.PLATFORM_FEE_SOURCE
SELLER_NAME_MAX = 100
REASON_MAX = 500
CANDIDATES_MAX = 50

MATCHED = "matched"
AMOUNT_MISMATCH = "amount_mismatch"
NOT_IN_BOOKS = "not_in_books"
REJECTED = "rejected"
LINKED = "linked"
MISSING_ON_PLATFORM = "missing_on_platform"
STATUS_LABELS: dict[str, str] = {
    MATCHED: "相符",
    AMOUNT_MISMATCH: "金額不同",
    NOT_IN_BOOKS: "帳上沒有",
    REJECTED: "不是我們的",
    LINKED: "已連到帳上",
    MISSING_ON_PLATFORM: "平台查不到",
}
MISSING_EXPLANATION = "這張發票在財政部平台查不到，可能是對方作廢或還沒上傳"
SECTIONS: dict[str, tuple[str, str]] = {
    NOT_IN_BOOKS: (
        "帳上沒有的發票",
        "財政部平台有、帳上還沒登錄的進項發票。是進貨就連到那張進貨單，是費用就記為費用，"
        "不是我們的（例如別人誤打統編）就標記起來",
    ),
    AMOUNT_MISMATCH: (
        "金額不同的發票",
        "帳上的未稅金額或稅額和財政部平台不同，請核對發票後修改帳上的單據",
    ),
    MISSING_ON_PLATFORM: (
        "平台查不到的電子發票",
        "帳上登錄的電子發票，這次匯入的平台檔裡沒有",
    ),
}
# 「記為費用」：財政部平台的進項檔是電子發票（產品規則）；格式代號不是 25 時不預填發票種類
E_INVOICE = "e_invoice"
EXPENSE_NEW = "/erp/money/expenses/new"


class InputImportRow(SQLModel, table=True):
    __tablename__ = TABLE

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    batch_id: uuid.UUID
    vat_period: str
    seller_tax_id: str
    seller_name: str | None = None
    invoice_no: str
    invoice_date: date = Field(sa_column=Column(Date, nullable=False))
    net: int = Field(sa_column=Column(BigInteger, nullable=False))
    tax: int = Field(sa_column=Column(BigInteger, nullable=False))
    format_code: str | None = None
    buyer_tax_id: str | None = None
    status: str
    input_doc_id: uuid.UUID | None = None
    reject_reason: str | None = None
    row_version: int = 1
    created_at: datetime = master.tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = master.tz(nullable=False)  # type: ignore[assignment]


audit.register_target("input_import_row", "大平台進項發票")
audit.register_table(TABLE, ("status", "input_doc_id", "reject_reason", "net", "tax"))


# --- 欄位 -------------------------------------------------------------------------------------

FIELDS = (
    FieldDef("seller_tax_id", "賣方統一編號", True, "text"),
    FieldDef("invoice_no", "發票號碼", True, "text"),
    FieldDef("invoice_date", "發票日期", True, "date"),
    FieldDef("net", "未稅金額", True, "number"),
    FieldDef("tax", "稅額", True, "number"),
    FieldDef("format_code", "格式代號", False, "text"),
    FieldDef("buyer_tax_id", "買方統一編號", False, "text"),
    FieldDef("seller_name", "賣方名稱", False, "text"),
)
LABELS = {f.key: f.label for f in FIELDS}
MESSAGES = {
    "seller_invalid": "賣方統一編號「{value}」不正確（要是 8 位數字，而且通過檢查碼）",
    "invoice_no_invalid": "發票號碼「{value}」不正確：要是 2 個大寫英文字母加 8 位數字",
    "amount_invalid": "「{field_label}」要是 0 以上的整數元，看到的是「{value}」",
    "duplicate_in_file": "發票 {value} 在這份檔案裡出現了不只一次，請略過重複的列",
    "date_other_period": "發票日期 {value} 不在這一期（{period_label}），請確認匯入時選的期別",
    "buyer_not_us": "買方統一編號是 {value}，不是本公司的統一編號，可能不是我們的發票",
    "row_existing": "這張發票之前已經匯入在 {period_label}，{action}",
    "row_handled": "這張發票之前已經處理過（{status_label}），這次不會改它",
}


def _period_param(ctx: CommandContext, body: dict[str, Any]) -> dict[str, Any]:
    if set(body) != {"vat_period"}:
        raise Problem(422, "payload_invalid", "請選擇這份檔案是哪一期的進項發票")
    company_id = ctx.require_workspace().id
    cycle = input_docs.cycle_of(ctx.db, company_id)
    period = periods.parse(body.get("vat_period"), cycle)
    if period is None or period < periods.first_period(ctx.db, company_id, cycle):
        raise Problem(422, "payload_invalid", "營業稅期不正確，例如 11512（115 年 11–12 月）")
    if periods.is_filed(ctx.db, company_id, period):
        raise periods.filed_problem(period, cycle)
    return {"vat_period": period}


@dataclass
class Parsed:
    seller_tax_id: str
    invoice_no: str
    invoice_date: date
    net: int
    tax: int
    format_code: str | None
    buyer_tax_id: str | None
    seller_name: str | None


def _seller(value: object) -> str:
    text_ = str(value).strip() if value is not None else ""
    if text_.isascii() and text_.isdigit() and len(text_) < 8:
        text_ = text_.zfill(8)
    return input_docs.normalize_tax_id(text_)


def _int(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    number = Decimal(str(value))
    if number != number.to_integral_value() or number < 0:
        return None
    return int(number)


def _day(value: object) -> date:
    return value if isinstance(value, date) else date.fromisoformat(str(value))


def _text(value: object, limit: int = SELLER_NAME_MAX) -> str | None:
    text_ = str(value).strip() if value is not None else ""
    return text_[:limit] or None


def _parse(values: dict[str, Any]) -> tuple[Parsed | None, tuple[str, str, str] | None]:
    """（解析結果, 問題（代碼, 欄位, 值））。"""
    try:
        seller = _seller(values.get("seller_tax_id"))
    except Problem:
        return None, ("seller_invalid", "seller_tax_id", str(values.get("seller_tax_id")))
    try:
        number = purchasing_receipts.invoice_no(values.get("invoice_no"))
    except Problem:
        return None, ("invoice_no_invalid", "invoice_no", str(values.get("invoice_no")))
    amounts = {}
    for key in ("net", "tax"):
        amount = _int(values.get(key))
        if amount is None:
            return None, ("amount_invalid", key, str(values.get(key)))
        amounts[key] = amount
    return (
        Parsed(
            seller_tax_id=seller,
            invoice_no=number,
            invoice_date=_day(values.get("invoice_date")),
            net=amounts["net"],
            tax=amounts["tax"],
            format_code=_text(values.get("format_code"), 10),
            buyer_tax_id=_text(values.get("buyer_tax_id"), 20),
            seller_name=_text(values.get("seller_name")),
        ),
        None,
    )


def _existing_rows(
    db: Session, company_id: uuid.UUID, period: str, *, lock: bool = False
) -> dict[tuple[str, str], InputImportRow]:
    stmt = (
        select(InputImportRow)
        .where(InputImportRow.company_id == company_id, InputImportRow.vat_period == period)
        .order_by(InputImportRow.seller_tax_id, InputImportRow.invoice_no)
    )
    if lock:
        stmt = stmt.with_for_update()
    return {(r.seller_tax_id, r.invoice_no): r for r in db.execute(stmt).scalars()}


def _other_periods(
    db: Session, company_id: uuid.UUID, period: str, keys: set[tuple[str, str]]
) -> dict[tuple[str, str], InputImportRow]:
    """同一張發票（賣方統編, 號碼）已經匯入在其他期別的列。"""
    if not keys:
        return {}
    stmt = select(InputImportRow).where(
        InputImportRow.company_id == company_id,
        InputImportRow.vat_period != period,
        tuple_(InputImportRow.seller_tax_id, InputImportRow.invoice_no).in_(sorted(keys)),
    )
    return {(r.seller_tax_id, r.invoice_no): r for r in db.execute(stmt).scalars()}


UPDATE_ACTION = "這次會更新它的資料"
OTHER_PERIOD_ACTION = "這次不會在這一期重複匯入；要處理請到那一期"


def _precheck(
    ctx: CommandContext, batch: ImpBatchRow, rows: list[NormalizedRow]
) -> list[RowResult]:
    company = ctx.require_workspace()
    period = batch.params["vat_period"]
    cycle = input_docs.cycle_of(ctx.db, company.id)
    label = periods.label(period, cycle)
    existing = _existing_rows(ctx.db, company.id, period)
    parsed_all = [_parse(row.values) for row in rows]
    others = _other_periods(
        ctx.db,
        company.id,
        period,
        {(p.seller_tax_id, p.invoice_no) for p, _e in parsed_all if p is not None},
    )
    seen: set[tuple[str, str]] = set()
    out: list[RowResult] = []
    for row, (parsed, problem) in zip(rows, parsed_all, strict=True):
        if parsed is None:
            assert problem is not None
            code, field, value = problem
            params = {"field": field, "field_label": LABELS[field], "value": value}
            out.append(RowResult(row.row_no, "error", code, params))
            continue
        key = (parsed.seller_tax_id, parsed.invoice_no)
        if key in seen:
            out.append(
                RowResult(row.row_no, "error", "duplicate_in_file", {"value": parsed.invoice_no})
            )
            continue
        seen.add(key)
        found = existing.get(key)
        if found is not None:
            if found.status in (REJECTED, LINKED):
                params = {"status_label": STATUS_LABELS[found.status]}
                out.append(RowResult(row.row_no, "existing", "row_handled", params))
            else:
                params = {"period_label": label, "action": UPDATE_ACTION}
                out.append(RowResult(row.row_no, "existing", "row_existing", params))
            continue
        other = others.get(key)
        if other is not None:
            params = {
                "period_label": periods.label(other.vat_period, cycle),
                "action": OTHER_PERIOD_ACTION,
            }
            out.append(RowResult(row.row_no, "existing", "row_existing", params))
            continue
        if periods.period_of(parsed.invoice_date, cycle) != period:
            params = {"value": parsed.invoice_date.isoformat(), "period_label": label}
            out.append(RowResult(row.row_no, "warning", "date_other_period", params))
        elif parsed.buyer_tax_id and company.tax_id and parsed.buyer_tax_id != company.tax_id:
            params = {"value": parsed.buyer_tax_id}
            out.append(RowResult(row.row_no, "warning", "buyer_not_us", params))
    return out


# --- 比對 -------------------------------------------------------------------------------------


def _docs_for(
    db: Session, company_id: uuid.UUID, keys: set[tuple[str, str]]
) -> dict[tuple[str, str], InputDocRow]:
    """有效的進項憑證，依（賣方統編, 號碼）。"""
    if not keys:
        return {}
    stmt = select(InputDocRow).where(
        InputDocRow.company_id == company_id,
        InputDocRow.status == input_docs.ACTIVE,
        tuple_(InputDocRow.seller_tax_id, InputDocRow.doc_no).in_(sorted(keys)),
    )
    return {(d.seller_tax_id, d.doc_no): d for d in db.execute(stmt).scalars()}


def _status(row: InputImportRow, doc: InputDocRow | None) -> str:
    if row.status == REJECTED:
        return REJECTED
    if doc is None:
        return NOT_IN_BOOKS
    if (doc.net, doc.tax) != (row.net, row.tax):
        return AMOUNT_MISMATCH
    return LINKED if row.status == LINKED else MATCHED


def effective(db: Session, rows: list[InputImportRow]) -> list[tuple[InputImportRow, str, Any]]:
    """每一列即時的狀態與對到的憑證。"""
    if not rows:
        return []
    company_id = rows[0].company_id
    found = _docs_for(db, company_id, {(r.seller_tax_id, r.invoice_no) for r in rows})
    out = []
    for r in rows:
        doc = found.get((r.seller_tax_id, r.invoice_no))
        out.append((r, _status(r, doc), doc))
    return out


def open_count(db: Session, company_id: uuid.UUID, period: str) -> int:
    """這一期對不上的張數（帳上沒有、金額不同；第 3 步的提醒）。"""
    rows = list(_existing_rows(db, company_id, period).values())
    return sum(1 for _r, s, _d in effective(db, rows) if s in (NOT_IN_BOOKS, AMOUNT_MISMATCH))


# --- 確認 -------------------------------------------------------------------------------------


def _platform_sellers(db: Session, company_id: uuid.UUID) -> dict[str, list[uuid.UUID]]:
    """平台的統一編號 → 公司在這個平台的通路帳號。"""
    out: dict[str, list[uuid.UUID]] = {}
    stmt = select(ChannelAccountRow).where(ChannelAccountRow.company_id == company_id)
    for channel in db.execute(stmt).scalars():
        tax_id = channel_settlement.PLATFORM_TAX_IDS.get(channel.kind)
        if tax_id is not None:
            out.setdefault(tax_id, []).append(channel.id)
    return out


def _link_platform_fees(
    ctx: CommandContext, period: str, rows: dict[tuple[str, str], InputImportRow]
) -> int:
    """平台手續費：同統編、同期的發票合計與手續費待對應合計相同時，建立憑證並連結。回傳連結的張數。"""
    company_id = ctx.require_workspace().id
    linked = 0
    for seller, channel_ids in sorted(_platform_sellers(ctx.db, company_id).items()):
        invoices = sorted(
            (r for (s, _n), r in rows.items() if s == seller and r.status != REJECTED),
            key=lambda r: r.invoice_no,
        )
        if not invoices:
            continue
        pending = fees.fee_pending(ctx.db, company_id, channel_ids, period, lock=True)
        if not pending or all(p.input_doc_id is not None for p in pending):
            continue
        net = sum(r.net for r in invoices)
        tax = sum(r.tax for r in invoices)
        if (sum(p.net for p in pending), sum(p.tax for p in pending)) != (net, tax):
            continue
        found = _docs_for(ctx.db, company_id, {(r.seller_tax_id, r.invoice_no) for r in invoices})
        first: uuid.UUID | None = None
        for r in invoices:
            doc = found.get((r.seller_tax_id, r.invoice_no))
            if doc is None:
                doc = input_docs.create(
                    ctx,
                    doc_no=r.invoice_no,
                    seller_tax_id=r.seller_tax_id,
                    doc_date=r.invoice_date,
                    format_code=input_docs.AUTO_FORMAT,
                    net=r.net,
                    tax=r.tax,
                    source_kind=PLATFORM_FEE,
                    source_id=r.id,
                    source_doc_no=r.invoice_no,
                    vat_period=period,
                )
                _set(ctx, r, LINKED, doc.id)
                linked += 1
            first = first or doc.id
        assert first is not None
        fees.mark_linked(ctx, pending, first)
    return linked


def _rematch(ctx: CommandContext, platform_kind: str, period: str) -> None:
    """撥款入帳新增了手續費待對應（確認或重做）：這一期已經匯入的平台發票重新比對（同一個命令
    交易；Task 18 I3）。"""
    if channel_settlement.PLATFORM_TAX_IDS.get(platform_kind) is None:
        return
    company_id = ctx.require_workspace().id
    _link_platform_fees(ctx, period, _existing_rows(ctx.db, company_id, period, lock=True))


fees.register_pending_hook(_rematch)


def _set(ctx: CommandContext, row: InputImportRow, status: str, doc_id: uuid.UUID | None) -> None:
    row.status = status
    row.input_doc_id = doc_id
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    ctx.db.flush()


def _commit(ctx: CommandContext, batch: ImpBatchRow, rows: list[ImpRowRow]) -> CommitResult:
    company_id = ctx.require_workspace().id
    period = batch.params["vat_period"]
    cycle = input_docs.cycle_of(ctx.db, company_id)
    if periods.is_filed(ctx.db, company_id, period, lock=True):
        raise periods.filed_problem(period, cycle)
    existing = _existing_rows(ctx.db, company_id, period, lock=True)
    parsed_rows: list[Parsed] = []
    for r in sorted(rows, key=lambda x: x.row_no):
        parsed, problem = _parse(typed_values(INPUT_KIND, r.values))
        if parsed is None:
            raise RuntimeError("確認時的資料與預檢不同")
        parsed_rows.append(parsed)
    keys = {(p.seller_tax_id, p.invoice_no) for p in parsed_rows}
    found = _docs_for(ctx.db, company_id, keys)
    others = _other_periods(ctx.db, company_id, period, keys)
    for p in parsed_rows:
        key = (p.seller_tax_id, p.invoice_no)
        if key in others:
            # 同一張發票已經匯入在其他期別：不重複記錄（預檢已提示）
            continue
        row = existing.get(key)
        if row is not None and row.status in (REJECTED, LINKED):
            continue
        if row is None:
            row = InputImportRow(
                company_id=company_id,
                id=uuid.uuid4(),
                batch_id=batch.id,
                vat_period=period,
                seller_tax_id=p.seller_tax_id,
                invoice_no=p.invoice_no,
                invoice_date=p.invoice_date,
                net=p.net,
                tax=p.tax,
                status=NOT_IN_BOOKS,
                created_at=ctx.now,
                updated_at=ctx.now,
            )
            existing[key] = row
        else:
            row.row_version += 1
        row.batch_id = batch.id
        row.invoice_date, row.net, row.tax = p.invoice_date, p.net, p.tax
        row.format_code, row.buyer_tax_id = p.format_code, p.buyer_tax_id
        row.seller_name = p.seller_name or row.seller_name
        doc = found.get(key)
        row.status = _status(row, doc)
        row.input_doc_id = doc.id if doc is not None else None
        row.updated_at = ctx.now
        ctx.db.add(row)
    ctx.db.flush()
    linked = _link_platform_fees(ctx, period, existing)
    counts: dict[str, int] = {}
    for _r, status, _d in effective(ctx.db, list(existing.values())):
        counts[status] = counts.get(status, 0) + 1
    data = {"vat_period": period, "counts": counts, "platform_fee_linked": linked}
    return CommitResult(str(batch.id), data)


def _notices(ctx: CommandContext, batch: ImpBatchRow, _rows: list[ImpRowRow]) -> list[str]:
    result = batch.result if isinstance(batch.result, dict) else None
    if not result:
        return []
    counts = result.get("counts") or {}
    parts = [
        f"{STATUS_LABELS[k]} {counts[k]} 張"
        for k in (MATCHED, LINKED, AMOUNT_MISMATCH, NOT_IN_BOOKS, REJECTED)
        if counts.get(k)
    ]
    out = []
    if parts:
        out.append(f"這一期的大平台進項發票：{'、'.join(parts)}")
    if result.get("platform_fee_linked"):
        out.append(
            f"平台手續費的發票 {result['platform_fee_linked']} 張和撥款扣的手續費金額相符，"
            "已經自動建立進項憑證"
        )
    return out


INPUT_KIND = ImportKind(
    kind=KIND,
    module="accounting",
    permission=PERMISSION,
    read_permission=READ,
    label="大平台進項發票",
    fields=FIELDS,
    max_rows=50000,
    params=_period_param,
    precheck=_precheck,
    commit=_commit,
    template_columns=tuple(f.label for f in FIELDS),
    messages=MESSAGES,
    notices=_notices,
)
register_kind(INPUT_KIND)


# --- 讀取 -------------------------------------------------------------------------------------


def _candidates(
    db: Session, company_id: uuid.UUID, sellers: set[str]
) -> dict[str, list[dict[str, str]]]:
    """同賣方、已過帳、沒有有效進項憑證的進貨單（新的在前），依賣方統編。"""
    if not sellers:
        return {}
    rows = db.execute(
        text(
            "SELECT p.tax_id, r.id, r.doc_no, r.doc_date,"
            " (SELECT (e.payload->>'total')::bigint FROM evt_business_event e"
            "   WHERE e.company_id = r.workspace_id AND e.event_type = :t AND e.doc_id = r.id"
            "   AND e.reverses_event_id IS NULL ORDER BY e.id DESC LIMIT 1) AS total"
            " FROM pur_receipt r"
            " JOIN party_trade_profile p ON p.company_id = r.workspace_id"
            "   AND p.party_id = r.supplier_id"
            " WHERE r.workspace_id = :c AND r.status = 'posted' AND p.tax_id = ANY(:s)"
            " AND NOT EXISTS (SELECT 1 FROM acc_input_doc_source s"
            "   WHERE s.company_id = r.workspace_id AND s.source_kind = 'pur_receipt'"
            "   AND s.source_id = r.id AND s.status = 'active')"
            " ORDER BY r.doc_date DESC, r.doc_no DESC"
        ),
        {"c": company_id, "t": "purchasing.receipt_posted", "s": sorted(sellers)},
    ).all()
    out: dict[str, list[dict[str, str]]] = {}
    for r in rows:
        group = out.setdefault(r.tax_id, [])
        if len(group) >= CANDIDATES_MAX:
            continue
        total = f"，含稅 {int(r.total):,} 元" if r.total is not None else ""
        group.append(
            {"id": str(r.id), "label": f"進貨單 {r.doc_no}（{r.doc_date.isoformat()}{total}）"}
        )
    return out


def _expense_link(row: InputImportRow) -> str:
    query = {
        "import_row_id": str(row.id),
        "date": row.invoice_date.isoformat(),
        "amount": str(row.net + row.tax),
        "invoice_no": row.invoice_no,
        "seller_tax_id": row.seller_tax_id,
    }
    if row.format_code in (None, input_docs.AUTO_FORMAT):
        query["invoice_format"] = E_INVOICE
    return f"{EXPENSE_NEW}?{urlencode(query)}"


def _row_out(
    ctx: CommandContext,
    row: InputImportRow,
    status: str,
    doc: InputDocRow | None,
    candidates: list[dict[str, str]],
    platform: "PlatformNote | None" = None,
) -> dict[str, Any]:
    actions: list[dict[str, Any]] = []
    explanation = None
    if status == NOT_IN_BOOKS:
        # 平台手續費的發票：撥款還會對上時不給「記為費用」（會重複入帳）；對不上撥款的
        # （例如刷卡儲值的廣告費）才給，並提醒（Task 18 I3、R1-m1）
        explanation = platform.text if platform is not None else None
        if (platform is None or not platform.awaiting) and routes.may_run(
            ctx, f"{expenses.PREFIX}.create"
        ):
            action = {"verb": "expense", "label": "記為費用", "to": _expense_link(row)}
            if platform is not None:
                action["hint"] = PLATFORM_EXPENSE_HINT
            actions.append(action)
        if candidates and routes.may_run(ctx, LINK_RECEIPT):
            actions.append({"verb": "link_receipt", "label": "這是進貨"})
        if routes.may_run(ctx, REJECT):
            actions.append({"verb": "reject", "label": "不是我們的"})
    elif status == AMOUNT_MISMATCH and doc is not None:
        where = input_docs.source_label(doc.source_kind, doc.source_doc_no)
        explanation = (
            f"帳上是未稅 {doc.net:,} 元、稅額 {doc.tax:,} 元（{where}），"
            f"財政部平台是未稅 {row.net:,} 元、稅額 {row.tax:,} 元"
        )
    out: dict[str, Any] = {
        "id": str(row.id),
        "seller_tax_id": row.seller_tax_id,
        "seller_name": row.seller_name,
        "invoice_no": row.invoice_no,
        "invoice_date": row.invoice_date.isoformat(),
        "net": row.net,
        "tax": row.tax,
        "status": status,
        "status_label": STATUS_LABELS[status],
        "explanation": explanation,
        "actions": actions,
    }
    if status == NOT_IN_BOOKS:
        out["receipt_candidates"] = candidates
    return out


def _all_keys(db: Session, company_id: uuid.UUID) -> set[tuple[str, str]]:
    """公司所有期別匯入過的發票（賣方統編, 號碼）。"""
    rows = db.execute(
        select(InputImportRow.seller_tax_id, InputImportRow.invoice_no).where(
            InputImportRow.company_id == company_id
        )
    ).all()
    return {(r[0], r[1]) for r in rows}


def _missing_on_platform(
    db: Session, company_id: uuid.UUID, period: str, keys: set[tuple[str, str]]
) -> list[dict[str, Any]]:
    """帳上有、財政部平台檔（任何一期）沒有的電子發票。只列資料說得出是電子發票的憑證：手動登錄
    的格式 25、選了電子發票的費用單、平台手續費的發票。進貨或委外加工自動建立的憑證格式預設 25
    （Task 10 M1，單據沒有記發票種類），分不出是電子發票還是三聯式收銀機發票，不列。"""
    stmt = text(
        "SELECT d.id FROM acc_input_doc d"
        " LEFT JOIN acc_expense x ON d.source_kind = :expense"
        "   AND x.workspace_id = d.company_id AND x.id = d.source_id"
        " WHERE d.company_id = :c AND d.vat_period = :p AND d.status = 'active'"
        " AND d.format_code = :fmt"
        " AND (d.source_kind IN (:manual, :fee) OR x.invoice_format = :einv)"
    )
    ids = [
        r[0]
        for r in db.execute(
            stmt,
            {
                "expense": input_docs.EXPENSE_SOURCE,
                "c": company_id,
                "p": period,
                "fmt": input_docs.AUTO_FORMAT,
                "manual": input_docs.MANUAL,
                "fee": PLATFORM_FEE,
                "einv": E_INVOICE,
            },
        ).all()
    ]
    if not ids:
        return []
    docs_ = db.execute(
        select(InputDocRow)
        .where(
            InputDocRow.company_id == company_id,
            InputDocRow.id.in_(ids),  # type: ignore[attr-defined]
        )
        .order_by(InputDocRow.doc_date, InputDocRow.doc_no)
    ).scalars()
    return [
        {
            "id": str(d.id),
            "seller_tax_id": d.seller_tax_id,
            "seller_name": None,
            "invoice_no": d.doc_no,
            "invoice_date": d.doc_date.isoformat(),
            "net": d.net,
            "tax": d.tax,
            "status": MISSING_ON_PLATFORM,
            "status_label": STATUS_LABELS[MISSING_ON_PLATFORM],
            "explanation": MISSING_EXPLANATION,
            "actions": [],
        }
        for d in docs_
        if (d.seller_tax_id, d.doc_no) not in keys
    ]


@dataclass(frozen=True)
class PlatformNote:
    text: str
    awaiting: bool  # 還有撥款會對上（不給「記為費用」）


PLATFORM_EXPENSE_HINT = (
    "如果這張是撥款已經扣掉的手續費，記為費用會重複記帳；"
    "只有另外付款的（例如刷卡儲值廣告費）才記為費用"
)


def _unconfirmed_payouts(
    db: Session, company_id: uuid.UUID, channel_ids: list[uuid.UUID], period: str
) -> bool:
    """這些通路帳號有撥款日落在這一期、還沒確認入帳（或有新版本要重做）的撥款資料。"""
    cycle = input_docs.cycle_of(db, company_id)
    start, end = periods.bounds(period, cycle)
    when = func.coalesce(PayoutStatementRow.payout_date, PayoutStatementRow.period_to)
    stmt = select(PayoutStatementRow).where(
        PayoutStatementRow.company_id == company_id,
        PayoutStatementRow.channel_account_id.in_(channel_ids),  # type: ignore[attr-defined]
        when <= end,
    )
    if period != periods.first_period(db, company_id, cycle):
        stmt = stmt.where(when >= start)
    rows = list(db.execute(stmt).scalars())
    states = payouts.states(db, company_id, rows)
    return any(
        states[r.id][0] in (payouts.UNCONFIRMED, payouts.NEEDS_REDO)
        and periods.default_period(db, company_id, r.payout_date or r.period_to, cycle) == period
        for r in rows
    )


def _platform_notes(
    db: Session,
    company_id: uuid.UUID,
    period: str,
    rows: list[InputImportRow],
    sellers: set[str],
) -> dict[str, PlatformNote]:
    """平台的統編（公司有那個平台的通路帳號）→ 這一期還沒對上的說明（發票與撥款手續費的稅額
    合計）。還有沒連結的手續費或還沒確認的撥款時，說確認撥款後會自動對上；都沒有了還對不上，
    說對不上撥款的手續費、可能是另外付款的費用（Task 18 R1-m1）。"""
    out: dict[str, PlatformNote] = {}
    for seller, channel_ids in _platform_sellers(db, company_id).items():
        if seller not in sellers:
            continue
        invoices = sum(r.tax for r in rows if r.seller_tax_id == seller and r.status != REJECTED)
        pending = fees.fee_pending(db, company_id, channel_ids, period)
        totals = (
            f"（這一期平台發票的稅額合計 {invoices:,} 元、"
            f"撥款扣的手續費稅額 {sum(p.tax for p in pending):,} 元）"
        )
        awaiting = any(p.input_doc_id is None for p in pending) or _unconfirmed_payouts(
            db, company_id, channel_ids, period
        )
        if awaiting:
            text_ = (
                "這是平台手續費的發票，撥款入帳時已經記了費用，不要再記為費用；確認撥款後會自動對上"
                + totals
            )
        else:
            text_ = (
                "這是平台開的發票，但對不上這一期已確認撥款扣的手續費；請核對撥款資料，"
                "如果是另外付款的費用（例如刷卡儲值廣告費）再記為費用" + totals
            )
        out[seller] = PlatformNote(text=text_, awaiting=awaiting)
    return out


def check_out(ctx: CommandContext, period: str) -> dict[str, Any]:
    company_id = ctx.require_workspace().id
    rows = list(_existing_rows(ctx.db, company_id, period).values())
    rows.sort(key=lambda r: (r.invoice_date, r.seller_tax_id, r.invoice_no))
    states = effective(ctx.db, rows)
    open_sellers = {r.seller_tax_id for r, s, _d in states if s == NOT_IN_BOOKS}
    candidates = _candidates(ctx.db, company_id, open_sellers)
    notes = _platform_notes(ctx.db, company_id, period, rows, open_sellers)
    grouped: dict[str, list[dict[str, Any]]] = {NOT_IN_BOOKS: [], AMOUNT_MISMATCH: []}
    for row, status, doc in states:
        if status in grouped:
            grouped[status].append(
                _row_out(
                    ctx,
                    row,
                    status,
                    doc,
                    candidates.get(row.seller_tax_id, []),
                    notes.get(row.seller_tax_id),
                )
            )
    grouped[MISSING_ON_PLATFORM] = (
        _missing_on_platform(ctx.db, company_id, period, _all_keys(ctx.db, company_id))
        if rows
        else []
    )
    sections = []
    for key, (label, explanation) in SECTIONS.items():
        sections.append(
            {"key": key, "label": label, "explanation": explanation, "rows": grouped[key]}
        )
    return {"vat_period": period, "sections": sections}


# --- 命令 -------------------------------------------------------------------------------------


def _load(ctx: CommandContext, rid: object, *, lock: bool) -> InputImportRow:
    company_id = ctx.require_workspace().id
    try:
        key = uuid.UUID(str(rid))
    except ValueError:
        raise _missing() from None
    stmt = select(InputImportRow).where(
        InputImportRow.company_id == company_id, InputImportRow.id == key
    )
    if lock:
        stmt = stmt.with_for_update()
    row = ctx.db.execute(stmt.execution_options(populate_existing=True)).scalars().first()
    if row is None:
        raise _missing()
    return row


def _missing() -> Problem:
    return Problem(404, "record_missing", "找不到這張大平台進項發票，可能不屬於這家公司")


def _require_open(ctx: CommandContext, row: InputImportRow) -> None:
    [(_r, status, _doc)] = effective(ctx.db, [row])
    if status != NOT_IN_BOOKS:
        raise Problem(
            409,
            "import_row_handled",
            f"發票 {row.invoice_no} 已經處理過了（{STATUS_LABELS[status]}），不用再處理",
            detail={"status": status},
        )


def link_receipt(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, _v: int | None = None
) -> str:
    """`input_doc.link_receipt {receipt_id}`：進項發票連到進貨單。"""
    master.require_module(ctx, "accounting")
    if set(body) != {"receipt_id"}:
        raise Problem(422, "payload_invalid", "請選擇要連到哪一張進貨單")
    company_id = ctx.require_workspace().id
    row = _load(ctx, rid, lock=True)
    _require_open(ctx, row)
    cycle = input_docs.cycle_of(ctx.db, company_id)
    if periods.is_filed(ctx.db, company_id, row.vat_period, lock=True):
        raise periods.filed_problem(row.vat_period, cycle)
    receipt_id = master.id_value(body.get("receipt_id"), "receipt_id", code="payload_invalid")
    try:
        receipt = docs.load(ctx, ReceiptRow, receipt_id)
    except Problem as exc:
        if exc.status != 404:
            raise
        raise Problem(404, "record_missing", "找不到這張進貨單，可能不屬於這家公司") from None
    docs.require_status(receipt, docs.POSTED, verb="連到進項發票")
    profile = parties.find_profile(ctx.db, company_id, receipt.supplier_id)
    if profile is None or profile.tax_id != row.seller_tax_id:
        raise Problem(
            409,
            "receipt_mismatch",
            f"進貨單 {receipt.doc_no} 的供應商統一編號不是 {row.seller_tax_id}，不能連到這張發票",
        )
    if input_docs.for_source(ctx.db, company_id, ReceiptRow.__tablename__, receipt.id):
        raise Problem(
            409,
            "receipt_mismatch",
            f"進貨單 {receipt.doc_no} 已經有進項憑證了，請選另一張進貨單",
        )
    amounts = input_docs.receipt_amounts(ctx, receipt.id)
    if amounts is None:
        raise Problem(409, "receipt_mismatch", f"進貨單 {receipt.doc_no} 還沒有入帳，請稍後再試")
    vat_period = max(row.vat_period, periods.period_of(row.invoice_date, cycle))
    doc = input_docs.create(
        ctx,
        doc_no=row.invoice_no,
        seller_tax_id=row.seller_tax_id,
        doc_date=row.invoice_date,
        format_code=input_docs.AUTO_FORMAT,
        net=amounts[0],
        tax=amounts[1],
        source_kind=ReceiptRow.__tablename__,
        source_id=receipt.id,
        source_doc_no=receipt.doc_no,
        vat_period=vat_period,
    )
    input_docs.pending_allowances(ctx, receipt.id, doc)
    # 進貨單也補上供應商發票（之後的補填事件看到同一張憑證，只更新這張來源的金額）
    purchasing_receipts.set_supplier_invoice(
        ctx,
        {"invoice_no": row.invoice_no, "invoice_date": row.invoice_date.isoformat()},
        str(receipt.id),
        receipt.row_version,
    )
    _set(ctx, row, LINKED, doc.id)
    audit.note(
        ctx,
        target_kind="input_import_row",
        target_id=str(row.id),
        changes={
            "status": {"from": NOT_IN_BOOKS, "to": LINKED},
            "receipt": {"from": None, "to": receipt.doc_no},
        },
    )
    return str(row.id)


def reject(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, _v: int | None = None
) -> str:
    """`input_doc.reject {reason}`：不是我們的發票。"""
    master.require_module(ctx, "accounting")
    if set(body) != {"reason"}:
        raise Problem(422, "payload_invalid", "請填寫為什麼這張不是我們的發票")
    reason = body.get("reason")
    text_ = reason.strip() if isinstance(reason, str) else ""
    if not text_ or len(text_) > REASON_MAX:
        raise Problem(
            422, "reason_required", f"請填寫為什麼這張不是我們的發票（{REASON_MAX} 字以內）"
        )
    row = _load(ctx, rid, lock=True)
    _require_open(ctx, row)
    row.reject_reason = text_
    _set(ctx, row, REJECTED, None)
    audit.note(
        ctx,
        target_kind="input_import_row",
        target_id=str(row.id),
        changes={
            "status": {"from": NOT_IN_BOOKS, "to": REJECTED},
            "reason": {"from": None, "to": text_},
        },
    )
    return str(row.id)


# --- 費用單的連結（Task 10 的掛鉤） -------------------------------------------------------------


def _hook_load(ctx: CommandContext, row_id: uuid.UUID) -> expenses.ImportRow:
    row = _load(ctx, row_id, lock=False)
    _require_open(ctx, row)
    return expenses.ImportRow(
        seller_tax_id=row.seller_tax_id, invoice_no=row.invoice_no, net=row.net, tax=row.tax
    )


def _hook_link(ctx: CommandContext, row_id: uuid.UUID, input_doc_id: uuid.UUID) -> None:
    _set(ctx, _load(ctx, row_id, lock=True), LINKED, input_doc_id)


def _hook_unlink(ctx: CommandContext, row_id: uuid.UUID) -> None:
    # 匯入列可能已經不在了（改申報週期時去除重複的舊資料）：費用單作廢照常進行（R1-m2）
    stmt = select(InputImportRow).where(
        InputImportRow.company_id == ctx.require_workspace().id, InputImportRow.id == row_id
    )
    row = ctx.db.execute(stmt.with_for_update()).scalars().first()
    if row is not None and row.status == LINKED:
        _set(ctx, row, NOT_IN_BOOKS, None)


expenses.register_import_rows(
    expenses.ImportRowHooks(load=_hook_load, link=_hook_link, unlink=_hook_unlink)
)
