"""統一訂單格式（細部設計 §5.3）：所有來源（檔案、API、推播、開放 API）最後都變成 `UnifiedOrder`。

- 版本號寫在模型上（`schema_version = 1`），日後只能加欄位、不能改。
- 金額：單據層級是新臺幣整數「元」（含稅），單價 `unit_price_cents` 是整數「分」，數量是
  `Decimal`。平台資料以 `parse_amount` 解析，不是整數元時拋 `RowError(amount_not_integer)`，
  不自行四捨五入。
- 時間：一律有時區；平台給的無時區時間視為 `Asia/Taipei`（`parse_platform_time`）。
- 狀態：轉接器把平台狀態轉成 `ORDER_STATUSES` 之一；轉不出來是 `unknown`（另存 `status_raw`）。
- `raw_digest`：排除 `source.observed_at`、`source.origin` 與 `raw_digest` 本身之後的正規化 JSON
  （鍵排序、`Decimal` 轉成最簡字串、時間轉成 UTC）的 sha256，用來判斷「內容是否有變」。
- 值域：金額與單價是非負的 `StrictInt`、數量大於 0 且放得進 `NUMERIC(18,4)`、至少一行、
  平台訂單編號 1–100 字；不合規時 `parse_order` 拋 `RowError(order_invalid)`（不會變成 500）。
- `money_digest`：`amounts` 與各行（貨號、數量、單價、折扣）的雜湊，判斷接單後金額有沒有變。
"""

import re
import unicodedata
import uuid
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    ValidationError,
    field_validator,
    model_validator,
)

from src.core.canonical import digest
from src.platform.fileimport.values import parse_number

TAIPEI = ZoneInfo("Asia/Taipei")

OrderStatus = Literal[
    "pending_payment",
    "awaiting_shipment",
    "shipped",
    "delivered",
    "completed",
    "cancelled",
    "return_requested",
    "unknown",
]
ORDER_STATUSES: tuple[str, ...] = (
    "pending_payment",
    "awaiting_shipment",
    "shipped",
    "delivered",
    "completed",
    "cancelled",
    "return_requested",
    "unknown",
)
# 狀態的先後（檔案來源的舊資料不能讓狀態倒退）；unknown 不參與比較
STATUS_RANK: dict[str, int] = {
    "pending_payment": 0,
    "awaiting_shipment": 1,
    "shipped": 2,
    "delivered": 3,
    "completed": 4,
    "return_requested": 5,
    "cancelled": 5,
    "unknown": -1,
}
# 狀態的白話名稱（輸出的 `status_label` 取自這裡）
STATUS_LABELS: dict[str, str] = {
    "pending_payment": "待付款",
    "awaiting_shipment": "待出貨",
    "shipped": "已出貨",
    "delivered": "已取貨",
    "completed": "已完成",
    "cancelled": "已取消",
    "return_requested": "申請退貨",
    "unknown": "無法辨識的平台狀態",
}
# 宅配送達：買方不必取貨，用「已送達」（超商與自取是「已取貨」，SP6 使用者決定）
HOME_DELIVERED_LABEL = "已送達"
PICKUP_KINDS = frozenset({"seller_cvs", "buyer_pickup"})


def is_pickup(unified: dict[str, Any] | None, carrier: str | None = None) -> bool:
    """這張訂單是不是買方取貨（超商或自取）：依訂單自己的出貨方式、物流業者與收件門市判斷；
    `carrier` 是託運單實際的物流業者（有給時一併判斷）。訂單狀態的用詞與託運單的服務種類
    （`logistics` 建立託運單時）共用這一條規則，同一條時間軸不會一邊「已取貨」一邊「已送達」。"""
    data = unified if isinstance(unified, dict) else {}
    fulfillment = data.get("fulfillment") or {}
    recipient = data.get("recipient") or {}
    carriers = (fulfillment.get("carrier") or "", carrier or "")
    return (
        fulfillment.get("kind") in PICKUP_KINDS
        or any(c.startswith("cvs_") for c in carriers)
        or bool(recipient.get("cvs"))
    )


def status_label(status: str, unified: dict[str, Any] | None) -> str:
    """訂單狀態的白話；送達時取貨的是「已取貨」，其他（宅配）是「已送達」。"""
    if status == "delivered" and not is_pickup(unified):
        return HOME_DELIVERED_LABEL
    return STATUS_LABELS.get(status, status)


Origin = Literal["file", "api", "push", "open_api"]
ORIGINS: tuple[str, ...] = ("file", "api", "push", "open_api")


# 金額上限（元或分）：遠大於任何真實訂單，擋掉溢位與明顯錯誤的資料
MONEY_MAX = 10**12
# 非負的整數金額；不接受 True、"360"、360.0 這類寬鬆轉換
Money = Annotated[StrictInt, Field(ge=0, le=MONEY_MAX)]
# 平台訂單編號的長度（與 channel_order.external_order_id 的 CHECK 相同）
EXTERNAL_ORDER_ID_MAX = 100
# 付款方式說明的長度（與子專案 2 訂單的 `payment_note` 相同）
PAYMENT_NOTE_MAX = 200
_DIGEST_RE = r"^([0-9a-f]{64})?$"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Source(_Model):
    # 本系統的通路帳號（哪一個賣場）；UUID，存成標準字串
    channel_account_id: str
    # 平台訂單編號（權威鍵，原樣保存，不改大小寫）
    external_order_id: str = Field(min_length=1, max_length=EXTERNAL_ORDER_ID_MAX)
    # 平台賣場編號；檔案沒有時用通路帳號登記的值
    external_shop_id: str | None = Field(default=None, max_length=100)
    origin: Origin
    # 這份資料的時間（平台的更新時間；檔案用上傳時間）
    observed_at: AwareDatetime

    @field_validator("channel_account_id")
    @classmethod
    def _uuid(cls, value: str) -> str:
        try:
            return str(uuid.UUID(value))
        except ValueError:
            raise ValueError("通路帳號識別碼不正確") from None


class Party(_Model):
    """買方（個資，細部設計 §5.17）。"""

    account_name: str | None = None
    name: str | None = None
    phone: str | None = None
    email: str | None = None


class CvsStore(_Model):
    brand: str
    store_id: str
    store_name: str | None = None


class Recipient(_Model):
    """收件人（個資）：地址或超商門市。"""

    name: str | None = None
    phone: str | None = None
    address: str | None = None
    cvs: CvsStore | None = None


# 物流業者代碼（統一格式；開放 API 的 `fulfillment.carrier` 也用這一份）
Carrier = Literal[
    "tcat",
    "hct",
    "cvs_711",
    "cvs_family",
    "cvs_hilife",
    "cvs_ok",
    "platform",
    "other",
]


class Fulfillment(_Model):
    kind: Literal["platform_logistics", "seller_home", "seller_cvs", "buyer_pickup"]
    carrier: Carrier | None = None
    # 平台物流同步時才有
    tracking_number: str | None = None
    # 取貨付款金額（元）
    cod_amount: Money | None = None


class Amounts(_Model):
    """全部是新臺幣整數「元」，含稅。"""

    # 商品小計
    items_total: Money
    # 賣家負擔的折扣
    seller_discount: Money = 0
    # 平台負擔的折扣（不影響賣家收入，只記錄）
    platform_discount: Money = 0
    # 買家付的運費
    shipping_fee_buyer: Money = 0
    # 買家應付總額
    order_total: Money


class Line(_Model):
    # 平台品項編號（沒有就用「訂單編號＋序號」）
    external_line_id: str = Field(min_length=1, max_length=100)
    # 賣家在平台填的貨號（比對商品的權威鍵，§5.7）；對不上時進待處理，不在這裡拒絕
    seller_sku: str | None = Field(default=None, max_length=200)
    # 平台商品／規格編號（只做參考與顯示，不用來比對）
    external_item_ref: str | None = Field(default=None, max_length=200)
    # 下單時的品名快照
    name: str = Field(min_length=1, max_length=500)
    # 大於 0，放得進子專案 2 的 NUMERIC(18,4)
    quantity: Decimal = Field(gt=0, max_digits=18, decimal_places=4)
    # 含稅單價，整數「分」
    unit_price_cents: Money
    # 這一行的折扣（元）
    line_discount: Money = 0


class InvoiceHint(_Model):
    """賣家自開發票時給子專案 4 的買方資料。"""

    buyer_tax_id: str | None = None
    carrier_type: str | None = None
    carrier_id: str | None = None
    npoban: str | None = None


class UnifiedOrder(_Model):
    schema_version: Literal[1] = 1
    source: Source
    status: OrderStatus
    # 平台原本的狀態值（unknown 時用來說明；其他狀態也可保留）
    status_raw: str | None = Field(default=None, max_length=200)
    placed_at: AwareDatetime
    paid_at: AwareDatetime | None = None
    # 付款方式說明（官網送來的 `payment.method_note`；存進子專案 2 訂單的 `payment_note`）。
    # 結構版本 1 之後加的欄位，沒有時是 None
    payment_note: str | None = Field(default=None, max_length=PAYMENT_NOTE_MAX)
    buyer: Party = Party()
    recipient: Recipient = Recipient()
    fulfillment: Fulfillment
    amounts: Amounts
    lines: list[Line] = Field(min_length=1)
    invoice_hint: InvoiceHint | None = None
    # 買家備註
    note: str | None = Field(default=None, max_length=2000)
    # 內容雜湊：驗證時一律由內容重新計算，外部傳入的值不採用（JSON 來回或被改過內容都一樣）；
    # 以 `model_copy` 改內容後要再呼叫 `with_digest`（`model_copy` 不會重新驗證）
    raw_digest: str = Field(default="", pattern=_DIGEST_RE)

    @model_validator(mode="after")
    def _fill_digest(self) -> "UnifiedOrder":
        self.raw_digest = raw_digest(self)
        return self


# --- 雜湊 ---------------------------------------------------------------------------------


def _plain(value: Any) -> Any:
    """正規化成 JSON 值：`Decimal` 轉成最簡字串（`2` 與 `2.0` 相同）、時間轉成 UTC ISO。"""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    if isinstance(value, Decimal):
        text = format(value.normalize(), "f")
        return "0" if text in ("-0", "0") else text
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    return value


def raw_digest(order: UnifiedOrder) -> str:
    """排除 `source.observed_at`、`source.origin`、`raw_digest` 後的正規化 JSON 的 sha256。"""
    data = order.model_dump(mode="python", exclude={"raw_digest": True})
    data["source"].pop("observed_at", None)
    data["source"].pop("origin", None)
    return digest(_plain(data))


def with_digest(order: UnifiedOrder) -> UnifiedOrder:
    """填好 `raw_digest` 的複本。"""
    return order.model_copy(update={"raw_digest": raw_digest(order)})


def money_digest(order: UnifiedOrder) -> str:
    """`amounts` 與各行 `seller_sku, quantity, unit_price_cents, line_discount` 的雜湊。"""
    data = {
        "amounts": order.amounts.model_dump(mode="python"),
        "lines": [
            {
                "seller_sku": line.seller_sku,
                "quantity": line.quantity,
                "unit_price_cents": line.unit_price_cents,
                "line_discount": line.line_discount,
            }
            for line in order.lines
        ],
    }
    return digest(_plain(data))


# --- 列層級的錯誤與解析 -------------------------------------------------------------------


@dataclass
class RowError(Exception):
    """檔案一列（或一筆訂單）的錯誤：列號、欄位與錯誤碼，`params` 給預檢畫面組句子。"""

    row_no: int
    field: str | None
    code: str
    params: dict[str, Any] = dc_field(default_factory=dict)

    def __post_init__(self) -> None:
        super().__init__(self.code)


ParsedOrder = UnifiedOrder | RowError


def validation_row_error(row_no: int, exc: ValidationError) -> RowError:
    """把 `UnifiedOrder` 的驗證錯誤轉成列層級的錯誤（`order_invalid`）：只帶欄位位置與錯誤種類，
    不帶輸入值（可能是個資）。轉接器與開放 API 一律經這裡，不讓驗證錯誤變成 500。"""
    first = exc.errors(include_input=False, include_url=False)[0]
    parts = list(first.get("loc", ()))
    if first.get("type") == "extra_forbidden" and parts:
        # 多出來的鍵名是對方送來的內容（可能含個資），只回到上一層的位置
        parts = parts[:-1]
    loc = ".".join(str(part) for part in parts) or None
    return RowError(row_no, loc, "order_invalid", {"type": first.get("type")})


def parse_order(data: Any, *, row_no: int) -> UnifiedOrder:
    """驗證並建立統一訂單；不合規時拋 `RowError(order_invalid)`。"""
    try:
        return UnifiedOrder.model_validate(data)
    except ValidationError as exc:
        raise validation_row_error(row_no, exc) from None


def parse_amount(s: str, *, row_no: int, field: str) -> int:
    """平台報表的金額（元）：`NT$1,234`、全形數字等以 `parse_number` 解析。

    不是數字拋 `RowError(amount_invalid)`；不是整數元拋 `RowError(amount_not_integer)`，
    不自行四捨五入。"""
    value = parse_number(s) if isinstance(s, str) else None
    if value is None:
        raise RowError(row_no, field, "amount_invalid", {"value": s})
    if value != value.to_integral_value():
        raise RowError(row_no, field, "amount_not_integer", {"value": s})
    return int(value)


_DATE_TIME = re.compile(
    r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?", re.ASCII
)


def parse_platform_time(s: str) -> datetime:
    """平台給的時間。帶時區（ISO 8601）照用；沒有時區視為 `Asia/Taipei`。

    接受 `2026-11-03 14:20`、`2026/11/3 14:20:05`、`2026-11-03T14:20:00+08:00` 等寫法；
    其他寫法拋 ValueError（訊息不帶輸入值）。"""
    text = unicodedata.normalize("NFKC", s).strip() if isinstance(s, str) else ""
    parsed: datetime | None = None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        match = _DATE_TIME.fullmatch(text)
        if match is not None:
            year, month, day, hour, minute, second = (int(g) if g else 0 for g in match.groups())
            try:
                parsed = datetime(year, month, day, hour, minute, second)
            except ValueError:
                parsed = None
    if parsed is None:
        raise ValueError("平台時間的格式無法辨識")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TAIPEI)
    return parsed
