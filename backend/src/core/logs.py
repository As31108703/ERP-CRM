"""程式的日誌設定：把 loguru 預設的 stderr 輸出換成不印變數值的版本。

loguru 預設 `diagnose=True`：`logger.exception` 會在追蹤訊息裡標出每一層呼叫的變數值，
例如外送請求的密鑰與內容。app 與背景工作程序啟動時呼叫 `configure()`，改成
`diagnose=False`、`backtrace=False`，只保留一般的追蹤訊息（檔案、行號與程式碼）。
其他以 `logger.add` 加上的輸出（例如測試攔截日誌）不受影響。

`configure()` 也替 uvicorn 的存取日誌（`uvicorn.access`）裝上過濾器，網址中的權杖記成 `***`：
- 進站通知 `/api/hooks/{來源}/{路由碼}` 的路由碼（外部服務的識別權杖）；正式模式的選店連結
  `/api/hooks/cvs-map/{權杖}`（與 `…/reply`）的一次性權杖也由同一條規則遮蔽；
- 沙盒選店連結 `/api/open/v1/sandbox/cvs-map/{權杖}` 的一次性權杖。
"""

import logging
import os
import re
import sys
from typing import TextIO

from loguru import logger

_DEFAULT_HANDLER = 0
_handler_id: int | None = None

# 網址中的權杖（前綴之後到 `/`、`?` 為止）：進站通知的路由碼、沙盒選店連結的權杖
_HOOK_TOKEN = re.compile(r"^(/api/hooks/[^/?]+/|/api/open/v1/sandbox/cvs-map/)[^/?]+")
_ACCESS_LOGGER = "uvicorn.access"


def mask_hook_path(path: str) -> str:
    """把進站通知的路由碼與沙盒選店連結的權杖換成 `***`，其他網址原樣回傳。"""
    return _HOOK_TOKEN.sub(r"\1***", path)


class HookTokenFilter(logging.Filter):
    """uvicorn 存取日誌的過濾器：記錄的參數是 `(用戶端, 方法, 路徑, HTTP 版本, 狀態碼)`，
    遮蔽路徑中的路由碼。只改內容，不擋任何記錄。"""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            record.args = (*args[:2], mask_hook_path(args[2]), *args[3:])
        return True


def _install_access_filter() -> None:
    # 過濾器裝在 logger 上：uvicorn 之後以 dictConfig 設定日誌時只換 handler，不會移除它
    access = logging.getLogger(_ACCESS_LOGGER)
    if not any(isinstance(f, HookTokenFilter) for f in access.filters):
        access.addFilter(HookTokenFilter())


def _write_stderr(message: str) -> None:
    # 每次寫入時取當下的 sys.stderr（測試會替換它），不綁住設定當時的物件
    sys.stderr.write(message)


def configure(stream: TextIO | None = None) -> None:
    """設定 stderr 的日誌輸出（可重複呼叫，只保留一個）。等級沿用 `LOGURU_LEVEL`，預設 DEBUG。"""
    global _handler_id
    _install_access_filter()
    for handler in (_DEFAULT_HANDLER, _handler_id):
        if handler is None:
            continue
        try:
            logger.remove(handler)
        except ValueError:
            pass
    _handler_id = logger.add(
        stream if stream is not None else _write_stderr,
        level=os.environ.get("LOGURU_LEVEL", "DEBUG"),
        diagnose=False,
        backtrace=False,
    )
