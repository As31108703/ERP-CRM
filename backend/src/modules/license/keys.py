"""驗證授權用的公鑰清單（細部設計 §5.4.1：映像內嵌一組公鑰，依 `key_id` 換鑰）。

- `public_keys/*.pub`：檔名（不含副檔名）是 `key_id`，內容是 32 位元組 Ed25519 公鑰的 base64
  （一行）。只放公鑰；簽發用的私鑰只在離線環境（`scripts/license/`），不進 repo 也不進映像。
- 開發用映像（建置參數 `DEV_IMAGE=1` 建立 `/workdir/.dev-image`，preflight R-34）另外接受環境
  變數 `LICENSE_TEST_PUBLIC_KEYS`（`key_id:base64`，逗號分隔），讓本機與端對端測試用臨時金鑰
  簽發授權。正式發行的映像沒有標記檔，這個環境變數一律忽略。

格式不對的公鑰略過並記下 `key_id`（不記金鑰內容）。
"""

import base64
import binascii
import functools
import os
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from loguru import logger

from src.config.settings import Settings
from src.modules.license.payload import KEY_ID_RE

PUBLIC_KEYS_DIR = Path(__file__).resolve().parent / "public_keys"
# `<backend>/.dev-image`，映像內是 `/workdir/.dev-image`
DEV_IMAGE_MARKER = Path(__file__).resolve().parents[3] / ".dev-image"
TEST_KEYS_ENV = "LICENSE_TEST_PUBLIC_KEYS"


def _public_key(key_id: str, encoded: str) -> Ed25519PublicKey | None:
    try:
        raw = base64.b64decode(encoded.strip(), validate=True)
        return Ed25519PublicKey.from_public_bytes(raw)
    except (binascii.Error, ValueError):
        logger.warning("授權公鑰 {} 的格式不對，略過", key_id)
        return None


@functools.cache
def _file_keys(directory: Path) -> dict[str, Ed25519PublicKey]:
    """映像內嵌的公鑰（映像的生命週期內不變，每個程序讀一次）。"""
    out: dict[str, Ed25519PublicKey] = {}
    if not directory.is_dir():
        return out
    for path in sorted(directory.glob("*.pub")):
        key_id = path.stem
        if not KEY_ID_RE.fullmatch(key_id):
            continue
        key = _public_key(key_id, path.read_text(encoding="ascii", errors="replace"))
        if key is not None:
            out[key_id] = key
    return out


@functools.cache
def _test_keys(value: str) -> dict[str, Ed25519PublicKey]:
    """環境變數的測試公鑰（依變數內容快取）。"""
    out: dict[str, Ed25519PublicKey] = {}
    for entry in value.split(","):
        key_id, sep, encoded = entry.strip().partition(":")
        if not sep or not KEY_ID_RE.fullmatch(key_id):
            continue
        key = _public_key(key_id, encoded)
        if key is not None:
            out[key_id] = key
    return out


def is_dev_image() -> bool:
    return DEV_IMAGE_MARKER.is_file()


def load_keys(settings: Settings) -> dict[str, Ed25519PublicKey]:
    """`key_id` → 公鑰。內嵌的公鑰優先：測試公鑰不能取代同名的正式公鑰。"""
    del settings  # 公鑰來源不依設定（避免以環境變數設定換掉正式公鑰）
    keys = dict(_test_keys(os.environ.get(TEST_KEYS_ENV, ""))) if is_dev_image() else {}
    keys.update(_file_keys(PUBLIC_KEYS_DIR))
    return keys
