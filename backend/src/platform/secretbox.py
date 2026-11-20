"""唯一的對稱加密元件（R-F14）：`APP__SECRET_KEY` 經 HKDF-SHA256 以用途（`purpose`）衍生金鑰。

- `encrypt_text`／`decrypt_text`：以衍生金鑰做 Fernet 加解密（TOTP 金鑰、載具號碼…）。
  不同用途的金鑰互不相通：載具號碼用 `b"erpcrm carrier id"`，TOTP 金鑰用 `b"erpcrm totp secret"`。
- `derive_key`：衍生的原始 32 位元組金鑰（給 HMAC 之類的用途，例如備用碼）。
- `encrypt_bound`／`decrypt_bound`：同一把衍生金鑰加密 `{"b": bind, "v": plaintext}`，解開後
  綁定字串不符拋 `BindingMismatch`（憑證保管庫以 `[公司, 憑證 id, 種類, 識別]` 綁定，
  把甲列的密文搬到乙列就解不開；設計稿的 AES-GCM 附加資料以這個綁定達成同樣效果）。

衍生方式（HKDF-SHA256、長度 32、無 salt、`info = purpose`）與改寫前 `auth/totp.py` 相同，
既有的 TOTP 金鑰照樣能解密。錯誤訊息一律不帶任何明文或密文。

金鑰輪換（子專案 6 Task 19）：
- `keys(settings)`：目前的 `APP__SECRET_KEY` 在前，接著 `APP__SECRET_KEYS_PREVIOUS`；加密只用
  目前的金鑰，解密以 `MultiFernet` 依序試全部金鑰（`derive_keys` 給 HMAC 用途逐把比對）。
- `rotate_text`：以任何一把解開、改用目前的金鑰重新加密（`MultiFernet.rotate`）；
  `is_current`：只用目前的金鑰就能解開。
- 加密欄位盤點：各模組在自己的加密程式旁以 `register_column(EncryptedColumn(...))` 登記；
  `python -m src.cli rotate-secret`（`modules/ops/rotate.py`）依登記逐列重新加密。資料庫裡
  名稱以 `_enc` 結尾或名為 `ciphertext` 的欄位都必須登記（`tests/launch/test_rotate_secret.py`）。
"""

import base64
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from src.config.settings import Settings

CARRIER_ID = b"erpcrm carrier id"


class DecryptError(RuntimeError):
    """密文無法解開（`APP__SECRET_KEY` 換過、用途不同或資料毀損）。"""


class BindingMismatch(DecryptError):
    """密文能解開，但綁定的對象不是這一列（例如密文被搬到別家公司或別的憑證）。"""


def keys(settings: Settings) -> list[bytes]:
    """所有金鑰的原始位元組：目前的 `APP__SECRET_KEY` 在前，接著 `APP__SECRET_KEYS_PREVIOUS`
    （依設定的順序，重複的略過）。沒有目前的金鑰時拋 RuntimeError（訊息不帶值）。"""
    secret = settings.app.secret_key
    if secret is None or not secret.get_secret_value():
        raise RuntimeError("正式模式缺少 APP__SECRET_KEY")
    out = [secret.get_secret_value().encode("utf-8")]
    for previous in settings.app.secret_keys_previous:
        value = previous.get_secret_value().encode("utf-8")
        if value and value not in out:
            out.append(value)
    return out


def _derive(key: bytes, purpose: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=purpose).derive(key)


def derive_key(settings: Settings, purpose: bytes) -> bytes:
    """目前金鑰衍生的原始 32 位元組金鑰（產生新的 HMAC 用）。"""
    return _derive(keys(settings)[0], purpose)


# 金鑰指紋的用途：指紋是衍生值的前 8 位元組，不能反推金鑰，也與任何加密用途不同
_KEY_ID_PURPOSE = b"erpcrm key id"


def key_id(settings: Settings) -> str:
    """目前金鑰的指紋（16 個十六進位字元）。記在以金鑰計算、無法重新加密的資料旁（備用碼），
    換了金鑰指紋就不同，不必由人維護版本號。"""
    return _derive(keys(settings)[0], _KEY_ID_PURPOSE)[:8].hex()


def derive_keys(settings: Settings, purpose: bytes) -> list[bytes]:
    """每一把金鑰衍生的原始金鑰，目前的在前（驗證 HMAC 時逐把比對）。"""
    return [_derive(key, purpose) for key in keys(settings)]


def _fernet(settings: Settings, purpose: bytes) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(derive_key(settings, purpose)))


def _multi(settings: Settings, purpose: bytes) -> MultiFernet:
    return MultiFernet(
        [Fernet(base64.urlsafe_b64encode(key)) for key in derive_keys(settings, purpose)]
    )


def encrypt_text(settings: Settings, purpose: bytes, plaintext: str) -> str:
    return _fernet(settings, purpose).encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_text(settings: Settings, purpose: bytes, token: str) -> str:
    plaintext: str | None = None
    try:
        plaintext = _multi(settings, purpose).decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError, ValueError):
        plaintext = None
    # 在 except 區塊外拋出：`__context__` 不會留下帶著解密位元組的 UnicodeDecodeError
    if plaintext is None:
        raise DecryptError("無法解密，APP__SECRET_KEY 可能已更換")
    return plaintext


def is_current(settings: Settings, purpose: bytes, token: str) -> bool:
    """只用目前的金鑰就能解開（已經是目前的金鑰加密的）。"""
    ok = False
    try:
        _fernet(settings, purpose).decrypt(token.encode("ascii"))
        ok = True
    except (InvalidToken, UnicodeError, ValueError):
        ok = False
    return ok


def rotate_text(settings: Settings, purpose: bytes, token: str) -> str:
    """以任何一把金鑰解開、改用目前的金鑰重新加密（`MultiFernet.rotate`，內容不變）。
    解不開時拋 `DecryptError`（訊息不帶值）。"""
    rotated: str | None = None
    try:
        rotated = _multi(settings, purpose).rotate(token.encode("ascii")).decode("ascii")
    except (InvalidToken, UnicodeError, ValueError):
        rotated = None
    if rotated is None:
        raise DecryptError("無法解密，APP__SECRET_KEY 可能已更換")
    return rotated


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


# --- 加密欄位盤點 --------------------------------------------------------------------------


@dataclass(frozen=True)
class EncryptedColumn:
    """一個以 `secretbox` 加密的欄位。

    - `purpose`：加密用途（衍生金鑰的 `info`）；
    - `bind`：以 `encrypt_bound` 綁定時，從資料列（`RowMapping`）算出綁定字串；輪換前先確認
      綁定相符，不符的列不動、計入「解不開」；
    - `json_key`：密文放在 JSONB 欄位 `column` 的這個鍵（例如發票請求的 `content`）。

    哪一把金鑰加密的由密文本身判斷（`is_current`），不另外記版本。"""

    table: str
    column: str
    purpose: bytes
    bind: Callable[[Mapping[str, Any]], str] | None = None
    json_key: str | None = None

    @property
    def label(self) -> str:
        base = f"{self.table}.{self.column}"
        return f"{base}->{self.json_key}" if self.json_key else base


_COLUMNS: dict[tuple[str, str, str | None], EncryptedColumn] = {}


def register_column(col: EncryptedColumn) -> None:
    """登記一個加密欄位（各模組在匯入時、加密程式旁呼叫）。同一欄位重複登記時取代。"""
    _COLUMNS[(col.table, col.column, col.json_key)] = col


def registered_columns() -> list[EncryptedColumn]:
    return sorted(_COLUMNS.values(), key=lambda c: (c.table, c.column, c.json_key or ""))
