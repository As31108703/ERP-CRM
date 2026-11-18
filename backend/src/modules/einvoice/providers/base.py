"""加值中心轉接器的介面（細部設計 §5.2）。

核心流程只認識這裡的內部資料結構，欄位語意對齊 MIG 4.1（課稅別 `1` 應稅、`2` 零稅率、`3` 免稅、
`9` 混合；載具類別 `3J0002` 手機條碼、`CQ0001` 自然人憑證；零稅率原因 71–79；通關註記
1 非經海關出口、2 經海關出口）。各轉接器（`SimulatedProvider`、`EcpayProvider`）負責轉成自己的
API 格式。

- 我方送給加值中心的唯一鍵由發票紀錄的 id 換算（`relate_number`，綠界的 RelateNumber，
  `issuing.relate_number`），加值中心以它擋重複。
- 金額是整數「元」；明細單價 `unit_price` 是元（`Decimal`，兩位小數），由呼叫端從子專案 2 的
  整數「分」換算。
- 錯誤一律拋 `ProviderError`，由轉接器分成四類：`retryable`（網路、逾時、5xx）、`rejected`
  （資料錯誤，需要人修正）、`ambiguous`（送出後沒收到回應，不知道有沒有成功：一律先以
  `query` 查詢）、`unsupported`（這家加值中心不支援）。`message` 是白話且已遮蔽金鑰與載具號碼。
- 開立結果與查詢結果的 `api` 是轉接器用了哪一支 API 開立（例如綠界的 `b2c`、`b2b_storage`；
  只有一支 API 的轉接器為 None），發票記在 `einvoice.issue_api`。之後作廢、折讓與查詢這張發票時
  以 `issued_via` 帶回這個值，轉接器依它選端點，不依當下的設定判斷（Task 13，T5／T6 RM-3）；
  `issued_via` 為 None（還沒開出、或舊資料）時轉接器照自己的預設規則選。
"""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Protocol

from pydantic import SecretStr

InvoiceKind = Literal["b2c", "b2b"]
ErrorKind = Literal["retryable", "rejected", "ambiguous", "unsupported"]


@dataclass(frozen=True)
class IssueLine:
    seq: int
    description: str
    qty: Decimal
    unit: str
    unit_price: Decimal
    amount: int
    tax_type: Literal["1", "2", "3"]
    remark: str | None = None


@dataclass(frozen=True)
class IssueRequest:
    relate_number: str
    kind: InvoiceKind
    buyer_tax_id: str | None
    buyer_name: str | None
    buyer_email: str | None
    buyer_address: str | None
    carrier_type: str | None
    # 載具號碼（個資）：只在送出時解開，repr 不顯示原文
    carrier_id: SecretStr | None
    donate_npoban: str | None
    print_mark: bool
    tax_type: str
    zero_tax_reason: str | None
    customs_clearance_mark: str | None
    sales_amount: int
    zero_tax_sales_amount: int
    free_tax_sales_amount: int
    tax_amount: int
    total_amount: int
    lines: list[IssueLine]
    remark: str | None = None


@dataclass(frozen=True)
class IssueResult:
    number: str
    random_number: str
    issued_at: datetime
    provider_ref: str | None = None
    api: str | None = None


@dataclass(frozen=True)
class VoidRequest:
    """作廢（`void`）與註銷（`cancel_for_reissue`）共用。"""

    relate_number: str
    kind: InvoiceKind
    number: str
    issued_on: date
    reason: str
    issued_via: str | None = None


@dataclass(frozen=True)
class AllowanceRequest:
    allowance_number: str
    kind: InvoiceKind
    invoice_number: str
    invoice_issued_on: date
    buyer_tax_id: str | None
    buyer_name: str | None
    buyer_email: str | None
    lines: list[IssueLine]
    amount: int
    tax_amount: int
    issued_via: str | None = None


@dataclass(frozen=True)
class AllowanceResult:
    provider_allowance_no: str | None
    # 加值中心沒有回傳折讓時間時為 None：呼叫端以折讓單號查詢補上（Task 5）
    issued_at: datetime | None


@dataclass(frozen=True)
class VoidAllowanceRequest:
    kind: InvoiceKind
    invoice_number: str
    allowance_number: str
    provider_allowance_no: str | None
    reason: str
    issued_via: str | None = None


@dataclass(frozen=True)
class ProviderRef:
    """查詢的對象：發票以 `relate_number` 查；`allowance_number` 有值時查那張折讓。
    綠界的折讓只能以它自己產生的折讓單號查詢，所以另帶 `provider_allowance_no`（Task 4）。"""

    relate_number: str
    kind: InvoiceKind
    number: str | None
    issued_on: date | None
    allowance_number: str | None = None
    provider_allowance_no: str | None = None
    issued_via: str | None = None


@dataclass(frozen=True)
class ProviderStatus:
    found: bool
    number: str | None = None
    random_number: str | None = None
    issued_at: datetime | None = None
    # 加值中心已上傳大平台（存證完成）
    uploaded: bool = False
    voided: bool = False
    api: str | None = None


@dataclass(frozen=True)
class TrackRange:
    period: str
    track: str
    start_no: int
    end_no: int
    invoice_type: str = "07"
    status: str | None = None
    used_count: int = 0


@dataclass(frozen=True)
class ProviderAck:
    provider_ref: str | None = None


@dataclass(frozen=True)
class Capabilities:
    exchange_mode: bool
    cancel_for_reissue: bool
    vendor_member_carrier: bool
    verify_mobile_barcode: bool
    verify_love_code: bool


class ProviderUnavailable(RuntimeError):  # noqa: N818
    """這家公司目前沒有可用的加值中心：沒有電子發票設定或沒有填特店編號（設定問題，不是程式
    錯誤；週期工作遇到它不必重試，T13 RR-M3）。是 RuntimeError 的子類別，既有的呼叫端不受影響。"""


class ProviderError(Exception):
    """加值中心的錯誤。`message` 是給人看的白話（已遮蔽金鑰與載具號碼）。"""

    def __init__(self, kind: ErrorKind, code: str, message: str) -> None:
        super().__init__(message)
        self.kind: ErrorKind = kind
        self.code = code
        self.message = message

    def __repr__(self) -> str:
        return f"ProviderError(kind={self.kind!r}, code={self.code!r})"


class EInvoiceProvider(Protocol):
    code: str  # "ecpay"、"simulated"

    def issue(self, req: IssueRequest) -> IssueResult: ...

    def void(self, req: VoidRequest) -> ProviderAck: ...

    def cancel_for_reissue(self, req: VoidRequest) -> ProviderAck: ...

    def allowance(self, req: AllowanceRequest) -> AllowanceResult: ...

    def void_allowance(self, req: VoidAllowanceRequest) -> ProviderAck: ...

    def query(self, ref: ProviderRef) -> ProviderStatus: ...

    def list_tracks(self, period: str) -> list[TrackRange]: ...

    def add_track(self, rng: TrackRange) -> ProviderAck: ...

    # None：這家加值中心不支援驗證
    def verify_mobile_barcode(self, code: str) -> bool | None: ...

    def verify_love_code(self, code: str) -> bool | None: ...

    def capabilities(self) -> Capabilities: ...
