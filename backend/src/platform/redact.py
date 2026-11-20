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
    values.extend(key.get_secret_value() for key in settings.app.secret_keys_previous)
    values.append(settings.mail.password.get_secret_value())
    values.append(settings.database.password)
    # 監控指標權杖與備份加密金鑰（Task 17、18）
    for optional in (settings.app.metrics_token, settings.app.backup.encryption_key):
        if optional is not None:
            values.append(optional.get_secret_value())
    values.extend(key.get_secret_value() for key in settings.app.backup.previous_keys)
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
# 不用佔位字元替換：受保護的片段（UUID、日期、發票號碼）以切段的方式跳過，輸入內容無法偽造。

PII_MASK = "［已遮蔽］"

# 資料庫錯誤的 DETAIL 行（例如 `Failing row contains (…)` 整列資料、`Key (欄位)=(值)`）：
# 整行換掉，SQLSTATE 類別與限制名稱在第一行，排查用得到的都還在
_DB_DETAIL = re.compile(r"(?i)\b(DETAIL:)[^\n]*")
_FAILING_ROW = re.compile(r"(?i)\b(failing row contains)[^\n]*")
# SQLAlchemy 錯誤附上的 SQL 參數（引擎沒有設定 hide_parameters 時）
_SQL_PARAMETERS = re.compile(r"(?i)(\[parameters:)[^\n]*")
_PG_KEY = re.compile(r"(?i)\b(key\s*\([^)]*\)\s*=\s*\()[^)]*(\))")
# 鍵名含密鑰字眼的「鍵＝值」「鍵: 值」（鍵可以加引號，例如 dict 的 repr）
_SECRET_KEY_VALUE = re.compile(
    r"(?i)(?<![\w.-])([\"']?[\w.-]*(?:password|passwd|pwd|secret|token|key|credential|"
    r"authorization|cookie|signature)[\w.-]*[\"']?)(\s*[=:]\s*)"
    r"(\"[^\"]*\"|'[^']*'|[^\s,;&\"'}\])]+)"
)
_PII_AUTH = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+")
# email（含網址編碼的 `%40`）
_EMAIL = re.compile(r"(?i)[\w.%+-]+(?:@|%40)[a-z0-9-]+(?:\.[a-z0-9-]+)+")

# 不遮蔽的片段：標準寫法的 UUID（各種 id）、ISO 日期、電子發票號碼（2 個大寫字母＋8 碼，公開的
# 單據號碼）。只有這三種固定格式，其他長十六進位字串（權杖）照樣遮蔽
_PROTECTED = re.compile(
    r"((?<![0-9A-Za-z-])[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{12}(?![0-9A-Za-z-])"
    r"|(?<![\d-])(?:19|20)\d{2}-\d{2}-\d{2}(?![\d-])"
    r"|(?<![A-Za-z0-9])[A-Z]{2}-?\d{8}(?!\d))"
)
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
# 權杖：32 碼以上的十六進位（session、csrf、邀請、支援授權、路由碼），與 20 字以上、同時含數字、
# 大寫與小寫的 URL-safe 字串（token_urlsafe）
_HEX_TOKEN = re.compile(r"(?<![0-9A-Za-z_-])[0-9a-fA-F]{32,}(?![0-9A-Za-z_-])")
_URLSAFE_TOKEN = re.compile(
    r"(?<![0-9A-Za-z_-])(?=[0-9A-Za-z_-]*\d)(?=[0-9A-Za-z_-]*[a-z])(?=[0-9A-Za-z_-]*[A-Z])"
    r"[0-9A-Za-z_-]{20,}(?![0-9A-Za-z_-])"
)
# 身分證字號與居留證號（新式第 2 碼 8、9）
_NATIONAL_ID = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][1289]\d{8}(?!\d)")
# 手機：09 開頭或 +886 9 開頭，之後 8 碼（中間可以有 - 或空白）
_MOBILE = re.compile(r"(?<![\d+])(?:\+?886[-\s]?0?|0)9(?:[-\s]?\d){8}(?!\d)")
_LANDLINE = re.compile(
    r"(?<!\d)(?:\(0\d{1,2}\)|0\d{1,2})[-\s]?(?:\d{3,4}[-\s]?\d{4}|\d{6,8})(?!\d)"
)
# 卡號：13–19 碼（可以有空白或 -），Luhn 檢查碼正確才算
_CARD = re.compile(r"(?<![\d.-])\d(?:[ -]?\d){12,18}(?![\d-]|\.\d)")
# 以 - 或空白分組、合計 8 碼以上的數字（銀行帳號、證號）
_DIGIT_GROUPS = re.compile(r"(?<![\d.,-])\d{2,}(?:[- ]\d{2,})+(?![\d-]|\.\d)")
# 8 碼以上的數字；後面接小數點的是金額，不算
_LONG_DIGITS = re.compile(r"(?<![\d.])\d{8,}(?![\d]|\.\d)")
_MIN_DIGITS = 8

# 結構化欄位的鍵名：拆成字詞（`_`、`-`、`.`、空白與大小寫交界）後，任一個字詞是這些時整個遮蔽
_KEY_SPLIT = re.compile(r"[_\-.\s]+|(?<=[a-z0-9])(?=[A-Z])")
_SENSITIVE_TOKENS = frozenset(
    {
        "password", "passwd", "pwd", "pass", "passphrase", "secret", "token", "key", "apikey",
        "credential", "credentials", "authorization", "auth", "cookie", "session", "signature",
        "sig", "csrf", "otp", "totp", "pin", "hash", "iv", "email", "mail", "phone", "mobile",
        "tel", "telephone", "fax", "tax", "national", "address", "addr", "name", "bank",
        "account", "card", "iban", "body", "payload", "query", "carrier", "birthday", "dob",
    }
)  # fmt: skip


def _tax_id_ok(digits: str) -> bool:
    try:
        tax_id.validate(digits)
    except Problem:
        return False
    return True


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2:
            n = n * 2 - 9 if n > 4 else n * 2
        total += n
    return total % 10 == 0


def _compact_date(digits: str) -> bool:
    """開頭 8 碼是 19xx／20xx 的合法日期（例如 20270115、日期加流水號的單號 20270115001）。"""
    if len(digits) > 14 or digits[:2] not in ("19", "20"):
        return False
    month, day = int(digits[4:6]), int(digits[6:8])
    return 1 <= month <= 12 and 1 <= day <= 31


def _long_digits(match: re.Match[str]) -> str:
    digits = match.group(0)
    # 檢查碼正確的 8 碼統一編號保留：統一編號是事業（公司、行號、團體）登記的公開資料，個人的識別
    # 是身分證字號（另一條規則遮蔽）；排查問題時常要用統編對照公司（裁定：照原設計保留）。
    # 檢查碼較弱，約 2 成的任意 8 碼數字也會通過，這是已知的取捨
    if len(digits) == _MIN_DIGITS and _tax_id_ok(digits):
        return digits
    if _compact_date(digits):
        return digits
    return PII_MASK


def _card(match: re.Match[str]) -> str:
    return PII_MASK if _luhn_ok(re.sub(r"\D", "", match.group(0))) else match.group(0)


def _digit_groups(match: re.Match[str]) -> str:
    digits = sum(c.isdigit() for c in match.group(0))
    return PII_MASK if digits >= _MIN_DIGITS else match.group(0)


def _scrub_segment(text: str) -> str:
    text = _HEX_TOKEN.sub(PII_MASK, text)
    text = _URLSAFE_TOKEN.sub(PII_MASK, text)
    text = _NATIONAL_ID.sub(PII_MASK, text)
    text = _MOBILE.sub(PII_MASK, text)
    text = _LANDLINE.sub(PII_MASK, text)
    text = _CARD.sub(_card, text)
    text = _DIGIT_GROUPS.sub(_digit_groups, text)
    return _LONG_DIGITS.sub(_long_digits, text)


def scrub_pii(text: str) -> str:
    """把文字中的個資與密鑰換成 `［已遮蔽］`：email（含 `%40`）、臺灣手機與市話、身分證字號、卡號
    （Luhn）、分組或 8 碼以上的數字（檢查碼正確的統一編號、開頭是日期的數字與金額除外）、權杖
    （32 碼以上十六進位、URL-safe 隨機字串）、`Bearer …`／`Basic …`、名稱含 key／token／secret／
    password 等字眼的「鍵＝值」、網址中的密碼，以及資料庫錯誤的 DETAIL 行與 SQL 參數。
    標準寫法的 UUID、ISO 日期與電子發票號碼不動。"""
    if not text:
        return text
    text = _DB_DETAIL.sub(lambda m: f"{m.group(1)} {PII_MASK}", text)
    text = _FAILING_ROW.sub(lambda m: f"{m.group(1)} {PII_MASK}", text)
    text = _SQL_PARAMETERS.sub(lambda m: f"{m.group(1)} {PII_MASK}]", text)
    text = _PG_KEY.sub(lambda m: f"{m.group(1)}{PII_MASK}{m.group(2)}", text)
    text = _URL_PASSWORD.sub(lambda m: f"{m.group(1)}{PII_MASK}@", text)
    text = _PII_AUTH.sub(lambda m: f"{m.group(1)} {PII_MASK}", text)
    text = _SECRET_KEY_VALUE.sub(lambda m: f"{m.group(1)}{m.group(2)}{PII_MASK}", text)
    text = _EMAIL.sub(PII_MASK, text)
    # 切段：奇數位置是受保護的片段，原樣保留
    parts = _PROTECTED.split(text)
    return "".join(part if i % 2 else _scrub_segment(part) for i, part in enumerate(parts))


def sensitive_key(key: str) -> bool:
    """結構化欄位的鍵名是否屬於個資或密鑰：拆成字詞後比對（`filename` 不算，`file_name` 算）。"""
    return any(t.casefold() in _SENSITIVE_TOKENS for t in _KEY_SPLIT.split(key) if t)


def scrub_field(key: str, value: object) -> object:
    """日誌的一個結構化欄位：敏感鍵名的值不論型別整個遮蔽（標準寫法的 UUID 保留，例如帳號 id）；
    其他鍵的數字、布林與 None 原樣，字串與其他型別以 `scrub_pii` 遮蔽。"""
    if value is None:
        return None
    if sensitive_key(key):
        text_value = str(value)
        return text_value if _UUID.fullmatch(text_value) else PII_MASK
    if isinstance(value, bool | int | float):
        return value
    return scrub_pii(str(value))
