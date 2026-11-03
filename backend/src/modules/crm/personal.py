"""crm 通用紀錄的稽核設定：要記錄差異的欄位與個資欄位（細部設計 §9 第 7 點）。

個資欄位在稽核紀錄只記「已變更」，不記前後的值。欄位名稱以 `platform/records.RECORD_FIELDS`
為準：目前有電話（phone）、email，以及聯絡人的姓名（contacts 的 name）；RECORD_FIELDS 還沒有
地址與身分證字號欄位，加入時要一併列進 `PERSONAL_FIELDS`。客戶的名稱是公司或商號名稱，照常記錄。

匯入本模組即完成登記（`app.py` 匯入）。
"""

from typing import Any

from src.platform import audit
from src.platform.records import RECORD_FIELDS

TABLE = "crm_record"
CONTACTS = "contacts"
PERSONAL_FIELDS = frozenset({"phone", "email"})
# 聯絡人的姓名欄位
CONTACT_NAME_FIELDS = frozenset({"name"})
# 記錄差異的欄位：通用紀錄的業務欄位（id 是目標本身）與封存時間（Task 5 加入的欄位，
# 資料表還沒有時自動略過）
AUDIT_FIELDS = (*(f for f in RECORD_FIELDS if f != "id"), "archived_at")

if not PERSONAL_FIELDS <= set(RECORD_FIELDS):
    raise RuntimeError("PERSONAL_FIELDS 必須是 RECORD_FIELDS 中的欄位")


def personal_fields(row: Any) -> frozenset[str]:
    """這一筆紀錄的個資欄位：聯絡人的姓名也是個資。"""
    if getattr(row, "collection", None) == CONTACTS:
        return PERSONAL_FIELDS | CONTACT_NAME_FIELDS
    return PERSONAL_FIELDS


audit.register_table(TABLE, AUDIT_FIELDS, personal_fields)
