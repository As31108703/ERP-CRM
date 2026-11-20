"""備份檔加密（子專案 6 Task 18）：AES-256-GCM 分塊格式。

檔案格式：
- 檔頭 `b"ERPCRMBK1"`，接著 8 位元組的金鑰指紋（`fingerprint`，由金鑰另外以 HKDF 衍生，
  不能反推金鑰）；
- 之後每塊明文最多 1 MiB：`nonce(12) + len(4, big-endian) + ciphertext + tag(16)`，`len` 是這一塊
  密文（不含 tag）的位元組數；
- 每塊的附加驗證資料（AAD）是「檔頭 + 指紋 + 塊序號（8 位元組，big-endian）+ 是否最後一塊
  （1 位元組）」：塊被調換順序、刪掉、重複，或檔案在最後一塊之前被截斷，解密都會失敗。空檔案也有
  一塊（長度 0、最後一塊）。

金鑰以 HKDF-SHA256（`info=b"erpcrm backup"`）由 `APP__BACKUP__ENCRYPTION_KEY` 衍生；每塊的 nonce
隨機產生。解密時依檔頭的指紋，從目前的金鑰與 `APP__BACKUP__PREVIOUS_KEYS` 找出對應的那一把；
都不符時的錯誤訊息只列指紋，不含金鑰。

寫入先寫到暫存檔（同目錄、權限 0600），寫完 fsync 才改名（目錄也 fsync），失敗時不留下寫了一半的
檔案。錯誤訊息不含金鑰或檔案內容。
"""

import io
import os
import struct
from collections.abc import Sequence
from pathlib import Path
from typing import BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from pydantic import SecretStr

MAGIC = b"ERPCRMBK1"
FINGERPRINT_BYTES = 8
CHUNK = 1024 * 1024
NONCE_BYTES = 12
TAG_BYTES = 16
HKDF_INFO = b"erpcrm backup"
_FINGERPRINT_INFO = b"erpcrm backup key id"
_LEN = struct.Struct(">I")
_INDEX = struct.Struct(">Q")

Key = str | SecretStr


class BackupCryptoError(Exception):
    """解密失敗（金鑰不符、檔案損壞或被截斷、不是加密的備份檔）。訊息不含金鑰或內容。"""


def _secret(key: Key) -> bytes:
    secret = key.get_secret_value() if isinstance(key, SecretStr) else key
    if not secret:
        raise BackupCryptoError("沒有設定備份加密金鑰（APP__BACKUP__ENCRYPTION_KEY）")
    return secret.encode("utf-8")


def _hkdf(key: Key, info: bytes, length: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=None, info=info).derive(_secret(key))


def derive_key(key: Key) -> bytes:
    """由設定的金鑰字串衍生 32 位元組的 AES 金鑰。"""
    return _hkdf(key, HKDF_INFO, 32)


def fingerprint(key: Key) -> str:
    """金鑰的指紋（16 個十六進位字元），寫在備份檔頭，解密時用來找出對應的金鑰。"""
    return _hkdf(key, _FINGERPRINT_INFO, FINGERPRINT_BYTES).hex()


def _aad(fp: bytes, index: int, final: bool) -> bytes:
    return MAGIC + fp + _INDEX.pack(index) + (b"\x01" if final else b"\x00")


def _open_private(path: Path) -> BinaryIO:
    """建立（覆寫）只有擁有者能讀寫的檔案。"""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    return os.fdopen(fd, "wb")


def _part(dst: Path) -> Path:
    return dst.with_name(dst.name + ".part")


def fsync_dir(directory: Path) -> None:
    """目錄的 fsync（改名、刪除之後確保已寫到磁碟）。"""
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _finish(fout: BinaryIO) -> None:
    fout.flush()
    os.fsync(fout.fileno())


def encrypt_file(src: Path, dst: Path, key: Key) -> None:
    """把 `src` 加密寫到 `dst`（寫完 fsync 才改名）。"""
    aes = AESGCM(derive_key(key))
    fp = bytes.fromhex(fingerprint(key))
    part = _part(dst)
    try:
        with src.open("rb") as fin, _open_private(part) as fout:
            fout.write(MAGIC + fp)
            index = 0
            current = fin.read(CHUNK)
            while True:
                following = fin.read(CHUNK)
                final = not following
                nonce = os.urandom(NONCE_BYTES)
                sealed = aes.encrypt(nonce, current, _aad(fp, index, final))
                fout.write(nonce + _LEN.pack(len(sealed) - TAG_BYTES) + sealed)
                if final:
                    break
                current = following
                index += 1
            _finish(fout)
        part.replace(dst)
        fsync_dir(dst.parent)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def _read_exact(fin: io.BufferedReader, size: int) -> bytes:
    data = fin.read(size)
    if len(data) != size:
        raise BackupCryptoError("備份檔不完整（檔案被截斷）")
    return data


def _pick(fp: bytes, keys: Sequence[Key]) -> Key:
    for key in keys:
        if fingerprint(key) == fp.hex():
            return key
    known = "、".join(fingerprint(k) for k in keys) or "沒有"
    raise BackupCryptoError(
        f"這份備份是用指紋 {fp.hex()} 的金鑰加密的，目前設定的金鑰指紋（{known}）都不符；"
        "請把當時的金鑰放進 APP__BACKUP__PREVIOUS_KEYS"
    )


def decrypt_file(src: Path, dst: Path, keys: Key | Sequence[Key]) -> None:
    """把加密的備份 `src` 解密寫到 `dst`（權限 0600）。`keys` 是一把或數把金鑰（目前的與舊的），
    依檔頭的指紋選用。失敗時拋 BackupCryptoError，不留下 `dst`。"""
    candidates = [keys] if isinstance(keys, str | SecretStr) else list(keys)
    part = _part(dst)
    try:
        with src.open("rb") as fin, _open_private(part) as fout:
            if fin.read(len(MAGIC)) != MAGIC:
                raise BackupCryptoError("這不是加密的備份檔")
            fp = _read_exact(fin, FINGERPRINT_BYTES)
            aes = AESGCM(derive_key(_pick(fp, candidates)))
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
                    plain = aes.decrypt(nonce, sealed, _aad(fp, index, final))
                except InvalidTag:
                    raise BackupCryptoError("無法解密備份檔：檔案損壞或被修改") from None
                fout.write(plain)
                if final:
                    break
                index += 1
            _finish(fout)
        part.replace(dst)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def configured_keys(config: object) -> list[SecretStr]:
    """備份設定裡的金鑰：目前的在前，之後是舊的（`APP__BACKUP__PREVIOUS_KEYS`）。"""
    current = getattr(config, "encryption_key", None)
    previous = list(getattr(config, "previous_keys", []))
    return ([current] if current is not None else []) + previous
