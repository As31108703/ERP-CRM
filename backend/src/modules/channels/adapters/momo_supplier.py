"""momo 購物網供應商轉接器：供應商後台下載的訂單報表（細部設計 §5.2、§5.4）。

能力 `file_orders`、`file_settlement`（撥款報表 `SETTLEMENT`，Task 14）；momo 沒有公開的開發者平台，
API 要等客戶從供應商後台下載規格書，先登記憑證種類 `momo_supplier_api`（供應商編號、主帳號密碼、
OTP 序號末三碼）。發票由 momo 開給消費者（子專案 4 `channel_modes`：`platform_supplier` →
`platform`）。平台名稱不在轉接器上（裁定 R-9）。

**開工查證（2026-11-19）**：
- 查詢來源：細部設計 §11（飛鼠電商、jidou.ai 的第三方說明、momoSCM 的功能說明）、momo 規則中心
  公告（https://rules.momo.com.tw/bulletin/00016/，是 mo店+ 的公告，只借用 momo 的「品號」用語）。
- 結果：公開資料**沒有**供應商後台訂單報表的欄名與狀態值，repo 內也沒有去識別化樣本。全部欄名
  與狀態值以計畫的暫定值實作並標「待樣本校正」，取得樣本後只改本模組的常數並重跑
  `uv run python -m tests.erp.channels.fixture_builder momo_supplier`。

**報表規格**：一列是一張訂單的一個商品（`flat_report`）。「品號」是 momo 的商品編號（只做參考），
「商品貨號」是供應商填的貨號（比對商品）。momo 購物網的訂單一律由 momo 物流配送
（`platform_logistics`、`carrier = "platform"`，計畫的規則；廠商直送的轉單是否另有配送方式欄待樣本
校正）。報表沒有賣場編號欄，`external_shop_id` 取通路帳號登記的值。
"""

from typing import ClassVar

from src.modules.channels.adapters.base import FileKind, register_adapter
from src.modules.channels.adapters.flat_report import FlatReport, FlatReportAdapter
from src.modules.channels.adapters.settlement_report import SettlementReport

KIND = "momo_supplier"
ORDERS_IMPORT_KIND = "channel_orders_momo_supplier"
ORDERS_LABEL = "momo 購物網供應商訂單報表"

# 欄位鍵 → 報表欄名。全部待樣本校正。
ORDER_COLUMNS: dict[str, str] = {
    "order_id": "訂單編號",
    "status": "訂單狀態",
    "item_ref": "品號",  # momo 的商品編號（用語取自規則中心公告），只做參考
    "sku": "商品貨號",
    "product_name": "商品名稱",
    "spec": "商品規格",
    "quantity": "數量",
    "unit_price": "單價",
    "shipping_fee": "運費",
    "order_total": "訂單金額",
    "tracking_number": "配送單號",
    "placed_at": "訂購日期",
    "recipient_name": "收件人",
    "phone": "電話",
    "address": "地址",
}
# 「品號」與「商品貨號」同時出現是 momo 供應商報表的特徵（mo店+ E106 用「訂單金額加總」，
# PChome 用「商品ID」「廠商料號」）
REQUIRED_KEYS: tuple[str, ...] = (
    "order_id",
    "status",
    "item_ref",
    "sku",
    "product_name",
    "quantity",
    "unit_price",
    "order_total",
    "placed_at",
)
ORDER_LEVEL_KEYS: tuple[str, ...] = (
    "status",
    "shipping_fee",
    "order_total",
    "tracking_number",
    "placed_at",
    "recipient_name",
    "phone",
    "address",
)
# 供應商報表的訂單狀態 → 統一狀態。全部待樣本校正。
STATUS_MAP: dict[str, str] = {
    "未出貨": "awaiting_shipment",
    "已出貨": "shipped",
    "已到貨": "delivered",
    "已完成": "completed",
    "已取消": "cancelled",
    "退貨中": "return_requested",
}
SKU_FIX_HINT = "請到 momo 供應商後台 → 商品管理 → 商品資料維護，把「商品貨號」填成本系統的商品編號"


def fulfillment_of(_shipping_method: str) -> tuple[str, str | None]:
    """momo 購物網的訂單由 momo 物流配送。"""
    return "platform_logistics", "platform"


REPORT = FlatReport(ORDER_COLUMNS, REQUIRED_KEYS, ORDER_LEVEL_KEYS, STATUS_MAP, fulfillment_of)


# --- 撥款報表（Task 14）---------------------------------------------------------------------
# 開工查證（2026-11-19）：供應商後台的對帳／付款報表：公開資料沒有欄名（細部設計 §11 的
# 來源與網路搜尋），repo 內也沒有樣本。全部欄名與費用欄都待樣本校正。
SETTLEMENT_IMPORT_KIND = "payout_momo_supplier_settlement"
SETTLEMENT_LABEL = "momo 購物網供應商對帳報表"
SETTLEMENT_COLUMNS: dict[str, str] = {
    "payout_id": "付款單號",  # 待樣本校正
    "payout_date": "付款日期",  # 待樣本校正
    "order_id": "訂單編號",  # 待樣本校正
    "gross": "貨款金額",  # 待樣本校正
    "net": "應付金額",  # 待樣本校正
}
SETTLEMENT_FEE_COLUMNS: dict[str, str] = {
    "物流處理費": "shipping_fee",  # 待樣本校正
    "行銷活動費": "ad_fee",  # 待樣本校正
}
SETTLEMENT = SettlementReport(
    file_kind=FileKind("settlement", KIND, SETTLEMENT_IMPORT_KIND, SETTLEMENT_LABEL),
    columns=SETTLEMENT_COLUMNS,
    required=("payout_date", "order_id", "gross", "net"),
    fee_columns=SETTLEMENT_FEE_COLUMNS,
    dates=("payout_date",),
    mandatory=("payout_date", "net"),
)


class MomoSupplierAdapter(FlatReportAdapter):
    kind: ClassVar[str] = KIND
    capabilities: ClassVar[frozenset[str]] = frozenset({"file_orders", "file_settlement"})
    credential_kind: ClassVar[str | None] = "momo_supplier_api"
    sku_fix_hint: ClassVar[str] = SKU_FIX_HINT
    rate_per_second: ClassVar[float] = 0.0

    REPORT: ClassVar[FlatReport] = REPORT
    ORDERS: ClassVar[FileKind] = FileKind("orders", KIND, ORDERS_IMPORT_KIND, ORDERS_LABEL)
    SETTLEMENTS: ClassVar[tuple[SettlementReport, ...]] = (SETTLEMENT,)


register_adapter(MomoSupplierAdapter())
