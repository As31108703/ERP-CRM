"""唯一的對稱加密元件（R-F14）：`APP__SECRET_KEY` 經 HKDF-SHA256 以用途（`purpose`）衍生金鑰。

- `encrypt_text`／`decrypt_text`：以衍生金鑰做 Fernet 加解密（TOTP 金鑰、載具號碼…）。
  不同用途的金鑰互不相通：載具號碼用 `b"erpcrm carrier id"`，TOTP 金鑰用 `b"erpcrm totp secret"`。
- `derive_key`：衍生的原始 32 位元組金鑰（給 HMAC 之類的用途，例如備用碼）。

衍生方式（HKDF-SHA256、長度 32、無 salt、`info = purpose`）與改寫前 `auth/totp.py` 相同，
既有的 TOTP 金鑰照樣能解密。錯誤訊息一律不帶任何明文或密文。
"""

import base64

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from src.config.settings import Settings

CARRIER_ID = b"erpcrm carrier id"


class DecryptError(RuntimeError):
    """密文無法解開（`APP__SECRET_KEY` 換過、用途不同或資料毀損）。"""


def derive_key(settings: Settings, purpose: bytes) -> bytes:
    secret = settings.app.secret_key
    if secret is None or not secret.get_secret_value():
        raise RuntimeError("正式模式缺少 APP__SECRET_KEY")
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=purpose).derive(
        secret.get_secret_value().encode("utf-8")
    )


def _fernet(settings: Settings, purpose: bytes) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(derive_key(settings, purpose)))


def encrypt_text(settings: Settings, purpose: bytes, plaintext: str) -> str:
    return _fernet(settings, purpose).encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_text(settings: Settings, purpose: bytes, token: str) -> str:
    try:
        return _fernet(settings, purpose).decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError, ValueError):
        raise DecryptError("無法解密，APP__SECRET_KEY 可能已更換") from None
