"""程式的日誌設定：把 loguru 預設的 stderr 輸出換成不印變數值的版本。

loguru 預設 `diagnose=True`：`logger.exception` 會在追蹤訊息裡標出每一層呼叫的變數值，
例如外送請求的密鑰與內容。app 與背景工作程序啟動時呼叫 `configure()`，改成
`diagnose=False`、`backtrace=False`，只保留一般的追蹤訊息（檔案、行號與程式碼）。
其他以 `logger.add` 加上的輸出（例如測試攔截日誌）不受影響。
"""

import os
import sys
from typing import TextIO

from loguru import logger

_DEFAULT_HANDLER = 0
_handler_id: int | None = None


def _write_stderr(message: str) -> None:
    # 每次寫入時取當下的 sys.stderr（測試會替換它），不綁住設定當時的物件
    sys.stderr.write(message)


def configure(stream: TextIO | None = None) -> None:
    """設定 stderr 的日誌輸出（可重複呼叫，只保留一個）。等級沿用 `LOGURU_LEVEL`，預設 DEBUG。"""
    global _handler_id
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
