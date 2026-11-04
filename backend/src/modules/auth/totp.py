"""兩步驟驗證：RFC 6238 TOTP（30 秒一期、前後各容許一期）與一次性備用碼。

- TOTP 金鑰以 `APP__SECRET_KEY` 經 HKDF 衍生的 Fernet 金鑰加密後存進資料庫；
- 備用碼以另一把衍生金鑰做 HMAC-SHA256 後儲存，拿到資料庫但沒有 `APP__SECRET_KEY`
  的人無法離線猜出備用碼；
- 用過的 TOTP 時間步記在 `account.totp_last_step`，同一組碼不能重複使用。
"""

import base64
import hashlib
import hmac
import re
import secrets
from datetime import datetime

import pyotp
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from src.config.settings import Settings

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


def _derive(settings: Settings, info: bytes) -> bytes:
    secret = settings.app.secret_key
    if secret is None or not secret.get_secret_value():
        raise RuntimeError("正式模式缺少 APP__SECRET_KEY")
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(
        secret.get_secret_value().encode("utf-8")
    )


def _fernet(settings: Settings) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(_derive(settings, b"erpcrm totp secret")))


def new_secret() -> str:
    return pyotp.random_base32()


def encrypt_secret(settings: Settings, secret: str) -> str:
    return _fernet(settings).encrypt(secret.encode("ascii")).decode("ascii")


def decrypt_secret(settings: Settings, enc: str) -> str:
    try:
        return _fernet(settings).decrypt(enc.encode("ascii")).decode("ascii")
    except InvalidToken:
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


def hash_backup_code(settings: Settings, code: str) -> str:
    normalized = _SEPARATORS.sub("", code).casefold()
    key = _derive(settings, b"erpcrm backup code")
    return hmac.new(key, normalized.encode("utf-8"), hashlib.sha256).hexdigest()


def take_backup_code(settings: Settings, hashes_: list[str], code: str) -> list[str] | None:
    """code 是尚未用過的備用碼時，回傳移除它之後的清單；否則 None。"""
    digest = hash_backup_code(settings, code)
    found = None
    for stored in hashes_:
        if hmac.compare_digest(stored, digest):
            found = stored
    if found is None:
        return None
    return [h for h in hashes_ if h != found]
