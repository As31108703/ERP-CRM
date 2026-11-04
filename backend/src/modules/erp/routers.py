"""正式版的 router，只在 `APP__MODE=production` 時由 `create_app` 掛上（模擬模式沒有這些路徑）。

之後每個 Task 在 `ROUTERS` 加一行。匯入這個模組時一併登錄正式版模組（`modules`）、
單據日期檢查（`date_guard`）與建立公司的掛鉤（`common.settings`）。
"""

from fastapi import APIRouter

from src.modules.erp import date_guard as _date_guard  # noqa: F401
from src.modules.erp import modules as _modules  # noqa: F401
from src.modules.erp.common.settings_router import router as settings_router
from src.modules.erp.events_router import router as events_router
from src.platform.fileimport.router import router as fileimport_router

ROUTERS: list[APIRouter] = [
    settings_router,
    events_router,
    # 檔案匯入框架（§5.18 第 4 項）；各匯入種類由自己的模組以 register_kind 登記
    fileimport_router,
]
