"""發行版本（子專案 6 §5.4.3，preflight R-33）。

映像建置時以建置參數 `RELEASE`、`RELEASE_DATE` 寫進環境變數 `ERPCRM_RELEASE`、
`ERPCRM_RELEASE_DATE`（`backend/Dockerfile`），這裡在匯入時讀取，不在建置時改寫原始碼。
本機開發與測試沒有設定時是 `"dev"` 與 None（升級時不比對授權的可升級期限）。
發行日期設定了卻無法解析時 `RELEASE_DATE_INVALID` 為 True，升級命令拒絕執行。

`app.APP_VERSION` 與 `/api/health` 不受影響。
"""

import os
from datetime import date

RELEASE_ENV = "ERPCRM_RELEASE"
RELEASE_DATE_ENV = "ERPCRM_RELEASE_DATE"


def _release() -> str:
    value = os.environ.get(RELEASE_ENV, "").strip()
    return value or "dev"


def _release_date() -> tuple[date | None, bool]:
    """(發行日期, 是否設定了卻無法解析)。"""
    value = os.environ.get(RELEASE_DATE_ENV, "").strip()
    if not value:
        return None, False
    try:
        return date.fromisoformat(value), False
    except ValueError:
        return None, True


RELEASE: str = _release()
RELEASE_DATE: date | None
# 設定了 ERPCRM_RELEASE_DATE 卻不是 YYYY-MM-DD：升級命令拒絕執行（不能因為打錯字就跳過授權的
# 可升級期限）；映像建置時 Dockerfile 也會先檢查
RELEASE_DATE_INVALID: bool
RELEASE_DATE, RELEASE_DATE_INVALID = _release_date()
