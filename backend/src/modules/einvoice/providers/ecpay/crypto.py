"""綠界電子發票 `Data` 欄位的加解密（附錄「參數加密方式說明」，見 `client.py` 的查證紀錄）。

加密：JSON（緊湊格式、保留中文）→ URL encode（`quote_plus`：空白變 `+`，與 PHP `urlencode`
／.NET `HttpUtility.UrlEncode` 相容）→ AES-128-CBC、PKCS7 填充（金鑰 HashKey、IV HashIV，
各 16 字元）→ Base64。解密反過來：Base64 → AES 解密 → URL decode → JSON。

文件附的範例（測試環境公開的 HashKey／HashIV）在 `test_ecpay_crypto.py` 逐字比對。
錯誤一律拋 `ValueError`，訊息不帶任何金鑰或內容。
"""

import base64
import binascii
import json
from typing import Any
from urllib.parse import quote_plus, unquote_plus

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

KEY_BYTES = 16
_BLOCK_BITS = 128


def _cipher(hash_key: str, hash_iv: str) -> Cipher:
    key = hash_key.encode()
    iv = hash_iv.encode()
    if len(key) != KEY_BYTES or len(iv) != KEY_BYTES:
        raise ValueError("綠界 HashKey 與 HashIV 都必須是 16 個字元")
    return Cipher(algorithms.AES(key), modes.CBC(iv))


def encrypt_data(data: dict[str, Any], hash_key: str, hash_iv: str) -> str:
    plain = quote_plus(json.dumps(data, ensure_ascii=False, separators=(",", ":"))).encode()
    padder = padding.PKCS7(_BLOCK_BITS).padder()
    padded = padder.update(plain) + padder.finalize()
    encryptor = _cipher(hash_key, hash_iv).encryptor()
    return base64.b64encode(encryptor.update(padded) + encryptor.finalize()).decode("ascii")


def decrypt_data(token: str, hash_key: str, hash_iv: str) -> dict[str, Any]:
    cipher = _cipher(hash_key, hash_iv)
    result: Any = None
    try:
        raw = base64.b64decode(token, validate=True)
        decryptor = cipher.decryptor()
        padded = decryptor.update(raw) + decryptor.finalize()
        unpadder = padding.PKCS7(_BLOCK_BITS).unpadder()
        plain = unpadder.update(padded) + unpadder.finalize()
        result = json.loads(unquote_plus(plain.decode()))
    except (binascii.Error, ValueError, TypeError):
        result = None
    # 在 except 區塊外拋出：例外鏈不留下解到一半的內容
    if not isinstance(result, dict):
        raise ValueError("無法解開綠界的 Data")
    return result
