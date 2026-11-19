"""通路轉接器的介面與登記處（細部設計 §5.4）。

- 每個通路一個轉接器，實作 `ChannelAdapter`；能力以 `capabilities` 宣告，畫面與排程依能力決定
  要顯示什麼、要不要抓。沒有某項能力時以 `require_capability` 擋下（RuntimeError）。
- 轉接器沒有任何寫入資料庫的程式；寫入一律經進件流程的命令管線。
- 轉接器沒有平台名稱（裁定 R-9）：通路種類的名稱用子專案 2 的 `kind_label`，句子裡的平台名稱
  用 `einvoice.platforms.platform_name`；只有 `FileKind.label`（例如「蝦皮訂單報表」）是轉接器
  自己的報表名稱。
- 檔案報表（Task 7）：`file_kinds()` 宣告報表、`detect(表頭, 檔名)` 以「必要欄名全部出現」判斷、
  `fields(file_kind)` 是這份報表給檔案匯入框架的欄位定義（`FieldDef.label` 就是平台欄名，框架的
  表頭完全相符就自動對上；使用者改過的欄位位置存在 `imp_format`）、`parse_orders(rows, account,
  observed_at=上傳時間)` 把 `(列號, 欄位鍵 → 原值)` 的列轉成統一訂單或 `RowError`。
- `BaseAdapter` 給轉接器繼承：沒有宣告的方法一律拋 RuntimeError（能力不足）。
"""

from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar, Literal, Protocol, runtime_checkable

from src.modules.channels.unified import ParsedOrder, UnifiedOrder
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.modules.erp.sales.channels import KINDS
from src.platform.fileimport.kinds import FieldDef
from src.platform.integrations.inbound import VerifiedInbound

CAPABILITIES = frozenset(
    {
        "file_orders",
        "file_settlement",
        "api_orders",
        "push_orders",
        "api_tracking",
        "api_settlement",
        "api_ship",
        "api_stock",
        "open_api",
    }
)

# 檔案的一列：(列號, 欄位鍵 → 原值)
Row = tuple[int, dict[str, str]]
# 撥款報表的解析結果（Task 14 定義格式）
ParsedSettlement = Any


@dataclass(frozen=True)
class FileKind:
    kind: Literal["orders", "settlement"]
    adapter_kind: str
    # 檔案匯入框架的匯入種類
    import_kind: str
    # 報表名稱（例如「蝦皮訂單報表」）
    label: str


@dataclass(frozen=True)
class Page[T]:
    items: list[T]
    next_cursor: str | None = None


@dataclass(frozen=True)
class InboundRequest:
    """進站推播的原始請求（驗章前）。"""

    route_token: str
    headers: dict[str, str]
    body: bytes = b""


@dataclass(frozen=True)
class TrackingInfo:
    carrier: str
    tracking_number: str
    extra: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class ChannelAdapter(Protocol):
    # 與子專案 2 通路帳號的 kind 相同
    kind: ClassVar[str]
    capabilities: ClassVar[frozenset[str]]
    # 憑證保管庫的種類；沒有 API 憑證時為 None
    credential_kind: ClassVar[str | None]
    # 貨號對不上時告訴使用者去平台哪裡改
    sku_fix_hint: ClassVar[str]
    # 呼叫平台 API 的速率上限（每秒）
    rate_per_second: ClassVar[float]

    def file_kinds(self) -> list[FileKind]: ...

    def detect(self, header: Sequence[str], filename: str) -> FileKind | None: ...

    def fields(self, file_kind: FileKind) -> tuple[FieldDef, ...]: ...

    def parse_orders(
        self, rows: Iterable[Row], account: ChannelAccountRow, *, observed_at: datetime
    ) -> Iterator[ParsedOrder]: ...

    def parse_settlement(
        self, rows: Iterable[Row], account: ChannelAccountRow
    ) -> Iterator[ParsedSettlement]: ...

    # API 抓單（`api_orders`）：`since` 之後**在平台上有更新**的訂單，依 `cursor` 分頁。回傳的
    # 統一訂單 `source.origin` 是 `api`，`source.observed_at` 必須是平台上這張訂單的更新時間
    # （不是抓取的時間）：進件以它判斷新舊（較舊的資料不覆蓋較新的），時間窗也以它為準。
    def fetch_orders(
        self, account: ChannelAccountRow, since: datetime, cursor: str | None
    ) -> Page[UnifiedOrder]: ...

    def fetch_order(self, account: ChannelAccountRow, external_order_id: str) -> UnifiedOrder: ...

    def verify_push(self, request: InboundRequest) -> VerifiedInbound: ...

    def fetch_settlement(
        self, account: ChannelAccountRow, external_order_id: str
    ) -> ParsedSettlement: ...

    def arrange_shipment(
        self, account: ChannelAccountRow, external_order_id: str
    ) -> TrackingInfo: ...


class AuthFailed(Exception):
    """平台拒絕這個帳號的憑證或授權（例如 401、授權被撤銷）。訊息不帶任何回應內容；抓單排程把
    連線狀態改成 `disconnected`，直到使用者恢復同步。"""


def _unsupported(adapter: Any, cap: str) -> RuntimeError:
    return RuntimeError(f"通路轉接器 {adapter.kind} 沒有能力 {cap}")


class BaseAdapter:
    """轉接器的共同預設：沒有實作的方法一律拋 RuntimeError。"""

    kind: ClassVar[str]
    capabilities: ClassVar[frozenset[str]] = frozenset()
    credential_kind: ClassVar[str | None] = None
    sku_fix_hint: ClassVar[str] = ""
    rate_per_second: ClassVar[float] = 1.0

    def file_kinds(self) -> list[FileKind]:
        return []

    def detect(self, header: Sequence[str], filename: str) -> FileKind | None:
        return None

    def fields(self, file_kind: FileKind) -> tuple[FieldDef, ...]:
        return ()

    def parse_orders(
        self, rows: Iterable[Row], account: ChannelAccountRow, *, observed_at: datetime
    ) -> Iterator[ParsedOrder]:
        raise _unsupported(self, "file_orders")

    def parse_settlement(
        self, rows: Iterable[Row], account: ChannelAccountRow
    ) -> Iterator[ParsedSettlement]:
        raise _unsupported(self, "file_settlement")

    def fetch_orders(
        self, account: ChannelAccountRow, since: datetime, cursor: str | None
    ) -> Page[UnifiedOrder]:
        raise _unsupported(self, "api_orders")

    def fetch_order(self, account: ChannelAccountRow, external_order_id: str) -> UnifiedOrder:
        raise _unsupported(self, "api_orders")

    def verify_push(self, request: InboundRequest) -> VerifiedInbound:
        raise _unsupported(self, "push_orders")

    def fetch_settlement(
        self, account: ChannelAccountRow, external_order_id: str
    ) -> ParsedSettlement:
        raise _unsupported(self, "api_settlement")

    def arrange_shipment(self, account: ChannelAccountRow, external_order_id: str) -> TrackingInfo:
        raise _unsupported(self, "api_ship")


# --- 登記處 -------------------------------------------------------------------------------

# kind → 轉接器；同一個 kind 重複登記時取代原本的
_ADAPTERS: dict[str, ChannelAdapter] = {}


def register_adapter(a: ChannelAdapter) -> None:
    """登記轉接器。kind 必須是子專案 2 的通路種類，能力必須是 `CAPABILITIES` 之一。"""
    if a.kind not in KINDS:
        raise ValueError(f"通路轉接器的種類 {a.kind} 不是通路帳號的種類")
    unknown = set(a.capabilities) - CAPABILITIES
    if unknown:
        raise ValueError(f"通路轉接器 {a.kind} 宣告了不認得的能力：{'、'.join(sorted(unknown))}")
    _ADAPTERS[a.kind] = a


def unregister_adapter(kind: str) -> ChannelAdapter | None:
    """移除登記並回傳原本的轉接器（測試用）。"""
    return _ADAPTERS.pop(kind, None)


def find_adapter(kind: str) -> ChannelAdapter | None:
    """這個通路種類的轉接器；還沒有轉接器時為 None。"""
    return _ADAPTERS.get(kind)


def get_adapter(kind: str) -> ChannelAdapter:
    """這個通路種類的轉接器；沒有登記時拋 RuntimeError。"""
    adapter = _ADAPTERS.get(kind)
    if adapter is None:
        raise RuntimeError(f"通路種類 {kind} 沒有轉接器")
    return adapter


def all_adapters() -> list[ChannelAdapter]:
    """所有轉接器，依子專案 2 通路種類的順序。"""
    return [_ADAPTERS[k] for k in KINDS if k in _ADAPTERS]


def has_capability(a: ChannelAdapter | None, cap: str) -> bool:
    return a is not None and cap in a.capabilities


def require_capability(a: ChannelAdapter, cap: str) -> None:
    """轉接器沒有這項能力時拋 RuntimeError（程式錯誤：畫面與排程應先依能力過濾）。"""
    if cap not in CAPABILITIES:
        raise RuntimeError(f"不認得的能力：{cap}")
    if cap not in a.capabilities:
        raise _unsupported(a, cap)
