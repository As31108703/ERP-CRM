"""寫進資料庫或日誌的錯誤訊息：先遮蔽密鑰再截斷（子專案 2 §5.18 的 `last_error`、讀取方失敗紀錄）。

遮蔽兩種來源，都是通用規則，不維護個別錯誤的清單：
- 設定中的密鑰值（`APP__SECRET_KEY`、寄信與資料庫密碼），出現在訊息任何位置都換成 `***`；
- 常見的寫法：`password=…`、`api_key: …`、`token=…` 這類「名稱含密鑰字眼的鍵＝值」、
  `Bearer …`／`Basic …`，以及連線字串 `scheme://user:密碼@host` 的密碼。
"""

import re
from collections.abc import Iterable

from src.config.settings import Settings
from src.core.problem import Problem
from src.modules.company import tax_id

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


# --- 日誌去個資（子專案 6 Task 17）-------------------------------------------------------
#
# 日誌（`core/logs` 的 JSON 輸出）寫出前一律經過這一層：訊息與例外訊息以 `scrub_pii` 依值的樣式
# 遮蔽，結構化欄位另外依鍵名遮蔽（`scrub_field`）。都是通用的機械規則，不維護個別欄位或錯誤的清單。

PII_MASK = "［已遮蔽］"

# 不是個資、不能被數字規則誤遮的識別碼：UUID 與 32 碼以上的十六進位字串（請求 id、雜湊）
_OPAQUE_ID = re.compile(
    r"(?i)(?<![0-9a-f-])(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"|[0-9a-f]{32,})(?![0-9a-f-])"
)
_UUID = re.compile(r"(?i)[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_PLACEHOLDER = re.compile("\x00(\\d+)\x00")
# PostgreSQL 唯一鍵等錯誤的 `Key (欄位)=(值)`：值換掉，欄位名稱保留
_PG_KEY = re.compile(r"(?i)\b(key\s*\([^)]*\)\s*=\s*\()[^)]*(\))")
# 鍵名含密鑰字眼的「鍵＝值」「鍵: 值」（鍵可以加引號，例如 dict 的 repr）
_SECRET_KEY_VALUE = re.compile(
    r"(?i)(?<![\w.-])([\"']?[\w.-]*(?:password|passwd|pwd|secret|token|key|credential|"
    r"authorization|cookie|signature)[\w.-]*[\"']?)(\s*[=:]\s*)"
    r"(\"[^\"]*\"|'[^']*'|[^\s,;&\"'}\])]+)"
)
_PII_AUTH = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+")
_EMAIL = re.compile(r"[\w.%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
# 身分證字號與居留證號（新式第 2 碼 8、9）
_NATIONAL_ID = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][1289]\d{8}(?!\d)")
_MOBILE = re.compile(r"(?<![\d+])(?:\+?886[-\s]?|0)9\d{2}[-\s]?\d{3}[-\s]?\d{3}(?!\d)")
_LANDLINE = re.compile(
    r"(?<!\d)(?:\(0\d{1,2}\)|0\d{1,2})[-\s]?(?:\d{3,4}[-\s]?\d{4}|\d{6,8})(?!\d)"
)
_LONG_DIGITS = re.compile(r"(?<!\d)\d{8,}(?!\d)")

# 結構化欄位的鍵名含這些字眼時，值整個遮蔽（UUID 值例外：帳號 id 之類的識別碼不是個資）
_SENSITIVE_KEY = re.compile(
    r"(?i)password|passwd|pwd|secret|token|key|credential|authorization|cookie|session|"
    r"signature|e-?mail|phone|mobile|tel|fax|tax|national|address|addr|name|bank|account|"
    r"card|body|payload|query|carrier"
)


def _tax_id_ok(digits: str) -> bool:
    try:
        tax_id.validate(digits)
    except Problem:
        return False
    return True


def _long_digits(match: re.Match[str]) -> str:
    digits = match.group(0)
    # 檢查碼正確的 8 碼統一編號是公司的公開資料，保留（排查問題時有用）
    if len(digits) == 8 and _tax_id_ok(digits):
        return digits
    return PII_MASK


def scrub_pii(text: str) -> str:
    """把文字中的個資與密鑰換成 `［已遮蔽］`：email、臺灣手機、市話、身分證字號、8 碼以上的數字
    （檢查碼正確的 8 碼統一編號除外）、`Bearer …`／`Basic …`、名稱含 key／token／secret／password
    等字眼的「鍵＝值」，以及 PostgreSQL 錯誤的 `Key (欄位)=(值)`。UUID 與長十六進位識別碼不動。"""
    if not text:
        return text
    kept: list[str] = []

    def hold(match: re.Match[str]) -> str:
        kept.append(match.group(0))
        return f"\x00{len(kept) - 1}\x00"

    text = _PG_KEY.sub(lambda m: f"{m.group(1)}{PII_MASK}{m.group(2)}", text)
    text = _PII_AUTH.sub(lambda m: f"{m.group(1)} {PII_MASK}", text)
    text = _SECRET_KEY_VALUE.sub(lambda m: f"{m.group(1)}{m.group(2)}{PII_MASK}", text)
    text = _EMAIL.sub(PII_MASK, text)
    text = _OPAQUE_ID.sub(hold, text)
    text = _NATIONAL_ID.sub(PII_MASK, text)
    text = _MOBILE.sub(PII_MASK, text)
    text = _LANDLINE.sub(PII_MASK, text)
    text = _LONG_DIGITS.sub(_long_digits, text)
    return _PLACEHOLDER.sub(lambda m: kept[int(m.group(1))], text) if kept else text


def sensitive_key(key: str) -> bool:
    """結構化欄位的鍵名是否屬於個資或密鑰（依字眼判斷）。"""
    return _SENSITIVE_KEY.search(key) is not None


def scrub_field(key: str, value: object) -> object:
    """日誌的一個結構化欄位：敏感鍵名的值整個遮蔽（UUID 值保留），其他字串以 `scrub_pii` 遮蔽；
    數字、布林與 None 原樣，其他型別轉成字串再遮蔽。"""
    if value is None or isinstance(value, bool | int | float):
        return value
    text_value = str(value)
    if sensitive_key(key):
        return text_value if _UUID.fullmatch(text_value) else PII_MASK
    return scrub_pii(text_value)
