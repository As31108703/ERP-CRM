"""開放 API 的請求與回應模型（子專案 5 §5.11）。說明文字會出現在 OpenAPI 文件。

- 請求模型一律 `extra="forbid"`：多出來的欄位 422 `payload_invalid`。
- 金額：品項單價 `unit_price_cents` 是整數「分」，其他金額是新臺幣整數「元」（含稅）；只接受
  JSON 整數，不接受字串或浮點數。
- 數量 `quantity`：整數或十進位字串（最多 4 位小數，與子專案 2 的 `parse_qty` 同一套規則），
  JSON 浮點數 422 `quantity_invalid`。
- `parse_order_in(body)`：驗證並建立 `OpenOrderIn`；驗證錯誤轉成 `Problem`，只帶欄位位置與
  錯誤種類，不帶送來的值（可能是個資）。
"""

from datetime import date, datetime
from typing import Any, Literal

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
from pydantic_core import PydanticCustomError

from src.core.problem import Problem
from src.modules.channels.unified import MONEY_MAX, PAYMENT_NOTE_MAX, Carrier
from src.modules.erp.common.qty import parse_qty
from src.modules.erp.sales.orders import CARRIER_TYPES, parse_carrier_type

# 單價與金額：非負整數（元或分），不接受 True、"360"、360.0
Money = StrictInt
# 可見 ASCII，但不含 `#`（0x23）、`/`（0x2f）、`?`（0x3f）：編號會放進網址路徑
# （`/orders/{external_order_id}`），這三個字元會被當成路徑分隔、查詢字串或錨點
EXTERNAL_ORDER_ID_PATTERN = r"^[\x21\x22\x24-\x2e\x30-\x3e\x40-\x7e]{1,64}$"
LINES_MAX = 200
NOTE_MAX = 500
TEXT_MAX = 200
UNPAID_MESSAGE = "請在收款後再送單；貨到付款請用 cod"
# 驗證錯誤的種類就是錯誤碼（不帶送來的值）
_CODED_ERRORS = frozenset(
    {"payment_unpaid", "quantity_invalid", "carrier_type_invalid", "payload_invalid"}
)


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PaymentIn(_In):
    """付款資訊。第一版只接受已收款（`paid`）與貨到付款（`cod`）；還沒收款的訂單請在收款後再送。"""

    status: Literal["paid", "cod"] = Field(
        description="paid：已收款；cod：貨到付款或超商取貨付款（送 unpaid 回 422 payment_unpaid）"
    )
    paid_at: AwareDatetime | None = Field(
        default=None, description="收款時間（帶時區）；paid 沒填時以下單時間記錄"
    )
    method_note: str | None = Field(
        default=None,
        max_length=PAYMENT_NOTE_MAX,
        description="付款方式說明，例如「信用卡」「LINE Pay」；會記在銷售訂單上",
    )

    @field_validator("status", mode="before")
    @classmethod
    def _unpaid(cls, value: object) -> object:
        if value == "unpaid":
            raise PydanticCustomError("payment_unpaid", UNPAID_MESSAGE)
        return value


class BuyerIn(_In):
    """買方（個資）：只用於本系統的訂單與發票，不會出現在 webhook。"""

    name: str | None = Field(default=None, max_length=TEXT_MAX, description="買方姓名")
    phone: str | None = Field(default=None, max_length=TEXT_MAX, description="買方電話")
    email: str | None = Field(default=None, max_length=TEXT_MAX, description="買方 Email")


class CvsIn(_In):
    """超商門市（超商取貨時必填）。"""

    brand: str = Field(min_length=1, max_length=50, description="超商品牌，例如 7-11、全家")
    store_id: str = Field(min_length=1, max_length=50, description="門市代號")
    store_name: str | None = Field(default=None, max_length=TEXT_MAX, description="門市名稱")


class RecipientIn(_In):
    """收件人（個資）。宅配與自取填 `address`；
    超商取貨（`fulfillment.kind = seller_cvs`）填 `cvs`。"""

    name: str = Field(min_length=1, max_length=TEXT_MAX, description="收件人姓名")
    phone: str = Field(min_length=1, max_length=TEXT_MAX, description="收件人電話")
    address: str | None = Field(default=None, max_length=TEXT_MAX, description="收件地址")
    cvs: CvsIn | None = Field(default=None, description="超商門市")


class FulfillmentIn(_In):
    """配送方式。"""

    kind: Literal["seller_home", "seller_cvs", "buyer_pickup"] = Field(
        description="seller_home：宅配；seller_cvs：超商取貨；buyer_pickup：買家自取"
    )
    carrier: Carrier | None = Field(
        default=None, description="指定的物流業者代碼（例如 tcat、cvs_711）；不指定由店家決定"
    )


class LineIn(_In):
    """一個品項。商品以本系統的商品編號指定（GET /products 可以查）。"""

    code: str = Field(min_length=1, max_length=TEXT_MAX, description="本系統的商品編號")
    name: str | None = Field(
        default=None, max_length=500, description="下單時的品名；沒填時用商品編號"
    )
    quantity: str | int = Field(
        description='數量：整數或十進位字串（例如 2 或 "1.5"），最多 4 位小數；不要用 JSON 浮點數'
    )
    unit_price_cents: Money = Field(ge=0, le=MONEY_MAX, description="含稅單價，整數「分」")
    line_discount: Money = Field(default=0, ge=0, le=MONEY_MAX, description="這一行的折扣（元）")

    @field_validator("quantity", mode="before")
    @classmethod
    def _quantity(cls, value: object) -> object:
        try:
            parse_qty(value, allow_fraction=True, field="quantity")
        except Problem as exc:
            raise PydanticCustomError("quantity_invalid", exc.message) from None
        return value


class AmountsIn(_In):
    """訂單金額（新臺幣整數元，含稅）：品項小計＋買家付的運費−賣家折扣＝訂單總額。"""

    items_total: Money = Field(ge=0, le=MONEY_MAX, description="品項小計（已扣各行折扣）")
    seller_discount: Money = Field(default=0, ge=0, le=MONEY_MAX, description="整張訂單的折扣")
    shipping_fee_buyer: Money = Field(
        default=0, ge=0, le=MONEY_MAX, description="買家付的運費（運費填在這裡，不要當成品項）"
    )
    order_total: Money = Field(ge=0, le=MONEY_MAX, description="買家應付總額")


class InvoiceHintIn(_In):
    """開發票用的買方資料（都可以不填）：公司買家填統編；個人買家可填載具或愛心碼。"""

    buyer_tax_id: str | None = Field(default=None, description="買方統一編號（8 碼）")
    carrier_type: str | None = Field(
        default=None,
        description="載具類型：3J0002 手機條碼、CQ0001 自然人憑證、vendor 會員載具",
        json_schema_extra={"enum": [*CARRIER_TYPES, None]},
    )
    carrier_id: str | None = Field(default=None, description="載具號碼")
    npoban: str | None = Field(default=None, description="捐贈碼（愛心碼）")

    @field_validator("carrier_type", mode="before")
    @classmethod
    def _carrier_type(cls, value: object) -> object:
        # 與子專案 2 的訂單同一套規則與錯誤（裁定 R-34）
        try:
            parse_carrier_type(value)
        except Problem as exc:
            raise PydanticCustomError(exc.code, exc.message) from None
        return value


class OpenOrderIn(_In):
    """建立訂單（POST /orders）。`external_order_id` 是官網自己的訂單編號，是這張訂單的權威鍵：
    同一編號、同一內容重送回 200 與既有訂單；同一編號、不同內容回 409 order_conflict。"""

    external_order_id: str = Field(
        pattern=EXTERNAL_ORDER_ID_PATTERN,
        description="官網的訂單編號：1–64 個可見 ASCII 字元（大小寫有分別），不能含 / ? #",
    )
    placed_at: AwareDatetime = Field(description="下單時間（帶時區）")
    payment: PaymentIn
    buyer: BuyerIn = Field(default_factory=BuyerIn)
    recipient: RecipientIn
    fulfillment: FulfillmentIn
    lines: list[LineIn] = Field(min_length=1, max_length=LINES_MAX, description="1–200 個品項")
    amounts: AmountsIn
    invoice_hint: InvoiceHintIn | None = None
    note: str | None = Field(default=None, max_length=NOTE_MAX, description="買家備註")

    @model_validator(mode="after")
    def _destination(self) -> "OpenOrderIn":
        if self.fulfillment.kind == "seller_cvs":
            if self.recipient.cvs is None:
                raise PydanticCustomError("payload_invalid", "超商取貨的訂單請填 recipient.cvs")
        elif not (self.recipient.address or "").strip():
            raise PydanticCustomError("payload_invalid", "宅配與自取的訂單請填 recipient.address")
        return self


class CancelIn(_In):
    """取消訂單（POST /orders/{external_order_id}/cancel），只能在出貨前取消。"""

    reason: str | None = Field(
        default=None, max_length=TEXT_MAX, description="取消原因；沒填時記為「官網取消訂單」"
    )


# --- 回應 ---------------------------------------------------------------------------------


class ShortageOut(BaseModel):
    """缺貨的商品：`shortfall` 是不足的數量（十進位字串）。"""

    code: str | None
    shortfall: str | None


class ShipmentOut(BaseModel):
    """一張出貨單。"""

    carrier: str | None = Field(description="物流業者")
    tracking_number: str | None = Field(description="物流單號")
    cvs_payment_no: str | None = Field(description="超商寄件編號")
    status: Literal["shipped", "voided"] = Field(description="shipped：已出貨；voided：已作廢")
    shipped_on: date = Field(description="出貨日期")


class InvoiceOut(BaseModel):
    """這張訂單最近的一張發票。"""

    number: str | None = Field(description="發票號碼（還沒開立時是 null）")
    issued_on: date | None = Field(description="開立日期")
    status: str = Field(description="發票狀態，例如 issued、voided")


class OrderOut(BaseModel):
    """訂單（不含收件人與買方資料）。`version` 每次對外狀態改變（接單、取消、出貨、發票）加 1，
    與 webhook 內容的 `data.order.version` 相同，可用來丟棄較舊的通知。"""

    external_order_id: str
    status: str = Field(description="awaiting_shipment、shipped、cancelled 等")
    status_label: str = Field(description="狀態的白話，例如「待出貨」「缺貨待補」")
    version: int
    backorder: bool = Field(description="接單時庫存不足（照收，等補貨後出貨）")
    shortages: list[ShortageOut]
    placed_at: datetime | None
    created_at: datetime
    updated_at: datetime
    shipments: list[ShipmentOut]
    invoice: InvoiceOut | None


class OrderPage(BaseModel):
    """訂單清單（依更新時間由舊到新）；`next_cursor` 為 null 表示沒有下一頁。"""

    items: list[OrderOut]
    next_cursor: str | None


class ProductOut(BaseModel):
    """一項啟用中的商品。"""

    code: str = Field(description="商品編號（建立訂單時的 lines[].code）")
    name: str
    unit: str = Field(description="庫存單位")
    unit_price_cents: int = Field(description="含稅售價，整數「分」")
    tax_type: str = Field(description="課稅別")


class ProductPage(BaseModel):
    items: list[ProductOut]
    next_cursor: str | None


class InventoryOut(BaseModel):
    """可賣量：現有庫存扣掉已承諾給訂單的數量（十進位字串）。"""

    code: str
    available: str
    warehouse_code: str | None = Field(description="指定倉庫時的倉庫代號；null 是所有倉庫合計")


class InventoryPage(BaseModel):
    items: list[InventoryOut]
    next_cursor: str | None


class EventOut(BaseModel):
    """一個通知事件，內容與 webhook 送出的本文相同。"""

    id: str
    type: str
    created_at: datetime
    data: dict[str, Any]


class EventPage(BaseModel):
    """最近 30 天的通知事件（依事件 id 由舊到新）。"""

    items: list[EventOut]
    next_cursor: str | None


class CvsMapSessionOut(BaseModel):
    """超商選店連結（30 分鐘內有效、只能用一次）。"""

    url: str = Field(description="把消費者導到這個網址選門市")
    expires_at: datetime


class ErrorCodeOut(BaseModel):
    code: str
    status: int
    title: str
    fix: str


# --- 驗證 ---------------------------------------------------------------------------------


def _field(error: Any) -> str | None:
    parts = list(error.get("loc", ()))
    if error.get("type") == "extra_forbidden" and parts:
        # 多出來的鍵名是對方送來的內容，只回到上一層的位置
        parts = parts[:-1]
    return ".".join(str(p) for p in parts) or None


def validation_problem(exc: ValidationError) -> Problem:
    """第一個驗證錯誤轉成 `Problem`：自訂的錯誤種類（`payment_unpaid`、`quantity_invalid`、
    `carrier_type_invalid`、`payload_invalid`）就是錯誤碼與訊息；其他一律 `payload_invalid`。
    `detail` 只有欄位位置（與錯誤種類），不帶送來的值。"""
    first = exc.errors(include_input=False, include_url=False, include_context=False)[0]
    kind = str(first.get("type"))
    field = _field(first)
    if kind in _CODED_ERRORS:
        return Problem(422, kind, str(first.get("msg")), detail={"field": field})
    return Problem(
        422, "payload_invalid", "請求內容格式不正確", detail={"field": field, "type": kind}
    )


def parse_order_in(body: dict[str, Any]) -> OpenOrderIn:
    try:
        return OpenOrderIn.model_validate(body)
    except ValidationError as exc:
        raise validation_problem(exc) from None


def parse_cancel_in(body: dict[str, Any]) -> CancelIn:
    try:
        return CancelIn.model_validate(body)
    except ValidationError as exc:
        raise validation_problem(exc) from None
