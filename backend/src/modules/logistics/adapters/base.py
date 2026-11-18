"""物流轉接器的介面與登記處（細部設計 §5.10）。

- 每個物流服務一個轉接器，實作 `LogisticsAdapter`；能力以 `capabilities` 宣告（`CAPABILITIES`
  的子集），畫面與排程依能力決定要顯示什麼、要不要建單或查貨態。沒有某項能力時拋 RuntimeError。
- 轉接器沒有任何寫入資料庫的程式；託運單與貨態一律經命令管線（`consignments`）。
- `credential_kind`：憑證保管庫的種類（`ref` 是物流帳號 id，裁定 R-1）；沒有 API 憑證時 None。
- 黑貓、新竹第一版沒有 API：只有 `file_tracking`（單號以檔案、刷單號或手動帶回），不抓貨態、
  不爬網頁；畫面只給 `labels.TRACKING_URLS` 的官方查詢頁。
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar, Protocol, runtime_checkable

CAPABILITIES = frozenset(
    {"create", "print", "cvs_map", "status_push", "status_poll", "file_tracking"}
)


@dataclass(frozen=True)
class ConsignmentIn:
    """建立寄件單的內容（金額是新臺幣整數元）。"""

    merchant_trade_no: str
    service: str
    sub_type: str | None
    receiver_name: str
    receiver_phone: str
    receiver_address: str | None
    cvs_store_id: str | None
    goods_amount: int
    cod_amount: int | None
    goods_name: str
    sender: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ConsignmentCreated:
    provider_ref: str | None
    tracking_number: str | None
    cvs_payment_no: str | None


@dataclass(frozen=True)
class StatusEvent:
    """物流商的一筆貨態；`status` 是本系統的狀態（`entity.STATUSES` 之一），認不得的代碼為 None
    （照樣記錄，不改託運單狀態）。"""

    provider_ref: str | None
    provider_status_code: str
    status: str | None
    occurred_at: datetime
    message: str | None = None


@dataclass(frozen=True)
class LabelDoc:
    media_type: str
    body: bytes


@runtime_checkable
class LogisticsAdapter(Protocol):
    provider: ClassVar[str]
    capabilities: ClassVar[frozenset[str]]
    credential_kind: ClassVar[str | None]

    def create(self, account: Any, c: ConsignmentIn) -> ConsignmentCreated: ...

    def query(self, account: Any, merchant_trade_no: str) -> ConsignmentCreated | None: ...

    def print_labels(self, account: Any, consignments: Sequence[Any]) -> LabelDoc: ...

    def poll_status(self, account: Any, consignments: Sequence[Any]) -> list[StatusEvent]: ...


def _unsupported(adapter: Any, cap: str) -> RuntimeError:
    return RuntimeError(f"物流轉接器 {adapter.provider} 沒有能力 {cap}")


# 寄送方式（與 `entity.SERVICES` 相同；這裡不 import entity，避免轉接器依賴資料列）
ALL_SERVICES: tuple[str, ...] = ("home", "cvs_c2c", "cvs_b2c")


class BaseLogisticsAdapter:
    """共同預設：沒有實作的方法一律拋 RuntimeError（能力不足）。

    `services`：這個物流服務可以開的寄送方式（物流帳號設定畫面的選項）；`credential_hints`：
    憑證欄位的說明（到物流商後台哪裡找，產品文字）；`account_creatable`：能不能建立物流帳號。"""

    provider: ClassVar[str]
    capabilities: ClassVar[frozenset[str]] = frozenset()
    credential_kind: ClassVar[str | None] = None
    services: ClassVar[tuple[str, ...]] = ALL_SERVICES
    credential_hints: ClassVar[dict[str, str]] = {}
    # 能不能建立這個物流服務的物流帳號（平台物流與自行輸入單號不需要帳號）
    account_creatable: ClassVar[bool] = True

    def create(self, account: Any, c: ConsignmentIn) -> ConsignmentCreated:
        raise _unsupported(self, "create")

    def query(self, account: Any, merchant_trade_no: str) -> ConsignmentCreated | None:
        raise _unsupported(self, "create")

    def print_labels(self, account: Any, consignments: Sequence[Any]) -> LabelDoc:
        raise _unsupported(self, "print")

    def poll_status(self, account: Any, consignments: Sequence[Any]) -> list[StatusEvent]:
        raise _unsupported(self, "status_poll")


_ADAPTERS: dict[str, LogisticsAdapter] = {}


def register_logistics_adapter(adapter: LogisticsAdapter) -> None:
    """登記轉接器（同一個 provider 重複登記時取代）；能力必須是 `CAPABILITIES` 的子集。"""
    unknown = set(adapter.capabilities) - CAPABILITIES
    if unknown:
        raise ValueError(f"物流轉接器 {adapter.provider} 宣告了不認得的能力：{sorted(unknown)}")
    _ADAPTERS[adapter.provider] = adapter


def unregister_logistics_adapter(provider: str) -> None:
    """移除登記（測試用）。"""
    _ADAPTERS.pop(provider, None)


def find_logistics_adapter(provider: str) -> LogisticsAdapter | None:
    return _ADAPTERS.get(provider)


def all_logistics_adapters() -> list[LogisticsAdapter]:
    return list(_ADAPTERS.values())


def get_logistics_adapter(provider: str) -> LogisticsAdapter:
    adapter = _ADAPTERS.get(provider)
    if adapter is None:
        raise RuntimeError(f"沒有登記物流轉接器 {provider}")
    return adapter


def has_capability(adapter: LogisticsAdapter | None, cap: str) -> bool:
    return adapter is not None and cap in adapter.capabilities
