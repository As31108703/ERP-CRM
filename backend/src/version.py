"""發行版本（子專案 6 §5.4.3，preflight R-33）。

映像建置時以建置參數 `RELEASE`、`RELEASE_DATE` 寫進環境變數 `ERPCRM_RELEASE`、
`ERPCRM_RELEASE_DATE`（`backend/Dockerfile`），這裡在匯入時讀取，不在建置時改寫原始碼。
本機開發與測試沒有設定時是 `"dev"` 與 None（升級時不比對授權的可升級期限）。

`app.APP_VERSION` 與 `/api/health` 不受影響。
"""

import os
from datetime import date

RELEASE_ENV = "ERPCRM_RELEASE"
RELEASE_DATE_ENV = "ERPCRM_RELEASE_DATE"


def _release() -> str:
    value = os.environ.get(RELEASE_ENV, "").strip()
    return value or "dev"


def _release_date() -> date | None:
    value = os.environ.get(RELEASE_DATE_ENV, "").strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        # 建置參數格式不對時視為沒有發行日期（不讓整個程式無法匯入）
        return None


RELEASE: str = _release()
RELEASE_DATE: date | None = _release_date()
