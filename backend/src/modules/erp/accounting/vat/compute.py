"""營業稅期的 401 計算（細部設計 §5.13）。401 各列、後續的申報書檔與媒體檔都讀同一個 `VatResult`，
不在兩處各算一次。

`compute(db, company_id, period, *, carry_forward_in=None) -> VatResult`：
- **銷項**：一律呼叫已註冊來源的 `period_summary(db, company_id, period)`（`output_sources`）。
  `external_by_kind` 只是明細說明，不加進任何列（外部登錄的發票已經計入各欄）。B2C 的未稅與稅額取
  彙總逐張計算的值（`B2C_BASIS = "per_invoice"`，待查證 5 確定後只改這個常數）。另逐頁讀
  `period_details` 核對：明細有資料而且應稅稅額合計和彙總不同時加提醒。來源以
  `output_sources.for_company` 取得；沒有註冊來源、或來源不適用這家公司（沒有啟用電子發票）時
  `source_registered = False`、銷項各列為 0，提醒「電子發票模組未啟用…」，其他步驟照常。
  `101 = 銷項稅額 − 退回折讓稅額`。來源提供 `filing_warnings` 時，它回的句子加進「銷項」的提醒。
- **進項**：本期（`vat_period`）有效的 `acc_input_doc`。扣抵代號 1 進貨及費用、2 固定資產；
  3、4 不得扣抵（列在 `non_deductible`，不計入 107）。依 401 的憑證類別彙總：格式 21 統一發票
  扣抵聯、25 三聯式收銀機發票扣抵聯及一般稅額計算之電子發票、22 載有稅額之其他憑證、23／24
  退出及折讓；退出折讓依原憑證的扣抵代號歸類。`107 = 可扣抵進項稅額 − 退出折讓稅額`。
  來源單據已作廢、但沖回傳票還沒入帳（入帳失敗）的憑證不計入（Task 10 M7）：只看來源單據本身的
  狀態，扣掉作廢來源的金額（使用者登錄的憑證，建立它的費用單作廢時整張不計），並加提醒。
- `108` 上期累積留抵：參數 `carry_forward_in`；沒有給時取這一期已存的值，再沒有時取上一期結果的
  `115`，都沒有時 0。`x = 101 − 107 − 108`；`x ≥ 0` 時 `111 = x`，否則 `112 = −x`。
- 退稅（401 申報書的計算式，Task 19 修正波次 1）：`113` 得退稅限額 ＝ 零稅率銷售額合計（代號 23）
  × 5%（四捨五入到元）＋ 固定資產進項稅額合計（代號 47，扣掉退出折讓）；`114` 本期應退稅額 ＝
  `min(112, 113)`；`115` 累積留抵 ＝ `112 − 114`。**未查證**：113 的四捨五入方式（列在待查證 2）。
- 有免稅銷售額且有進項稅額時 `mixed_exempt = True`（兼營營業人的不得扣抵比例第一版請記帳士處理）。

`notices` 與 `notice_steps` 一一對應（提醒放在營業稅的哪一步：`output`、`input`、`compute`）。
`to_json` / `from_json`：存進 `acc_vat_period.result_json` 的快照。
"""

import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

from sqlalchemy import select, text
from sqlmodel import Session

from src.modules.erp.accounting.vat import input_docs, output_sources, periods
from src.modules.erp.accounting.vat.input_docs import InputDocRow, InputDocSourceRow
from src.modules.erp.common import docs

B2C_BASIS = "per_invoice"
NO_SOURCE_NOTICE = "電子發票模組未啟用，銷項發票資料請由記帳士在申報系統填列"
MIXED_EXEMPT_NOTICE = (
    "你的公司本期有免稅銷售，需要依兼營營業人規定計算不得扣抵比例，第一版請由記帳士在申報系統計算"
)
# 進項憑證的 401 憑證類別（法規規則：格式代號 → 401 的進項列）
INPUT_CATEGORIES: dict[str, str] = {
    "21": "invoice",
    "25": "einvoice",
    "22": "other_with_tax",
    "23": "returns",
    "24": "returns",
}
INPUT_CATEGORY_LABELS: dict[str, str] = {
    "invoice": "統一發票扣抵聯",
    "einvoice": "三聯式收銀機發票扣抵聯及一般稅額計算之電子發票",
    "other_with_tax": "載有稅額之其他憑證（含二聯式收銀機發票）",
    "returns": "減：退出及折讓",
}
PURCHASES = "purchases_and_expenses"
FIXED_ASSETS = "fixed_assets"
TAX_RATE_NUM, TAX_RATE_DEN = 5, 105


def _zero() -> dict[str, int]:
    return {"net": 0, "tax": 0}


@dataclass
class VatResult:
    """401 計算結果（元）。`output = {rows, total_tax}`（`total_tax` 是代號 101）；
    `input = {purchases_and_expenses, fixed_assets, by_category, returns, non_deductible,
    deductible_tax}`（`deductible_tax` 是代號 107）。"""

    output: dict[str, Any]
    input: dict[str, Any]
    carry_forward_in: int
    payable: int
    refundable: int
    carry_forward_out: int
    mixed_exempt: bool
    notices: list[str]
    source_registered: bool
    notice_steps: list[str] = field(default_factory=list)
    # 不計入本期的進項憑證（來源單據已作廢）：`[{input_doc_id, doc_no, source, net, tax}]`
    excluded_inputs: list[dict[str, Any]] = field(default_factory=list)
    # 銷項彙總的使用份數與作廢張數（第 2 步顯示）
    invoices_used: int = 0
    voided_count: int = 0
    # 113 得退稅限額、114 本期應退稅額（`carry_forward_out` 是 115 ＝ 112 − 114）
    refund_limit: int = 0
    refund: int = 0

    # `compute` 計入的憑證（不存進快照；`differences` 沿用，免得再查一次）
    counted: "list[CountedDoc] | None" = field(default=None, repr=False, compare=False)

    def notice(self, step: str, text_: str) -> None:
        self.notices.append(text_)
        self.notice_steps.append(step)

    def tagged_notices(self) -> list[dict[str, str]]:
        return [
            {"step": step, "text": text_}
            for step, text_ in zip(self.notice_steps, self.notices, strict=True)
        ]

    def to_json(self) -> dict[str, Any]:
        counted, self.counted = self.counted, None
        try:
            data = asdict(self)
            data.pop("counted")
            return data
        finally:
            self.counted = counted


def from_json(data: dict[str, Any]) -> VatResult:
    keys = set(VatResult.__dataclass_fields__) - {"counted"}
    return VatResult(**{k: v for k, v in data.items() if k in keys})


# --- 銷項 -------------------------------------------------------------------------------------


def _ret(summary: output_sources.VatPeriodSummary, tax_type: str) -> dict[str, int]:
    found = summary.returns.get(tax_type) or {}
    return {"net": int(found.get("net", 0)), "tax": int(found.get("tax", 0))}


def _row(key: str, label: str, net: int, tax: int = 0) -> dict[str, Any]:
    return {"key": key, "label": label, "net": net, "tax": tax}


def duplicate_tax(inclusive: int) -> int:
    """二聯式含稅總額內含的稅額（＝含稅總額×5／105 四捨五入；整數元時不會剛好是 0.5）。"""
    return inclusive - round(inclusive * (TAX_RATE_DEN - TAX_RATE_NUM) / TAX_RATE_DEN)


def _einvoice(summary: output_sources.VatPeriodSummary) -> tuple[int, int]:
    if B2C_BASIS == "per_invoice":
        return summary.einvoice_taxable_net, summary.einvoice_taxable_tax
    raise NotImplementedError(f"B2C 的計算層級 {B2C_BASIS} 還沒有實作")


def output_rows(summary: output_sources.VatPeriodSummary) -> tuple[list[dict[str, Any]], int]:
    """401 銷項各列與 101（銷項稅額 − 退回折讓稅額）。"""
    e_net, e_tax = _einvoice(summary)
    dup = summary.duplicate_register_inclusive
    dup_tax = duplicate_tax(dup)
    returns = _ret(summary, "taxable")
    zero_returns = _ret(summary, "zero_rated")
    exempt_returns = _ret(summary, "exempt")
    # 二聯式的含稅總額在申報書上拆成銷售額與稅額（作業要點第十八點（十五）1（1）：
    # 銷項稅額＝含稅總額÷（1＋徵收率）×徵收率（四捨五入），銷售額＝含稅總額－銷項稅額）
    dup_net = dup - dup_tax
    taxable_net = summary.triplicate_net + e_net + dup_net - returns["net"]
    total_tax = summary.triplicate_tax + e_tax + dup_tax - returns["tax"]
    zero = summary.zero_rated_non_customs + summary.zero_rated_customs - zero_returns["net"]
    exempt = summary.exempt - exempt_returns["net"]
    rows = [
        _row(
            "triplicate",
            "三聯式發票、電子計算機發票",
            summary.triplicate_net,
            summary.triplicate_tax,
        ),
        _row("einvoice", "收銀機發票（三聯式）及電子發票", e_net, e_tax),
        _row("duplicate", "二聯式發票、收銀機發票（二聯式）", dup_net, dup_tax),
        _row("returns", "減：退回及折讓", returns["net"], returns["tax"]),
        _row("taxable_total", "應稅銷售額合計", taxable_net, total_tax),
        _row(
            "zero_rated_non_customs", "零稅率銷售額（非經海關出口）", summary.zero_rated_non_customs
        ),
        _row("zero_rated_customs", "零稅率銷售額（經海關出口）", summary.zero_rated_customs),
        _row("zero_rated_returns", "減：零稅率退回及折讓", zero_returns["net"]),
        _row("exempt", "免稅銷售額", summary.exempt),
        _row("exempt_returns", "減：免稅退回及折讓", exempt_returns["net"]),
        _row("sales_total", "銷售額總計", taxable_net + zero + exempt),
    ]
    return rows, total_tax


def _check_details(
    result: VatResult,
    source: output_sources.VatOutputSource,
    db: Session,
    company_id: uuid.UUID,
    period: str,
) -> None:
    """明細與彙總的應稅稅額核對（明細有資料時）。二聯式收銀機發票是含稅金額，不在這裡核對。"""
    rows = output_sources.all_details(source, db, company_id, period)
    if not rows:
        return
    total = 0
    for row in rows:
        if row.voided or row.tax_category != "1" or row.invoice_kind == "cash_register_duplicate":
            continue
        total += -row.tax if row.invoice_kind == "e_invoice_allowance" else row.tax
    rows_by_key = {r["key"]: r for r in result.output["rows"]}
    filed = result.output["total_tax"] - rows_by_key["duplicate"]["tax"]
    if total != filed:
        result.notice(
            "output",
            f"銷項發票明細的稅額合計 {total:,} 元和彙總的 {filed:,} 元不同，"
            "請電子發票模組檢查本期的發票資料",
        )


# --- 進項 -------------------------------------------------------------------------------------


@dataclass
class CountedDoc:
    """本期計入的進項憑證與實際計入的金額（扣掉已作廢的來源）。"""

    row: InputDocRow
    net: int
    tax: int


def _source_status(
    db: Session, company_id: uuid.UUID, pairs: set[tuple[str, uuid.UUID]]
) -> set[tuple[str, uuid.UUID]]:
    """（來源種類, id）之中，來源單據本身已作廢的。"""
    voided: set[tuple[str, uuid.UUID]] = set()
    kinds: dict[str, list[uuid.UUID]] = {}
    for kind, sid in pairs:
        kinds.setdefault(kind, []).append(sid)
    for kind, ids in sorted(kinds.items()):
        try:
            table = docs.doc_table(kind)
        except KeyError:
            continue
        model: Any = table.model
        owner = getattr(model, "workspace_id", None)
        if owner is None:
            owner = model.company_id
        found = db.execute(
            select(model.id).where(
                owner == company_id, model.id.in_(ids), model.status == table.void_status
            )
        ).scalars()
        voided |= {(kind, sid) for sid in found}
    return voided


def counted_input_docs(
    db: Session, company_id: uuid.UUID, period: str
) -> tuple[list[CountedDoc], list[dict[str, Any]]]:
    """本期計入 401 的進項憑證，與因來源單據已作廢而不計（或扣掉部分金額）的說明。"""
    rows = list(
        db.execute(
            select(InputDocRow)
            .where(
                InputDocRow.company_id == company_id,
                InputDocRow.vat_period == period,
                InputDocRow.status == input_docs.ACTIVE,
            )
            .order_by(InputDocRow.doc_date, InputDocRow.doc_no, InputDocRow.id)
        ).scalars()
    )
    ids = [r.id for r in rows]
    links: dict[uuid.UUID, list[InputDocSourceRow]] = {}
    if ids:
        for link in db.execute(
            select(InputDocSourceRow).where(
                InputDocSourceRow.company_id == company_id,
                InputDocSourceRow.input_doc_id.in_(ids),  # type: ignore[attr-defined]
                InputDocSourceRow.status == input_docs.ACTIVE,
            )
        ).scalars():
            links.setdefault(link.input_doc_id, []).append(link)
    pairs = {(link.source_kind, link.source_id) for group in links.values() for link in group}
    for r in rows:
        if r.source_id is not None:
            pairs.add((r.source_kind, r.source_id))
    voided = _source_status(db, company_id, pairs)
    counted: list[CountedDoc] = []
    excluded: list[dict[str, Any]] = []
    for r in rows:
        mine = links.get(r.id, [])
        if input_docs.merges(r):
            gone = [link for link in mine if (link.source_kind, link.source_id) in voided]
            net = r.net - sum(link.net for link in gone)
            tax = r.tax - sum(link.tax for link in gone)
            for link in gone:
                excluded.append(
                    _excluded(r, link.source_kind, link.source_doc_no, link.net, link.tax)
                )
            if gone and len(gone) == len(mine):
                continue
            counted.append(CountedDoc(r, max(net, 0), max(tax, 0)))
            continue
        if r.source_id is not None and (r.source_kind, r.source_id) in voided:
            excluded.append(_excluded(r, r.source_kind, r.source_doc_no, r.net, r.tax))
            continue
        counted.append(CountedDoc(r, r.net, r.tax))
    return counted, excluded


def _excluded(
    row: InputDocRow, kind: str, doc_no: str | None, net: int, tax: int
) -> dict[str, Any]:
    return {
        "input_doc_id": str(row.id),
        "doc_no": row.doc_no,
        "source": input_docs.source_label(kind, doc_no),
        "net": net,
        "tax": tax,
    }


def input_totals(db: Session, company_id: uuid.UUID, counted: list[CountedDoc]) -> dict[str, Any]:
    originals: dict[uuid.UUID, str] = {}
    wanted = {c.row.original_doc_id for c in counted if c.row.original_doc_id is not None}
    if wanted:
        for row in db.execute(
            select(InputDocRow).where(
                InputDocRow.company_id == company_id,
                InputDocRow.id.in_(wanted),  # type: ignore[attr-defined]
            )
        ).scalars():
            originals[row.id] = row.deduction_code
    by_category = {
        key: {PURCHASES: _zero(), FIXED_ASSETS: _zero()} for key in INPUT_CATEGORY_LABELS
    }
    purchases, fixed, returns, non_deductible = _zero(), _zero(), _zero(), _zero()
    for c in counted:
        category = INPUT_CATEGORIES[c.row.format_code]
        code = c.row.deduction_code
        if c.row.original_doc_id is not None:
            code = originals.get(c.row.original_doc_id, code)
        if not input_docs.deductible(code):
            target = non_deductible
            sign = -1 if category == "returns" else 1
            target["net"] += sign * c.net
            target["tax"] += sign * c.tax
            continue
        bucket = FIXED_ASSETS if code == "2" else PURCHASES
        cell = by_category[category][bucket]
        cell["net"] += c.net
        cell["tax"] += c.tax
        target = (
            returns if category == "returns" else (fixed if bucket == FIXED_ASSETS else purchases)
        )
        target["net"] += c.net
        target["tax"] += c.tax
    return {
        PURCHASES: purchases,
        FIXED_ASSETS: fixed,
        "by_category": by_category,
        "returns": returns,
        "non_deductible": non_deductible,
        "deductible_tax": purchases["tax"] + fixed["tax"] - returns["tax"],
    }


# --- 留抵 -------------------------------------------------------------------------------------


def stored(db: Session, company_id: uuid.UUID, period: str) -> dict[str, Any] | None:
    row = db.execute(
        text(
            "SELECT status, carry_forward_in, result_json FROM acc_vat_period"
            " WHERE company_id = :c AND period = :p"
        ),
        {"c": company_id, "p": period},
    ).first()
    return dict(row._mapping) if row is not None else None


def previous_carry_forward(db: Session, company_id: uuid.UUID, period: str) -> int | None:
    """上一期準備完成或已申報的結果裡的 115；上一期還沒準備時 None。"""
    cycle = input_docs.cycle_of(db, company_id)
    before = stored(db, company_id, periods.previous_period(period, cycle))
    if before is None or before["status"] == "open" or not before["result_json"]:
        return None
    return int(before["result_json"].get("carry_forward_out", 0))


def _carry_in(db: Session, company_id: uuid.UUID, period: str, given: int | None) -> int:
    if given is not None:
        return given
    mine = stored(db, company_id, period)
    if mine is not None and mine["carry_forward_in"] is not None:
        return int(mine["carry_forward_in"])
    previous = previous_carry_forward(db, company_id, period)
    return previous or 0


def live_output_tax(db: Session, company_id: uuid.UUID, period: str) -> int | None:
    """已註冊來源時即時的 101（準備後的變動檢查）；沒有來源時 None。"""
    source = output_sources.for_company(db, company_id)
    if source is None:
        return None
    return output_rows(source.period_summary(db, company_id, period))[1]


# --- 退稅限額 ---------------------------------------------------------------------------------


def _half_up(numerator: int, denominator: int) -> int:
    """非負數的四捨五入到整數。"""
    return (2 * numerator + denominator) // (2 * denominator)


def refund_limit(rows: list[dict[str, Any]], inputs: dict[str, Any]) -> int:
    """401 代號 113：零稅率銷售額合計（代號 23）× 5% ＋ 固定資產進項稅額合計（代號 47）。"""
    by_key = {r["key"]: r for r in rows}
    zero = (
        by_key["zero_rated_non_customs"]["net"]
        + by_key["zero_rated_customs"]["net"]
        - by_key["zero_rated_returns"]["net"]
    )
    fixed_tax = inputs[FIXED_ASSETS]["tax"] - inputs["by_category"]["returns"][FIXED_ASSETS]["tax"]
    zero_part = _half_up(zero * TAX_RATE_NUM, 100) if zero > 0 else 0
    return max(zero_part + fixed_tax, 0)


# --- 計算 -------------------------------------------------------------------------------------


def compute(
    db: Session, company_id: uuid.UUID, period: str, *, carry_forward_in: int | None = None
) -> VatResult:
    source = output_sources.for_company(db, company_id)
    summary = (
        source.period_summary(db, company_id, period)
        if source is not None
        else output_sources.empty_summary()
    )
    rows, total_tax = output_rows(summary)
    counted, excluded = counted_input_docs(db, company_id, period)
    inputs = input_totals(db, company_id, counted)
    carry_in = _carry_in(db, company_id, period, carry_forward_in)
    x = total_tax - inputs["deductible_tax"] - carry_in
    payable, refundable = (x, 0) if x >= 0 else (0, -x)
    limit = refund_limit(rows, inputs)
    refund = min(refundable, limit)
    result = VatResult(
        output={"rows": rows, "total_tax": total_tax},
        input=inputs,
        carry_forward_in=carry_in,
        payable=payable,
        refundable=refundable,
        carry_forward_out=refundable - refund,
        mixed_exempt=summary.exempt > 0
        and inputs[PURCHASES]["tax"] + inputs[FIXED_ASSETS]["tax"] > 0,
        notices=[],
        source_registered=source is not None,
        excluded_inputs=excluded,
        invoices_used=summary.invoices_used,
        voided_count=summary.voided_count,
        refund_limit=limit,
        refund=refund,
        counted=counted,
    )
    if source is None:
        result.notice("output", NO_SOURCE_NOTICE)
    else:
        _check_details(result, source, db, company_id, period)
        warnings = getattr(source, "filing_warnings", None)
        for text_ in warnings(db, company_id, period) if warnings is not None else []:
            result.notice("output", text_)
    for item in excluded:
        result.notice(
            "input",
            f"{item['source']} 已經作廢，但沖回傳票還沒入帳（請到入帳待處理重新入帳）；"
            f"發票 {item['doc_no']} 的稅額 {item['tax']:,} 元不計入本期扣抵",
        )
    if result.mixed_exempt:
        result.notice("compute", MIXED_EXEMPT_NOTICE)
    return result
