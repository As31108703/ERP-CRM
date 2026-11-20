"""兩步驟驗證：RFC 6238 TOTP（30 秒一期、前後各容許一期）與一次性備用碼。

- TOTP 金鑰以 `platform/secretbox`（`APP__SECRET_KEY` 經 HKDF 衍生的 Fernet 金鑰）加密後
  存進資料庫；
- 備用碼以另一把衍生金鑰做 HMAC-SHA256 後儲存，拿到資料庫但沒有 `APP__SECRET_KEY`
  的人無法離線猜出備用碼；
- 用過的 TOTP 時間步記在 `account.totp_last_step`，同一組碼不能重複使用。
- 金鑰輪換（子專案 6 Task 19）：解密與備用碼比對依序試目前與舊的金鑰
  （`APP__SECRET_KEYS_PREVIOUS`）；產生備用碼時記下 `APP__SECRET_KEY_VERSION`
  （`account.backup_codes_key_version`），`rotate-secret` 據此統計仍以舊金鑰驗證的帳號。
"""

import hashlib
import hmac
import re
import secrets
from datetime import datetime

import pyotp

from src.config.settings import Settings
from src.platform import secretbox

ISSUER = "星軌 ERP-CRM"
INTERVAL = 30
VALID_WINDOW = 1
BACKUP_CODE_COUNT = 10
# 去掉容易混淆的 0/o、1/l/i
_BACKUP_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
_BACKUP_HALF = 5
_CODE_RE = re.compile(r"[0-9]{6}", re.ASCII)
# 備用碼的寬鬆比對：去除空白與連字號、不分大小寫
_SEPARATORS = re.compile(r"[\s-]+")


_TOTP_PURPOSE = b"erpcrm totp secret"
_BACKUP_PURPOSE = b"erpcrm backup code"

secretbox.register_column(
    secretbox.EncryptedColumn(table="account", column="totp_secret_enc", purpose=_TOTP_PURPOSE)
)


def new_secret() -> str:
    return pyotp.random_base32()


def encrypt_secret(settings: Settings, secret: str) -> str:
    return secretbox.encrypt_text(settings, _TOTP_PURPOSE, secret)


def decrypt_secret(settings: Settings, enc: str) -> str:
    try:
        return secretbox.decrypt_text(settings, _TOTP_PURPOSE, enc)
    except secretbox.DecryptError:
        # APP__SECRET_KEY 換過或資料毀損；訊息不帶任何值
        raise RuntimeError("TOTP 金鑰無法解密，APP__SECRET_KEY 可能已更換") from None


def provisioning_uri(secret: str, email: str) -> str:
    return pyotp.TOTP(secret, interval=INTERVAL).provisioning_uri(name=email, issuer_name=ISSUER)


def is_code_format(code: str) -> bool:
    return _CODE_RE.fullmatch(code) is not None


def match_step(secret: str, code: str, now: datetime, last_step: int | None) -> int | None:
    """code 符合目前或前後一期、且時間步晚於上次用過的時間步時，回傳該時間步；否則 None。"""
    if not is_code_format(code):
        return None
    totp = pyotp.TOTP(secret, interval=INTERVAL)
    current = totp.timecode(now)
    matched = None
    for step in range(current - VALID_WINDOW, current + VALID_WINDOW + 1):
        expected = totp.generate_otp(step)
        # 每一期都比對完，不因提早命中而改變耗時
        if hmac.compare_digest(expected.encode("ascii"), code.encode("ascii")):
            matched = step
    if matched is None or (last_step is not None and matched <= last_step):
        return None
    return matched


def new_backup_codes() -> list[str]:
    def one() -> str:
        chars = "".join(secrets.choice(_BACKUP_ALPHABET) for _ in range(_BACKUP_HALF * 2))
        return f"{chars[:_BACKUP_HALF]}-{chars[_BACKUP_HALF:]}"

    codes: set[str] = set()
    while len(codes) < BACKUP_CODE_COUNT:
        codes.add(one())
    return sorted(codes)


def _digest(key: bytes, code: str) -> str:
    normalized = _SEPARATORS.sub("", code).casefold()
    return hmac.new(key, normalized.encode("utf-8"), hashlib.sha256).hexdigest()


def hash_backup_code(settings: Settings, code: str) -> str:
    """以目前的金鑰計算（產生新的備用碼時用）。"""
    return _digest(secretbox.derive_key(settings, _BACKUP_PURPOSE), code)


def take_backup_code(settings: Settings, hashes_: list[str], code: str) -> list[str] | None:
    """code 是尚未用過的備用碼時，回傳移除它之後的清單；否則 None。目前與舊的金鑰都試
    （輪換金鑰後，使用者重新產生備用碼之前，舊金鑰算出的備用碼照樣能用）。"""
    digests = [_digest(key, code) for key in secretbox.derive_keys(settings, _BACKUP_PURPOSE)]
    found = None
    # 每一組都比對完，不因提早命中而改變耗時
    for stored in hashes_:
        for digest in digests:
            if hmac.compare_digest(stored, digest):
                found = stored
    if found is None:
        return None
    return [h for h in hashes_ if h != found]
