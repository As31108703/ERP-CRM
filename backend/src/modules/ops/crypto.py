"""備份檔加密（子專案 6 Task 18）：AES-256-GCM 分塊格式。

檔案格式：
- 檔頭 `b"ERPCRMBK1"`；
- 之後每塊明文最多 1 MiB：`nonce(12) + len(4, big-endian) + ciphertext + tag(16)`，`len` 是這一塊
  密文（不含 tag）的位元組數；
- 每塊的附加驗證資料（AAD）是「檔頭 + 塊序號（8 位元組，big-endian）+ 是否最後一塊（1 位元組）」：
  塊被調換順序、刪掉、重複，或檔案在最後一塊之前被截斷，解密都會失敗。空檔案也有一塊（長度 0、
  最後一塊）。

金鑰以 HKDF-SHA256（`info=b"erpcrm backup"`）由 `APP__BACKUP__ENCRYPTION_KEY` 衍生；每塊的 nonce
隨機產生。寫入先寫到暫存檔（同目錄、權限 0600），完成才改名，失敗時不留下寫了一半的檔案。
錯誤訊息不含金鑰或檔案內容。
"""

import io
import os
import struct
from pathlib import Path
from typing import BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from pydantic import SecretStr

MAGIC = b"ERPCRMBK1"
CHUNK = 1024 * 1024
NONCE_BYTES = 12
TAG_BYTES = 16
HKDF_INFO = b"erpcrm backup"
_LEN = struct.Struct(">I")
_INDEX = struct.Struct(">Q")

Key = str | SecretStr


class BackupCryptoError(Exception):
    """解密失敗（金鑰不符、檔案損壞或被截斷、不是加密的備份檔）。訊息不含金鑰或內容。"""


def derive_key(key: Key) -> bytes:
    """由設定的金鑰字串衍生 32 位元組的 AES 金鑰。"""
    secret = key.get_secret_value() if isinstance(key, SecretStr) else key
    if not secret:
        raise BackupCryptoError("沒有設定備份加密金鑰（APP__BACKUP__ENCRYPTION_KEY）")
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=HKDF_INFO).derive(
        secret.encode("utf-8")
    )


def _aad(index: int, final: bool) -> bytes:
    return MAGIC + _INDEX.pack(index) + (b"\x01" if final else b"\x00")


def _open_private(path: Path) -> BinaryIO:
    """建立（覆寫）只有擁有者能讀寫的檔案。"""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    return os.fdopen(fd, "wb")


def _part(dst: Path) -> Path:
    return dst.with_name(dst.name + ".part")


def encrypt_file(src: Path, dst: Path, key: Key) -> None:
    """把 `src` 加密寫到 `dst`。"""
    aes = AESGCM(derive_key(key))
    part = _part(dst)
    try:
        with src.open("rb") as fin, _open_private(part) as fout:
            fout.write(MAGIC)
            index = 0
            current = fin.read(CHUNK)
            while True:
                following = fin.read(CHUNK)
                final = not following
                nonce = os.urandom(NONCE_BYTES)
                sealed = aes.encrypt(nonce, current, _aad(index, final))
                fout.write(nonce + _LEN.pack(len(sealed) - TAG_BYTES) + sealed)
                if final:
                    break
                current = following
                index += 1
        part.replace(dst)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def _read_exact(fin: io.BufferedReader, size: int) -> bytes:
    data = fin.read(size)
    if len(data) != size:
        raise BackupCryptoError("備份檔不完整（檔案被截斷）")
    return data


def decrypt_file(src: Path, dst: Path, key: Key) -> None:
    """把加密的備份 `src` 解密寫到 `dst`（權限 0600）；失敗時拋 BackupCryptoError，不留下 `dst`。"""
    aes = AESGCM(derive_key(key))
    part = _part(dst)
    try:
        with src.open("rb") as fin, _open_private(part) as fout:
            if fin.read(len(MAGIC)) != MAGIC:
                raise BackupCryptoError("這不是加密的備份檔")
            index = 0
            while True:
                head = _read_exact(fin, NONCE_BYTES + _LEN.size)
                nonce = head[:NONCE_BYTES]
                (length,) = _LEN.unpack(head[NONCE_BYTES:])
                if length > CHUNK:
                    raise BackupCryptoError("備份檔損壞")
                sealed = _read_exact(fin, length + TAG_BYTES)
                # 後面沒有資料了才是最後一塊（截斷或多出資料時 AAD 不符，解密失敗）
                final = fin.peek(1)[:1] == b""
                try:
                    plain = aes.decrypt(nonce, sealed, _aad(index, final))
                except InvalidTag:
                    raise BackupCryptoError(
                        "無法解密備份檔：金鑰不符，或檔案損壞、被修改"
                    ) from None
                fout.write(plain)
                if final:
                    break
                index += 1
        part.replace(dst)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
