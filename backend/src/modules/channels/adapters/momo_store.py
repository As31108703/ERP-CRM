"""momo 商店（mo店+）轉接器：店家後台「E106 訂單總覽」匯出的 Excel（細部設計 §5.2、§5.4）。

能力 `file_orders`、`file_settlement`（撥款報表 `H101`、`H102`，Task 14）；
mo店+ API 要等客戶下載規格書，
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

from typing import ClassVar

from src.modules.channels.adapters.base import FileKind, register_adapter
from src.modules.channels.adapters.cvs import cvs_carrier, is_cvs
from src.modules.channels.adapters.flat_report import FlatReport, FlatReportAdapter
from src.modules.channels.adapters.settlement_report import SettlementReport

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
SKU_FIX_HINT = "請到 mo店+ 店家後台 → 商品管理 → 編輯商品，把「商品貨號」填成本系統的商品編號"


def fulfillment_of(shipping_method: str) -> tuple[str, str | None]:
    """mo店+ 一律店家自行出貨：超商取貨 → `seller_cvs`，其他 → `seller_home`。"""
    if is_cvs(shipping_method):
        return "seller_cvs", cvs_carrier(shipping_method)
    return "seller_home", None


REPORT = FlatReport(ORDER_COLUMNS, REQUIRED_KEYS, ORDER_LEVEL_KEYS, STATUS_MAP, fulfillment_of)


# --- 撥款報表（Task 14）---------------------------------------------------------------------
# 開工查證（2026-11-19，momo 規則中心公告 https://rules.momo.com.tw/bulletin/00016/）：
# - 2025/6/3「H101 商店對帳：代收明細表新增下載 Excel 格式」；2026/4/21「H101 對帳明細表欄位優化
#   及新增訂單彙總表」列出金額項目「商品貨款A、代收運費B、代扣運費C、手續費D、入帳金額
#   E=A+B-C-D」（已確認的欄名）；2026/4/28「H102 扣款明細表新增匯出 Excel」，依「扣款名稱」分別
#   匯出（沒有列欄名）。
# - 查不到：H101 的對帳單號、對帳期間、入帳日、代收金額／mo幣／抵用券在對帳明細表上的欄名；H102
#   的全部欄名。下面標「待樣本校正」。
H101_IMPORT_KIND = "payout_momo_store_h101"
H101_LABEL = "mo店+ H101 對帳明細表"
H101_COLUMNS: dict[str, str] = {
    "payout_id": "對帳單號",  # 待樣本校正
    "period_from": "對帳起日",  # 待樣本校正
    "period_to": "對帳迄日",  # 待樣本校正
    "payout_date": "入帳日",  # 待樣本校正（可以沒有）
    "order_id": "訂單編號",  # 待樣本校正
    "goods": "商品貨款",  # 已確認（2026/4/21 公告，A）
    "shipping_collected": "代收運費",  # 已確認（B）
    "net": "入帳金額",  # 已確認（E = A + B − C − D）
    # 發票拆分（子專案 4 §5.8）：代收金額含 mo 點／mo 幣折抵與抵用券的部分
    "collected": "代收金額",  # 待樣本校正（E106 有同名欄，2025/7/1 公告）
    "points": "mo幣折抵",  # 待樣本校正（E106 的欄名是「mo幣」）
    "coupon": "抵用券",  # 待樣本校正（E106 有同名欄）
}
H101_FEE_COLUMNS: dict[str, str] = {
    "代扣運費": "shipping_fee",  # 已確認（C）
    "手續費": "commission",  # 已確認（D）
}
H101 = SettlementReport(
    file_kind=FileKind("settlement", KIND, H101_IMPORT_KIND, H101_LABEL),
    columns=H101_COLUMNS,
    required=("order_id", "goods", "shipping_collected", "net"),
    fee_columns=H101_FEE_COLUMNS,
    dates=("period_from", "period_to", "payout_date"),
    mandatory=("period_from", "period_to", "net"),
)

H102_IMPORT_KIND = "payout_momo_store_h102"
H102_LABEL = "mo店+ H102 扣款明細表"
H102_COLUMNS: dict[str, str] = {
    "payout_id": "扣款單號",  # 待樣本校正（可以沒有）
    "payout_date": "扣款日期",  # 待樣本校正
    "deduction_name": "扣款名稱",  # 已確認（2026/4/28 公告的用語）
}
# 扣款名稱由 momo 決定、種類很多，不比對文字：一律 `other`，扣款名稱放在 detail「欄位」（畫面
# 照登並標「請確認」）
H102_FEE_COLUMNS: dict[str, str] = {"扣款金額": "other"}  # 待樣本校正
H102 = SettlementReport(
    file_kind=FileKind("settlement", KIND, H102_IMPORT_KIND, H102_LABEL),
    columns=H102_COLUMNS,
    required=("payout_date", "deduction_name"),
    fee_columns=H102_FEE_COLUMNS,
    dates=("payout_date",),
    mandatory=("payout_date", "deduction_name"),
    required_fees=("扣款金額",),
)


class MomoStoreAdapter(FlatReportAdapter):
    kind: ClassVar[str] = KIND
    capabilities: ClassVar[frozenset[str]] = frozenset({"file_orders", "file_settlement"})
    credential_kind: ClassVar[str | None] = None
    sku_fix_hint: ClassVar[str] = SKU_FIX_HINT
    rate_per_second: ClassVar[float] = 0.0

    REPORT: ClassVar[FlatReport] = REPORT
    ORDERS: ClassVar[FileKind] = FileKind("orders", KIND, ORDERS_IMPORT_KIND, ORDERS_LABEL)
    SETTLEMENTS: ClassVar[tuple[SettlementReport, ...]] = (H101, H102)


register_adapter(MomoStoreAdapter())
