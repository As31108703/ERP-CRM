"""寫進資料庫或日誌的錯誤訊息：先遮蔽密鑰再截斷（子專案 2 §5.18 的 `last_error`、讀取方失敗紀錄）。

遮蔽兩種來源，都是通用規則，不維護個別錯誤的清單：
- 設定中的密鑰值（`APP__SECRET_KEY`、`APP__SECRET_KEYS_PREVIOUS`、寄信與資料庫密碼），出現在
  訊息任何位置都換成 `***`；
- 常見的寫法：`password=…`、`api_key: …`、`token=…` 這類「名稱含密鑰字眼的鍵＝值」、
  `Bearer …`／`Basic …`，以及連線字串 `scheme://user:密碼@host` 的密碼。
"""

import re
from collections.abc import Iterable

from src.config.settings import Settings

ERROR_MAX = 512
MASK = "***"
# 太短的值（例如空字串、測試用的 1–3 字）不當成密鑰，避免把一般文字整片遮掉
_MIN_SECRET = 4

_KEY_VALUE = re.compile(
    r"(?i)\b([\w.-]*(?:password|passwd|pwd|secret|token|api[_-]?key|apikey|credential|"
    r"private[_-]?key|authorization)[\w.-]*)(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;&]+)"
)
_AUTH_SCHEME = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+")
_URL_PASSWORD = re.compile(r"(://[^:/@\s]+:)[^@\s]+@")


def settings_secrets(settings: Settings | None) -> list[str]:
    """設定中的密鑰值（空值略過）。"""
    if settings is None:
        return []
    values: list[str] = []
    if settings.app.secret_key is not None:
        values.append(settings.app.secret_key.get_secret_value())
    values.extend(key.get_secret_value() for key in settings.app.secret_keys_previous)
    values.append(settings.mail.password.get_secret_value())
    values.append(settings.database.password)
    return [v for v in values if len(v) >= _MIN_SECRET]


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    # 長的先換，避免較短的密鑰是較長密鑰的一部分時留下片段
    for secret in sorted({s for s in secrets if len(s) >= _MIN_SECRET}, key=len, reverse=True):
        text = text.replace(secret, MASK)
    text = _KEY_VALUE.sub(lambda m: f"{m.group(1)}{m.group(2)}{MASK}", text)
    text = _AUTH_SCHEME.sub(lambda m: f"{m.group(1)} {MASK}", text)
    return _URL_PASSWORD.sub(lambda m: f"{m.group(1)}{MASK}@", text)


def error_text(exc: BaseException, settings: Settings | None = None, limit: int = ERROR_MAX) -> str:
    """例外的類型與訊息：先遮蔽密鑰再截斷到 `limit` 字。"""
    message = str(exc)
    raw = f"{type(exc).__name__}: {message}" if message else type(exc).__name__
    return redact(raw, settings_secrets(settings))[:limit]
