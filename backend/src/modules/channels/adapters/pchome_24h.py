"""PChome 24h 轉接器：24h 廠商後台下載的訂單報表（細部設計 §5.2、§5.4）。

能力 `file_orders`、`file_settlement`（撥款報表 `SETTLEMENT`，Task 14）；
廠商 API（developers.pchome.tw）
要等客戶的「廠商 API 串接申請」核准，先登記憑證種類 `pchome_24h_api`（Vendor ID、Encrypt Key、
Encrypt IV）。發票由 PChome 開給消費者（子專案 4 `channel_modes`：`platform_supplier` →
`platform`）。平台名稱不在轉接器上（裁定 R-9）。

**開工查證（2026-11-19）**：
- 查詢來源：細部設計 §11（developers.pchome.tw 的分類：轉單廠商、寄倉廠商；商品的 ShipType 區分
  寄倉與轉單）與網路搜尋。
- 結果：公開資料**沒有**廠商後台訂單報表的欄名與狀態值，repo 內也沒有去識別化樣本。全部欄名與
  狀態值以計畫的暫定值實作並標「待樣本校正」，取得樣本後只改本模組的常數並重跑
  `uv run python -m tests.erp.channels.fixture_builder pchome_24h`。

**報表規格**：一列是一張訂單的一個商品（`flat_report`）。「商品ID」是 PChome 的商品編號（只做
參考），「廠商料號」是廠商填的貨號（比對商品）。配送方式：含「寄倉」→ PChome 出貨
（`platform_logistics`、`carrier = "platform"`）；其他是轉單由廠商出貨：超商 → `seller_cvs`
（品牌對得上時 `cvs_*`），其他 → `seller_home`。報表沒有賣場編號欄，`external_shop_id` 取通路
帳號登記的值。
"""

import unicodedata
from typing import ClassVar

from src.modules.channels.adapters.base import FileKind, register_adapter
from src.modules.channels.adapters.cvs import cvs_carrier, is_cvs
from src.modules.channels.adapters.flat_report import FlatReport, FlatReportAdapter
from src.modules.channels.adapters.settlement_report import SettlementReport

KIND = "pchome_24h"
ORDERS_IMPORT_KIND = "channel_orders_pchome_24h"
ORDERS_LABEL = "PChome 24h 廠商訂單報表"

# 欄位鍵 → 報表欄名。全部待樣本校正。
ORDER_COLUMNS: dict[str, str] = {
    "order_id": "訂單編號",
    "status": "訂單狀態",
    "item_ref": "商品ID",  # PChome 的商品編號，只做參考
    "sku": "廠商料號",
    "product_name": "商品名稱",
    "spec": "規格",
    "quantity": "數量",
    "unit_price": "單價",
    "shipping_fee": "運費",
    "order_total": "訂單金額",
    "shipping_method": "配送方式",
    "tracking_number": "物流單號",
    "placed_at": "訂購日期",
    "recipient_name": "收件人",
    "phone": "電話",
    "address": "地址",
    "store_name": "取貨門市",
}
# 「商品ID」與「廠商料號」是 PChome 報表的特徵
REQUIRED_KEYS: tuple[str, ...] = (
    "order_id",
    "status",
    "item_ref",
    "sku",
    "product_name",
    "quantity",
    "unit_price",
    "order_total",
    "shipping_method",
    "placed_at",
)
ORDER_LEVEL_KEYS: tuple[str, ...] = (
    "status",
    "shipping_fee",
    "order_total",
    "shipping_method",
    "tracking_number",
    "placed_at",
    "recipient_name",
    "phone",
    "address",
    "store_name",
)
# 24h 訂單狀態 → 統一狀態。全部待樣本校正。
STATUS_MAP: dict[str, str] = {
    "待出貨": "awaiting_shipment",
    "已出貨": "shipped",
    "已到貨": "delivered",
    "已完成": "completed",
    "已取消": "cancelled",
    "退貨中": "return_requested",
}
# 配送方式表示 PChome 寄倉出貨的字樣
WAREHOUSE_WORDS: tuple[str, ...] = ("寄倉",)
SKU_FIX_HINT = "請到 PChome 24h 廠商後台 → 商品管理 → 編輯商品，把「廠商料號」填成本系統的商品編號"


def fulfillment_of(shipping_method: str) -> tuple[str, str | None]:
    """寄倉 → PChome 出貨；轉單由廠商出貨（超商或宅配）。"""
    text = unicodedata.normalize("NFKC", shipping_method)
    if any(w in text for w in WAREHOUSE_WORDS):
        return "platform_logistics", "platform"
    if is_cvs(text):
        return "seller_cvs", cvs_carrier(text)
    return "seller_home", None


REPORT = FlatReport(ORDER_COLUMNS, REQUIRED_KEYS, ORDER_LEVEL_KEYS, STATUS_MAP, fulfillment_of)


# --- 撥款報表（Task 14）---------------------------------------------------------------------
# 開工查證（2026-11-19）：24h 廠商後台的對帳報表：公開資料沒有欄名（developers.pchome.tw
# 只有 API 分類，網路搜尋），repo 內也沒有樣本。全部欄名與費用欄都待樣本校正。
SETTLEMENT_IMPORT_KIND = "payout_pchome_24h_settlement"
SETTLEMENT_LABEL = "PChome 24h 廠商對帳報表"
SETTLEMENT_COLUMNS: dict[str, str] = {
    "payout_id": "結帳單號",  # 待樣本校正
    "payout_date": "結帳日期",  # 待樣本校正
    "order_id": "訂單編號",  # 待樣本校正
    "gross": "銷售金額",  # 待樣本校正
    "net": "實付金額",  # 待樣本校正
}
SETTLEMENT_FEE_COLUMNS: dict[str, str] = {
    "平台服務費": "commission",  # 待樣本校正
    "金流手續費": "payment_fee",  # 待樣本校正
    "物流費": "shipping_fee",  # 待樣本校正
}
SETTLEMENT = SettlementReport(
    file_kind=FileKind("settlement", KIND, SETTLEMENT_IMPORT_KIND, SETTLEMENT_LABEL),
    columns=SETTLEMENT_COLUMNS,
    required=("payout_date", "order_id", "gross", "net"),
    fee_columns=SETTLEMENT_FEE_COLUMNS,
    dates=("payout_date",),
    mandatory=("payout_date", "net"),
)


class Pchome24hAdapter(FlatReportAdapter):
    kind: ClassVar[str] = KIND
    capabilities: ClassVar[frozenset[str]] = frozenset({"file_orders", "file_settlement"})
    credential_kind: ClassVar[str | None] = "pchome_24h_api"
    sku_fix_hint: ClassVar[str] = SKU_FIX_HINT
    rate_per_second: ClassVar[float] = 0.0

    REPORT: ClassVar[FlatReport] = REPORT
    ORDERS: ClassVar[FileKind] = FileKind("orders", KIND, ORDERS_IMPORT_KIND, ORDERS_LABEL)
    SETTLEMENTS: ClassVar[tuple[SettlementReport, ...]] = (SETTLEMENT,)


register_adapter(Pchome24hAdapter())
