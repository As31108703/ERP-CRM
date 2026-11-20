"""程式的日誌設定：每一行是一筆不含個資的 JSON（子專案 6 Task 17，preflight R-32）。

`configure(settings)`（app 與背景工作程序啟動時呼叫，可重複呼叫）：
- 把 loguru 預設的 stderr 輸出換成 stdout 的 JSON 行，每行帶 `process`（api／worker）與 `pid`；
  `APP__LOG_DIR` 有值時另外把 ERROR 以上寫進 `errors-{process}-YYYY-MM-DD.jsonl`（每種程序各一個
  檔、每天換檔、保留 7 天）；
- 失敗一律關閉：格式化出錯時只寫一行固定訊息（等級、來源、錯誤類型），寫入出錯時丟掉這一行；
  不讓 loguru 把原始紀錄印到 stderr（`catch=False`，而格式化與寫入本身不會拋出）；
- Python 的 warnings 也轉進 logging（`captureWarnings`），經過同一層；
- 寫出之前一律經過同一層遮蔽（`json_line`）：訊息以 `redact.scrub_pii` 依值的樣式遮蔽，結構化
  欄位（`logger.bind(...)` 的值）另外依鍵名遮蔽（`redact.scrub_field`）；
- 例外只記類型、遮蔽後的訊息，與只有「檔案:行號 函式」的堆疊（不含任何變數值；`diagnose=False`、
  `backtrace=False`）；pydantic 的 `ValidationError` 只記每個錯誤的 `loc` 與 `type`，不記輸入值；
- 標準函式庫的 logging（uvicorn、SQLAlchemy…）轉進 loguru，經過同一層遮蔽；
- 測試以 `logger.add` 另外加上的輸出不受影響。

uvicorn 的存取日誌：正式與自架版的 compose 以 `--no-access-log` 關閉，每個請求改由
`RequestLogMiddleware` 記一行（只有路由樣板，沒有網址與查詢字串）。本機開發若開著存取日誌，
過濾器（`HookTokenFilter`）拿掉查詢字串，網址中的權杖記成 `***`：
- 進站通知 `/api/hooks/{來源}/{路由碼}` 的路由碼（外部服務的識別權杖）；正式模式的選店連結
  `/api/hooks/cvs-map/{權杖}`（與 `…/reply`）的一次性權杖也由同一條規則遮蔽；
- 沙盒選店連結 `/api/open/v1/sandbox/cvs-map/{權杖}` 的一次性權杖。
之後同樣轉進 loguru、經過同一層遮蔽。
"""

import json
import logging
import os
import re
import sys
import threading
import traceback
import warnings
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, TextIO

from loguru import logger
from pydantic import ValidationError

from src.platform.redact import scrub_field, scrub_pii

if TYPE_CHECKING:
    from loguru import Record

    from src.config.settings import Settings

_DEFAULT_HANDLER = 0
_handler_ids: list[int] = []
# 這個程序的種類（`configure(process=…)`），寫進每一行與錯誤檔名
_process = "api"

# 網址中的權杖（前綴之後到 `/`、`?` 為止）：進站通知的路由碼、沙盒選店連結的權杖、
# 診斷包的下載代碼（`preview` 不是代碼，照記）、當事人資料檔的下載代碼
_HOOK_TOKEN = re.compile(
    r"^(/api/hooks/[^/?]+/|/api/open/v1/sandbox/cvs-map/|/api/v1/privacy/exports/"
    r"|/api/v1/ops/diagnostics/(?!preview(?:[/?]|$)))[^/?]+"
)
_ACCESS_LOGGER = "uvicorn.access"
# uvicorn 以 dictConfig 自己裝 handler 的 logger：改成轉進 loguru
_UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", _ACCESS_LOGGER)

# 錯誤檔：每種程序（api、worker、ops＝備份與還原演練）各自一個檔，每天（UTC）一個，保留 7 天
ERROR_FILE = "errors-{process}-{day}.jsonl"
ERROR_RETENTION_DAYS = 7
PROCESSES = ("api", "worker", "ops")
FORMAT_FAILED = "［日誌格式化失敗］"
# 日誌本身的欄位；結構化欄位放在 JSON 最上層，不能蓋掉這些
_RESERVED = frozenset({"time", "level", "logger", "process", "pid", "message", "exception"})
_JSON_KEY = "_erpcrm_json"
# 已經記過的例外（`mark_logged`）：伺服器之後再記一次時略過
_LOGGED_ATTR = "_erpcrm_logged"
_CHAIN_LIMIT = 5


def mask_hook_path(path: str) -> str:
    """把進站通知的路由碼與沙盒選店連結的權杖換成 `***`，其他網址原樣回傳。"""
    return _HOOK_TOKEN.sub(r"\1***", path)


def access_path(path: str) -> str:
    """存取日誌的網址：拿掉查詢字串（可能含 email、權杖），再遮蔽網址中的權杖。"""
    return mask_hook_path(path.split("?", 1)[0])


class HookTokenFilter(logging.Filter):
    """uvicorn 存取日誌的過濾器：記錄的參數是 `(用戶端, 方法, 路徑, HTTP 版本, 狀態碼)`，
    拿掉路徑的查詢字串並遮蔽路由碼。只改內容，不擋任何記錄。"""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            record.args = (*args[:2], access_path(args[2]), *args[3:])
        return True


class InterceptHandler(logging.Handler):
    """把標準函式庫 logging 的紀錄轉進 loguru（經過同一層遮蔽與 JSON 格式）。"""

    def emit(self, record: logging.LogRecord) -> None:
        exc = record.exc_info[1] if record.exc_info else None
        if exc is not None and getattr(exc, _LOGGED_ATTR, False):
            # 請求日誌已經記過這個例外（uvicorn 的 "Exception in ASGI application"）
            return
        try:
            level: str | int = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno
        try:
            message = record.getMessage()
            logger.opt(exception=record.exc_info or None).bind(logger_name=record.name).log(
                level, message
            )
        except Exception as error:
            # 不能拋回呼叫的函式庫，也不呼叫 handleError（它會把紀錄的參數印到 stderr）：
            # 改寫一行固定訊息，只帶錯誤類型
            try:
                logger.bind(logger_name=record.name, error_type=type(error).__name__).log(
                    level, FORMAT_FAILED
                )
            except Exception:
                pass


def mark_logged(exc: BaseException) -> None:
    """標記這個例外已經記過，伺服器再記一次時略過。"""
    try:
        setattr(exc, _LOGGED_ATTR, True)
    except AttributeError:
        pass


def _validation_errors(exc: ValidationError) -> list[dict[str, Any]]:
    # 只有位置與錯誤種類；位置可能是使用者送出的鍵名，一樣遮蔽
    return [
        {"loc": [scrub_pii(str(part)) for part in err["loc"]], "type": err["type"]}
        for err in exc.errors(include_url=False, include_context=False, include_input=False)
    ]


def _exception_message(exc: BaseException) -> str | list[dict[str, Any]]:
    if isinstance(exc, ValidationError):
        return _validation_errors(exc)
    return scrub_pii(str(exc))


def _frames(tb: TracebackType | None) -> list[str]:
    # 只有檔案、行號與函式名稱：不含原始碼行與任何變數值
    return [f"{f.filename}:{f.lineno} {f.name}" for f in traceback.extract_tb(tb)]


def exception_out(exc: BaseException) -> dict[str, Any]:
    """例外的 JSON：類型、遮蔽後的訊息、堆疊，與連鎖的前因（只有類型與遮蔽後的訊息）。"""
    out: dict[str, Any] = {
        "type": type(exc).__name__,
        "message": _exception_message(exc),
        "stack": _frames(exc.__traceback__),
    }
    causes: list[dict[str, Any]] = []
    seen = {id(exc)}
    cause = exc.__cause__ or exc.__context__
    while cause is not None and id(cause) not in seen and len(causes) < _CHAIN_LIMIT:
        seen.add(id(cause))
        causes.append({"type": type(cause).__name__, "message": _exception_message(cause)})
        cause = cause.__cause__ or cause.__context__
    if causes:
        out["causes"] = causes
    return out


def json_line(record: "Record") -> str:
    """一筆日誌的 JSON（單行）：時間（UTC）、等級、來源、程序、遮蔽後的訊息、結構化欄位與例外。"""
    extra = record["extra"]
    out: dict[str, Any] = {
        "time": record["time"].astimezone(UTC).isoformat(timespec="milliseconds"),
        "level": record["level"].name,
        "logger": scrub_pii(str(extra.get("logger_name") or record["name"] or "")),
        "process": _process,
        "pid": os.getpid(),
        "message": scrub_pii(record["message"]),
    }
    for key, value in extra.items():
        if key in (_JSON_KEY, "logger_name") or key in _RESERVED:
            continue
        out[key] = scrub_field(key, value)
    exception = record["exception"]
    if exception is not None and exception.value is not None:
        out["exception"] = exception_out(exception.value)
    elif exception is not None and exception.type is not None:
        out["exception"] = {"type": exception.type.__name__}
    return json.dumps(out, ensure_ascii=False, default=str)


def _fallback_line(record: "Record", error: BaseException) -> str:
    """格式化失敗時的一行：只有時間、等級、程式模組名稱、固定訊息與錯誤類型，不含紀錄的任何內容。"""
    try:
        return json.dumps(
            {
                "time": record["time"].astimezone(UTC).isoformat(timespec="milliseconds"),
                "level": record["level"].name,
                "logger": str(record["name"] or ""),
                "process": _process,
                "pid": os.getpid(),
                "message": FORMAT_FAILED,
                "error_type": type(error).__name__,
            },
            ensure_ascii=False,
        )
    except Exception:
        return json.dumps({"message": FORMAT_FAILED}, ensure_ascii=False)


def _format(record: "Record") -> str:
    # 每筆只算一次 JSON，stdout 與錯誤檔共用；回傳的樣板只引用算好的字串，不會再展開任何內容。
    # 格式化不能拋出：拋出時 loguru 會把原始紀錄印到 stderr
    extra = record["extra"]
    if _JSON_KEY not in extra:
        try:
            line = json_line(record)
        except Exception as exc:
            line = _fallback_line(record, exc)
        extra[_JSON_KEY] = line
    return "{extra[" + _JSON_KEY + "]}\n"


class _GuardedStream:
    """stdout（或測試的 stream）：寫入出錯時丟掉這一行，不拋出。"""

    def __init__(self, stream: TextIO | None) -> None:
        self.stream = stream

    def __call__(self, message: str) -> None:
        try:
            # 沒有指定 stream 時每次取當下的 sys.stdout（測試會替換它）
            (self.stream or sys.stdout).write(str(message))
        except Exception:
            pass


WRITE_FAILED = "erpcrm：錯誤日誌檔寫不進去（請檢查 APP__LOG_DIR 的掛載與磁碟空間），之後不再提示\n"
_write_failure_reported = False


def _report_write_failure() -> None:
    """錯誤檔寫入失敗：計數（`erpcrm_log_write_failures_total`），每個程序第一次另外在 stderr
    印一行固定訊息（不含紀錄的任何內容）。本身不拋出。"""
    global _write_failure_reported
    try:
        from src.platform import metrics

        metrics.count_log_write_failure()
    except Exception:
        pass
    if _write_failure_reported:
        return
    _write_failure_reported = True
    try:
        sys.stderr.write(WRITE_FAILED)
    except Exception:
        pass


class DailyErrorFile:
    """錯誤檔：`{dir}/errors-{process}-{YYYY-MM-DD}.jsonl`（UTC 日期），換日時刪掉超過保留天數的
    同種程序的檔。寫入出錯（磁碟滿、權限、掛載錯誤）時丟掉這一行並回報（`_report_write_failure`），
    不拋出。"""

    def __init__(self, directory: str, process: str) -> None:
        self.directory = Path(directory)
        self.process = process
        self._day: date | None = None
        self._lock = threading.Lock()

    def path_for(self, day: date) -> Path:
        return self.directory / ERROR_FILE.format(process=self.process, day=day.isoformat())

    def __call__(self, message: str) -> None:
        try:
            today = datetime.now(UTC).date()
            with self._lock:
                if self._day != today:
                    self._day = today
                    self._purge(today)
                with self.path_for(today).open("a", encoding="utf-8") as fh:
                    fh.write(str(message))
        except Exception:
            _report_write_failure()

    def _purge(self, today: date) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        oldest = today - timedelta(days=ERROR_RETENTION_DAYS - 1)
        prefix = f"errors-{self.process}-"
        for path in self.directory.glob(f"{prefix}*.jsonl"):
            try:
                day = date.fromisoformat(path.name[len(prefix) : -len(".jsonl")])
            except ValueError:
                continue
            if day < oldest:
                path.unlink(missing_ok=True)


def _install_std_logging() -> None:
    # 過濾器裝在 logger 上：uvicorn 之後以 dictConfig 設定日誌時只換 handler，不會移除它
    access = logging.getLogger(_ACCESS_LOGGER)
    if not any(isinstance(f, HookTokenFilter) for f in access.filters):
        access.addFilter(HookTokenFilter())
    root = logging.getLogger()
    if not any(isinstance(h, InterceptHandler) for h in root.handlers):
        root.addHandler(InterceptHandler())
    # Python 的 warnings 改記到 logging（`py.warnings`），經過同一層遮蔽。別處（例如測試框架的
    # catch_warnings）換回原本的 showwarning 之後 captureWarnings(True) 不會重裝，先關再開
    if getattr(warnings.showwarning, "__module__", "") != "logging":
        logging.captureWarnings(False)
        logging.captureWarnings(True)
    # uvicorn 啟動時（載入 app 之前）已經裝好自己的 handler：換成轉進 loguru。
    # 沒有 handler 的（測試、`--no-access-log` 關掉的存取日誌）不動
    for name in _UVICORN_LOGGERS:
        std = logging.getLogger(name)
        if std.handlers:
            std.handlers = [InterceptHandler()]
            std.propagate = False


def configure(
    settings: "Settings | None" = None,
    *,
    process: str = "api",
    stream: TextIO | None = None,
) -> None:
    """設定日誌輸出（可重複呼叫，只保留一份）。`process` 是程序種類（api、worker 或 ops）。
    等級沿用 `LOGURU_LEVEL`，預設 DEBUG；`stream` 只給測試攔截輸出。"""
    global _process
    if process not in PROCESSES:
        raise ValueError("process 只能是 api、worker 或 ops")
    _process = process
    _install_std_logging()
    for handler in (_DEFAULT_HANDLER, *_handler_ids):
        try:
            logger.remove(handler)
        except ValueError:
            pass
    _handler_ids.clear()
    common: dict[str, Any] = {
        "format": _format,
        "colorize": False,
        "diagnose": False,
        "backtrace": False,
        # 格式化與寫入都不會拋出；萬一拋出，寧可讓呼叫端看到例外，也不讓 loguru 印出原始紀錄
        "catch": False,
    }
    _handler_ids.append(
        logger.add(_GuardedStream(stream), level=os.environ.get("LOGURU_LEVEL", "DEBUG"), **common)
    )
    log_dir = settings.app.log_dir if settings is not None else None
    if log_dir:
        _handler_ids.append(logger.add(DailyErrorFile(log_dir, process), level="ERROR", **common))
