"""門市發票登錄掛鉤（子專案 2 §5.12，藍圖 #77；子專案 4 §5.7 實作處理器）。

門市銷售單過帳時，有 `rtl_store_sale_invoice` 才呼叫 `register`（同一個交易；以
`store_sale_id`＋`invoice_no` 冪等），`RegisterResult` 列出「已登錄」與「同號碼已存在而略過」的
發票號碼；門市銷售單作廢時呼叫 `withdraw`。沒有處理器（子專案 4 未啟用）時不呼叫，
`invoices_registered = false`。
"""

import uuid
from dataclasses import dataclass
from datetime import date
from typing import Protocol

from src.core.tax import TaxType
from src.platform.context import CommandContext


@dataclass(frozen=True)
class StoreSaleInvoice:
    invoice_no: str
    invoice_date: date
    tax_type: TaxType
    # 含稅總額（元）
    total: int
    buyer_tax_id: str | None
    voided: bool


@dataclass(frozen=True)
class RegisterResult:
    registered: list[str]
    skipped: list[str]


class StoreInvoiceHandler(Protocol):
    def register(
        self, ctx: CommandContext, store_sale_id: uuid.UUID, invoices: list[StoreSaleInvoice]
    ) -> RegisterResult: ...

    def withdraw(self, ctx: CommandContext, store_sale_id: uuid.UUID) -> None: ...


_HANDLER: list[StoreInvoiceHandler] = []


def register(handler: StoreInvoiceHandler) -> None:
    """註冊處理器（只有一個；再註冊時取代原本的）。"""
    _HANDLER[:] = [handler]


def current() -> StoreInvoiceHandler | None:
    return _HANDLER[0] if _HANDLER else None


def clear() -> None:
    _HANDLER.clear()
