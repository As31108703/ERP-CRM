"""收款轉接器（細部設計 §5.5.4「轉接器介面先留」）。

v1 只有人工收款（`ManualCollector`）：客戶匯款到我們的帳戶，我們的會計在營運公司以子專案 3
沖帳（`settlement.py` 讀沖帳事件），或在平台後台人工登記。之後加信用卡定期定額（例如綠界）時
實作同一個介面並 `register`，帳單流程不變：開立帳單後呼叫 `current().charge(bill)`，
回 `paid` 時與人工登記走同一個 `bills.pay`。
"""

from dataclasses import dataclass
from typing import Literal, Protocol

from src.modules.billing.bills import BillRow

ChargeStatus = Literal["pending", "paid", "failed"]


@dataclass(frozen=True)
class ChargeResult:
    status: ChargeStatus
    # 金流的交易編號（寫入帳單的 `payment_ref`）；人工收款為 None
    ref: str | None = None


class BillingCollector(Protocol):
    name: str

    def charge(self, bill: BillRow) -> ChargeResult: ...

    def query(self, bill: BillRow) -> ChargeResult: ...


class ManualCollector:
    """人工收款：系統不扣款，一律 `pending`，等沖帳或人工登記。"""

    name = "manual"

    def charge(self, bill: BillRow) -> ChargeResult:
        return ChargeResult("pending")

    def query(self, bill: BillRow) -> ChargeResult:
        return ChargeResult("pending")


_CURRENT: list[BillingCollector] = [ManualCollector()]


def register(collector: BillingCollector) -> None:
    """換成另一個收款方式（再次登記時取代）。"""
    _CURRENT[:] = [collector]


def current() -> BillingCollector:
    return _CURRENT[0]
