"""momo 商店（mo店+）轉接器：店家後台「E106 訂單總覽」匯出的 Excel（細部設計 §5.2、§5.4）。

能力 `file_orders`、`file_settlement`（H101／H102 由 Task 14 加入）；mo店+ API 要等客戶下載規格書，
`credential_kind=None`。發票由 momo 代開（子專案 4 `channel_modes`：預設 `momo_issue` →
`platform_periodic`）。平台名稱不在轉接器上（裁定 R-9）。

**開工查證（2026-11-19）**：
- 查詢來源：momo 規則中心公告（https://rules.momo.com.tw/bulletin/00016/）、細部設計 §11 的查證。
- 已確認（規則中心公告的欄名）：2025/7/1「E106 訂單總覽」可匯出 Excel，新增「付款方式、分期數、
  代收金額、mo幣、抵用券、訂單鑑賞期、訂單結算日」；2025/7/29 新增「訂單金額加總」（AM 欄）、
  「開立發票金額加總」（AN 欄）、「訂單金額(依品項)」「開立發票金額(依品項)」。配送方式用語
  「宅配」「第三方」「超商取貨」「7-11超取店出」「全家超取店出」；訂單種類用語「付款失敗、訂單
  取消、退貨、未付款、已付款」與首頁的「未出貨、未回收」。
- 查不到：完整欄名與欄位順序、訂單狀態欄的實際值、貨號欄名。repo 內沒有去識別化樣本。下面標
  「待樣本校正」的欄名以計畫的暫定欄名實作，取得樣本後只改本模組的常數並重跑
  `uv run python -m tests.erp.channels.fixture_builder momo_store`。

**報表規格**：一列是一張訂單的一個商品（`flat_report`）。「訂單金額加總」是訂單層級的買家應付
總額。配送方式：含超商字樣或超商品牌 → `seller_cvs`（品牌對得上時 `carrier = cvs_*`），其他（宅配、
第三方）→ `seller_home`；mo店+ 一律是店家自行出貨。報表沒有賣場編號欄，`external_shop_id`
取通路帳號登記的值。
"""

import unicodedata
from typing import ClassVar

from src.modules.channels.adapters.base import FileKind, register_adapter
from src.modules.channels.adapters.flat_report import FlatReport, FlatReportAdapter, cvs_carrier

KIND = "momo_store"
ORDERS_IMPORT_KIND = "channel_orders_momo_store"
ORDERS_LABEL = "mo店+ E106 訂單總覽"

ORDER_COLUMNS: dict[str, str] = {
    "order_id": "訂單編號",  # 待樣本校正
    "status": "訂單狀態",  # 待樣本校正
    "sku": "商品貨號",  # 待樣本校正（店家自填的貨號）
    "item_ref": "商品編號",  # 待樣本校正（momo 的商品編號，只做參考）
    "product_name": "商品名稱",  # 待樣本校正
    "spec": "規格",  # 待樣本校正
    "quantity": "數量",  # 待樣本校正
    "unit_price": "單價",  # 待樣本校正
    "shipping_fee": "運費",  # 待樣本校正
    "order_total": "訂單金額加總",  # 已確認（2025/7/29 公告，AM 欄）
    "payment_method": "付款方式",  # 已確認（2025/7/1 公告；不使用）
    "settle_date": "訂單結算日",  # 已確認（2025/7/1 公告；不使用）
    "shipping_method": "配送方式",  # 待樣本校正（用語已確認）
    "tracking_number": "配送單號",  # 待樣本校正
    "placed_at": "訂購日期",  # 待樣本校正
    "recipient_name": "收件人",  # 待樣本校正
    "phone": "電話",  # 待樣本校正
    "address": "地址",  # 待樣本校正
    "store_name": "取貨門市",  # 待樣本校正
}
# 「訂單金額加總」是 E106 才有的欄（已確認），其他平台的報表沒有，用來與 momo 購物網供應商、
# PChome 的報表區分
REQUIRED_KEYS: tuple[str, ...] = (
    "order_id",
    "status",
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
    "payment_method",
    "settle_date",
    "shipping_method",
    "tracking_number",
    "placed_at",
    "recipient_name",
    "phone",
    "address",
    "store_name",
)
# mo店+ 訂單狀態 → 統一狀態（用語取自規則中心公告；實際的狀態欄值待樣本校正）
STATUS_MAP: dict[str, str] = {
    "未付款": "pending_payment",
    "已付款": "awaiting_shipment",
    "未出貨": "awaiting_shipment",
    "已出貨": "shipped",
    "已送達": "delivered",
    "已完成": "completed",
    "付款失敗": "cancelled",
    "訂單取消": "cancelled",
    "退貨": "return_requested",
}
# 配送方式裡的超商品牌（NFKC＋casefold 後的子字串）
CVS_BRANDS: tuple[tuple[str, str], ...] = (
    ("7-11", "cvs_711"),
    ("7-eleven", "cvs_711"),
    ("全家", "cvs_family"),
    ("萊爾富", "cvs_hilife"),
    ("ok mart", "cvs_ok"),
)
# 配送方式是超商取貨的字樣（品牌對不上時仍是超商）
CVS_WORDS: tuple[str, ...] = ("超商", "超取")
SKU_FIX_HINT = "請到 mo店+ 店家後台 → 商品管理 → 編輯商品，把「商品貨號」填成本系統的商品編號"


def fulfillment_of(shipping_method: str) -> tuple[str, str | None]:
    """mo店+ 一律店家自行出貨：超商取貨 → `seller_cvs`，其他 → `seller_home`。"""
    text = unicodedata.normalize("NFKC", shipping_method)
    carrier = cvs_carrier(text, CVS_BRANDS)
    if carrier is not None or any(w in text for w in CVS_WORDS):
        return "seller_cvs", carrier
    return "seller_home", None


REPORT = FlatReport(ORDER_COLUMNS, REQUIRED_KEYS, ORDER_LEVEL_KEYS, STATUS_MAP, fulfillment_of)


class MomoStoreAdapter(FlatReportAdapter):
    kind: ClassVar[str] = KIND
    capabilities: ClassVar[frozenset[str]] = frozenset({"file_orders", "file_settlement"})
    credential_kind: ClassVar[str | None] = None
    sku_fix_hint: ClassVar[str] = SKU_FIX_HINT
    rate_per_second: ClassVar[float] = 0.0

    REPORT: ClassVar[FlatReport] = REPORT
    ORDERS: ClassVar[FileKind] = FileKind("orders", KIND, ORDERS_IMPORT_KIND, ORDERS_LABEL)


register_adapter(MomoStoreAdapter())
