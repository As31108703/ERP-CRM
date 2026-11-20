"""物流的白話名稱（產品常數，細部設計 §5.10、§5.20）：畫面一律讀後端給的名稱，不另外維護。

- `CARRIER_LABELS`：物流業者代碼（統一訂單的 `Carrier`，見 `channels.unified`）→ 名稱；
- `PROVIDER_LABELS`：物流服務 → 名稱；`SERVICE_LABELS`：寄送方式 → 名稱；
- `TRACKING_URLS`：黑貓、新竹的官方貨態查詢頁（2026-11-19 查證：黑貓「一般包裹查詢」、
  新竹物流「10碼貨號/提單號查詢」）。沒有 API 的物流商不抓貨態、不爬網頁，畫面只給這個連結；
- `consignment_label(c)`：託運單目前的一句話（例如「已在全家中和店等待取貨」
  「已出貨（新竹物流 8012345678）」）。

這些是對外格式與產品用語的翻譯（preflight §4 第 11 點允許），不是資料比對的別名表。
"""

from typing import Any, get_args

from src.modules.channels.adapters.cvs import CVS_LABELS
from src.modules.channels.unified import Carrier
from src.modules.logistics.entity import HOME_DELIVERED_LABEL, STATUS_LABELS, ConsignmentRow

CARRIERS: tuple[str, ...] = get_args(Carrier)

# 超商品牌的名稱取自通路共用的 `channels.adapters.cvs.CVS_LABELS`
CARRIER_LABELS: dict[str, str] = {
    "tcat": "黑貓宅急便",
    "hct": "新竹物流",
    **CVS_LABELS,
    "platform": "平台物流",
    "other": "其他物流",
}

PROVIDER_LABELS: dict[str, str] = {
    "ecpay": "綠界科技",
    "tcat": "黑貓宅急便",
    "hct": "新竹物流",
    "platform": "平台物流",
    "manual": "自行輸入單號",
}

SERVICE_LABELS: dict[str, str] = {
    "home": "宅配",
    "cvs_c2c": "超商取貨（店到店）",
    "cvs_b2c": "超商取貨（大宗寄倉）",
}

ENVIRONMENT_LABELS: dict[str, str] = {"test": "測試環境", "live": "正式環境"}
# 環境選項的說明（設定精靈）
ENVIRONMENT_HINTS: dict[str, str] = {"test": "先試著建單，不會真的寄出", "live": ""}
CONNECTION_LABELS: dict[str, str] = {"api": "API 自動建單", "file": "自行建單後帶回單號"}
ACCOUNT_STATUS_LABELS: dict[str, str] = {"active": "使用中", "paused": "已暫停"}

TRACKING_URLS: dict[str, str] = {
    "tcat": "https://www.t-cat.com.tw/inquire/trace.aspx",
    "hct": "https://www.hct.com.tw/Search/SearchGoods_n.aspx",
}


def carrier_label(carrier: str | None) -> str:
    if carrier is None:
        return CARRIER_LABELS["other"]
    return CARRIER_LABELS.get(carrier, carrier)


# 可以手動帶回單號（刷單號、輸入）的物流業者：平台物流的單號隨平台訂單同步
ATTACH_CARRIERS: tuple[str, ...] = tuple(c for c in CARRIERS if c != "platform")
# 託運單號檔案（`logistics_tracking` 匯入）可以選的物流業者
TRACKING_FILE_CARRIERS: tuple[str, ...] = ("tcat", "hct", "other")


def carriers() -> list[dict[str, Any]]:
    """`GET /api/v1/logistics/carriers`：`[{carrier, label, tracking_url, attachable,
    tracking_file}]`（`attachable`：可以手動帶回單號；`tracking_file`：可以用託運單號檔案帶回）。"""
    return [
        {
            "carrier": c,
            "label": carrier_label(c),
            "tracking_url": TRACKING_URLS.get(c),
            "attachable": c in ATTACH_CARRIERS,
            "tracking_file": c in TRACKING_FILE_CARRIERS,
        }
        for c in CARRIERS
    ]


def _store(c: ConsignmentRow) -> str | None:
    store = c.cvs_store if isinstance(c.cvs_store, dict) else None
    if not store:
        return None
    # 轉接器存的是物流業者代碼（例如 `cvs_family`），開放 API 可能是品牌文字（例如「全家」）
    raw = store.get("brand") or ""
    brand = CVS_LABELS.get(raw, raw)
    name = store.get("store_name") or store.get("store_id") or ""
    text = f"{brand}{name}".strip()
    return text or None


def status_label(status: str, service: str | None) -> str:
    """託運單狀態的白話：送達時宅配是「已送達」、超商是「已取貨」（依託運單自己的服務種類）。"""
    if status == "delivered" and service == "home":
        return HOME_DELIVERED_LABEL
    return STATUS_LABELS.get(status, status)


def consignment_label(c: ConsignmentRow) -> str:
    """託運單目前狀態的一句話。"""
    carrier = carrier_label(c.carrier)
    ref = f"{carrier} {c.tracking_number}" if c.tracking_number else carrier
    store = _store(c)
    status = c.status
    if status == "arrived_store":
        return f"已在{store}等待取貨" if store else "已到店，等待取貨"
    if status == "in_transit":
        return f"已出貨（{ref}）"
    if status == "delivered":
        if c.service == "home":
            return f"已送達（{ref}）"
        return f"已取貨（{store}）" if store else f"已取貨（{ref}）"
    if status == "created":
        return f"已建立寄件單（{ref}）"
    if status == "returning":
        return f"退回中（{ref}）"
    if status == "returned":
        return f"已退回（{ref}）"
    if status == "failed":
        if c.provider_ref:
            # 記成失敗之後綠界才成立（create_job.FAILED_BUT_CREATED）
            return f"寄件單建立失敗，但綠界已建立（{ref}），請到綠界後台取消"
        return f"寄件單建立失敗（{carrier}）"
    if status == "void":
        return f"託運單已作廢（{ref}）"
    return STATUS_LABELS.get(status, status)
