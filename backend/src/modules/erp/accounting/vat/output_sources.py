"""401 銷項資料來源掛鉤（細部設計 §5.13，藍圖 #40）：本子專案定義契約，子專案 4（電子發票）實作並以
`register(source)` 註冊；沒有註冊時 401 照常走完其他步驟，銷項各列為 0（`compute`）。

**`VatPeriodSummary`**（整數元）。外部登錄的發票已經計入各欄，不得再加一次：
- `einvoice_taxable_net/tax`：401「收銀機發票（三聯式）及電子發票」列（B2B 與 B2C 合計），已含
  外部登錄的 `e_invoice` 與 `cash_register_triplicate`；
- `triplicate_net/tax`：「三聯式發票、電子計算機發票」列，已含 `triplicate` 與 `computer`；
- `duplicate_register_inclusive`：「二聯式發票、收銀機發票（二聯式）」的含稅總額，已含
  `cash_register_duplicate`；
- `b2c_inclusive_total`（B2C 整期含稅總額）、`zero_rated_non_customs`、`zero_rated_customs`、
  `exempt`、`returns`（依稅別 `taxable`／`zero_rated`／`exempt` 的 `{net, tax}`，依折讓開立的期別）
  也都含外部登錄者；
- `external_by_kind[kind]`（內層鍵固定 `count, net, tax, total`）只是明細說明，`compute` 不把它加進
  任何 401 列。

**`VatDetailRow`**：`invoice_kind` 是 `INVOICE_KINDS` 之一（固定列舉）；`e_invoice_allowance` 列的
`invoice_no` 是原發票號碼；混合稅別的發票（課稅別 9）依稅別拆成多列、同一個 `invoice_no`。

**`VatOutputSource`**：`period_summary(db, company_id, period)`、`period_details(db, company_id,
period, cursor) -> Page`（`db` 是第一個參數；`period` 是民國年＋期末月，例如 `"11512"`；
`next_cursor` 為 None 時是最後一頁）。來源可以另外提供 `enabled(db, company_id) -> bool`：
回 False 的公司視同沒有註冊來源（例如公司沒有啟用電子發票模組）。來源也可以提供
`filing_warnings(db, company_id, period) -> list[str]`：申報前要提醒的事（例如還沒確定有沒有開出的
發票或折讓），`compute` 放進第 2 步「銷項」的提醒（不擋下準備與申報）。

**呼叫端一律用 `for_company(db, company_id)` 取得來源**（不直接用 `current()`）：註冊是全程式的，
是否適用是每家公司各自決定。
"""

import uuid
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal, Protocol

from sqlmodel import Session

INVOICE_KINDS = (
    "e_invoice",
    "triplicate",
    "computer",
    "cash_register_triplicate",
    "cash_register_duplicate",
    "e_invoice_allowance",
)
InvoiceKind = Literal[
    "e_invoice",
    "triplicate",
    "computer",
    "cash_register_triplicate",
    "cash_register_duplicate",
    "e_invoice_allowance",
]
TaxCategory = Literal["1", "2", "3", "F", "D"]
# `returns` 的稅別鍵（與子專案 2 的 `net_by_tax` 相同）
RETURN_TAX_TYPES = ("taxable", "zero_rated", "exempt")


@dataclass
class VatPeriodSummary:
    invoices_used: int
    voided_count: int
    einvoice_taxable_net: int
    einvoice_taxable_tax: int
    b2c_inclusive_total: int
    triplicate_net: int
    triplicate_tax: int
    duplicate_register_inclusive: int
    zero_rated_non_customs: int
    zero_rated_customs: int
    exempt: int
    returns: dict[str, dict[str, int]]
    voided_invoice_nos: list[str]
    external_by_kind: dict[str, dict[str, int]]


@dataclass
class VatDetailRow:
    invoice_kind: InvoiceKind
    invoice_no: str
    invoice_date: date
    buyer_tax_id: str | None
    net: int
    tax: int
    tax_category: TaxCategory
    customs: str | None
    voided: bool
    source_ref: str | None


@dataclass
class Page:
    items: list[Any] = field(default_factory=list)
    next_cursor: str | None = None


class VatOutputSource(Protocol):
    def period_summary(
        self, db: Session, company_id: uuid.UUID, period: str
    ) -> VatPeriodSummary: ...

    def period_details(
        self, db: Session, company_id: uuid.UUID, period: str, cursor: str | None
    ) -> Page: ...


_SOURCE: list[VatOutputSource] = []


def register(source: VatOutputSource) -> None:
    """註冊銷項資料來源（只會有一個；重複註冊時取代）。"""
    _SOURCE[:] = [source]


def current() -> VatOutputSource | None:
    return _SOURCE[0] if _SOURCE else None


def for_company(db: Session, company_id: uuid.UUID) -> VatOutputSource | None:
    """這家公司適用的來源：有註冊、而且來源的 `enabled`（有提供時）對這家公司回 True；
    否則 None（與沒有註冊來源相同）。"""
    source = current()
    if source is None:
        return None
    enabled = getattr(source, "enabled", None)
    if enabled is not None and not enabled(db, company_id):
        return None
    return source


def clear() -> None:
    """測試用：取消註冊。"""
    _SOURCE.clear()


def empty_summary() -> VatPeriodSummary:
    """沒有註冊來源時的彙總（每一欄都是 0）。"""
    return VatPeriodSummary(
        invoices_used=0,
        voided_count=0,
        einvoice_taxable_net=0,
        einvoice_taxable_tax=0,
        b2c_inclusive_total=0,
        triplicate_net=0,
        triplicate_tax=0,
        duplicate_register_inclusive=0,
        zero_rated_non_customs=0,
        zero_rated_customs=0,
        exempt=0,
        returns={},
        voided_invoice_nos=[],
        external_by_kind={},
    )


def all_details(
    source: VatOutputSource, db: Session, company_id: uuid.UUID, period: str
) -> list[VatDetailRow]:
    """逐頁取完 `period_details`（`next_cursor` 為 None 時停止）。"""
    out: list[VatDetailRow] = []
    cursor: str | None = None
    seen: set[str] = set()
    while True:
        page = source.period_details(db, company_id, period, cursor)
        out += list(page.items)
        cursor = page.next_cursor
        if cursor is None or cursor in seen:
            return out
        seen.add(cursor)
