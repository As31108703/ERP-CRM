"""唯一的對稱加密元件（R-F14）：`APP__SECRET_KEY` 經 HKDF-SHA256 以用途（`purpose`）衍生金鑰。

- `encrypt_text`／`decrypt_text`：以衍生金鑰做 Fernet 加解密（TOTP 金鑰、載具號碼…）。
  不同用途的金鑰互不相通：載具號碼用 `b"erpcrm carrier id"`，TOTP 金鑰用 `b"erpcrm totp secret"`。
- `derive_key`：衍生的原始 32 位元組金鑰（給 HMAC 之類的用途，例如備用碼）。
- `encrypt_bound`／`decrypt_bound`：同一把衍生金鑰加密 `{"b": bind, "v": plaintext}`，解開後
  綁定字串不符拋 `BindingMismatch`（憑證保管庫以 `[公司, 憑證 id, 種類, 識別]` 綁定，
  把甲列的密文搬到乙列就解不開；設計稿的 AES-GCM 附加資料以這個綁定達成同樣效果）。

衍生方式（HKDF-SHA256、長度 32、無 salt、`info = purpose`）與改寫前 `auth/totp.py` 相同，
既有的 TOTP 金鑰照樣能解密。錯誤訊息一律不帶任何明文或密文。
"""

import base64
import json

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from src.config.settings import Settings

CARRIER_ID = b"erpcrm carrier id"


class DecryptError(RuntimeError):
    """密文無法解開（`APP__SECRET_KEY` 換過、用途不同或資料毀損）。"""


class BindingMismatch(DecryptError):
    """密文能解開，但綁定的對象不是這一列（例如密文被搬到別家公司或別的憑證）。"""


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
    plaintext: str | None = None
    try:
        plaintext = _fernet(settings, purpose).decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError, ValueError):
        plaintext = None
    # 在 except 區塊外拋出：`__context__` 不會留下帶著解密位元組的 UnicodeDecodeError
    if plaintext is None:
        raise DecryptError("無法解密，APP__SECRET_KEY 可能已更換")
    return plaintext


def encrypt_bound(settings: Settings, purpose: bytes, plaintext: str, *, bind: str) -> str:
    payload = json.dumps({"b": bind, "v": plaintext}, ensure_ascii=False, separators=(",", ":"))
    return encrypt_text(settings, purpose, payload)


def decrypt_bound(settings: Settings, purpose: bytes, token: str, *, bind: str) -> str:
    raw = decrypt_text(settings, purpose, token)
    data: object = None
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    # 在 except 區塊外拋出：`__context__` 不會留下帶著解密內容的 JSON 錯誤
    if not isinstance(data, dict) or not isinstance(data.get("v"), str):
        raise DecryptError("無法解密，資料格式不符")
    if data.get("b") != bind:
        raise BindingMismatch("密文不屬於這筆資料")
    return data["v"]
