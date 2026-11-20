"""授權檔的格式與簽章驗證（細部設計 §5.4.1）。

授權檔是一行文字 `base64url(payload).base64url(signature)`：
- payload 是 UTF-8 JSON：`license_id`、`licensee_name`、`licensee_tax_id`、`plan`（方案名稱，
  原樣印在頁尾，例如「標準方案」）、`seats`、`record_limit`、`modules`、`api_keys`、
  `issued_at`（含時區的 ISO 時間）、`expires_at`、`updates_until`（`YYYY-MM-DD`）、`key_id`；
- signature 是 Ed25519 對 payload 原始位元組的簽章。

驗證完全離線，只用公鑰（`keys.load_keys`）；這個檔案不 import 資料庫或設定，離線簽發工具
（`scripts/license/issue_license.py`）也用它組出同一個格式。錯誤以 `LicenseError(code)` 表示，
訊息不含授權內容。
"""

import base64
import binascii
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

# 授權檔的長度上限（字元）：正常的授權不到 1 KB，超過就當格式錯誤，不解碼
MAX_TEXT_LENGTH = 16_384
# 解碼後 payload 的上限（位元組）：正常的授權不到 1 KB
MAX_BODY_BYTES = 4096
# 稽核紀錄的目標 id 上限（`audit.TARGET_ID_MAX`）
LICENSE_ID_MAX = 100
KEY_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)
FIELDS = (
    "license_id",
    "licensee_name",
    "licensee_tax_id",
    "plan",
    "seats",
    "record_limit",
    "modules",
    "api_keys",
    "issued_at",
    "expires_at",
    "updates_until",
    "key_id",
)


class LicenseError(Exception):
    """授權檔無法使用：`format`（格式）、`key_unknown`（簽章金鑰不認得）、`signature`（簽章不符）。"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class LicensePayload:
    license_id: str
    licensee_name: str
    licensee_tax_id: str
    plan: str
    seats: int | None
    record_limit: int | None
    modules: tuple[str, ...]
    api_keys: int | None
    issued_at: datetime
    expires_at: date
    updates_until: date
    key_id: str


def _b64decode(part: str) -> bytes:
    if not part or not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", part):
        raise LicenseError("format")
    try:
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
    except (binascii.Error, ValueError):
        raise LicenseError("format") from None


def b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise LicenseError("format")
    return value.strip()


def _optional_count(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise LicenseError("format")
    return value


def _date(value: Any) -> date:
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        raise LicenseError("format")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise LicenseError("format") from None


def _instant(value: Any) -> datetime:
    if not isinstance(value, str):
        raise LicenseError("format")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise LicenseError("format") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise LicenseError("format")
    return parsed


def _modules(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(m, str) and m for m in value):
        raise LicenseError("format")
    return tuple(value)


def from_json(data: Mapping[str, Any]) -> LicensePayload:
    """payload 的 JSON 物件 → `LicensePayload`；欄位缺少或型別不符時 `LicenseError("format")`。"""
    if set(data) != set(FIELDS):
        raise LicenseError("format")
    key_id = _text(data["key_id"])
    if not KEY_ID_RE.fullmatch(key_id):
        raise LicenseError("format")
    license_id = _text(data["license_id"])
    if len(license_id) > LICENSE_ID_MAX:
        raise LicenseError("format")
    return LicensePayload(
        license_id=license_id,
        licensee_name=_text(data["licensee_name"]),
        licensee_tax_id=_text(data["licensee_tax_id"]),
        plan=_text(data["plan"]),
        seats=_optional_count(data["seats"]),
        record_limit=_optional_count(data["record_limit"]),
        modules=_modules(data["modules"]),
        api_keys=_optional_count(data["api_keys"]),
        issued_at=_instant(data["issued_at"]),
        expires_at=_date(data["expires_at"]),
        updates_until=_date(data["updates_until"]),
        key_id=key_id,
    )


def to_json(payload: LicensePayload) -> dict[str, Any]:
    return {
        "license_id": payload.license_id,
        "licensee_name": payload.licensee_name,
        "licensee_tax_id": payload.licensee_tax_id,
        "plan": payload.plan,
        "seats": payload.seats,
        "record_limit": payload.record_limit,
        "modules": list(payload.modules),
        "api_keys": payload.api_keys,
        "issued_at": payload.issued_at.isoformat(),
        "expires_at": payload.expires_at.isoformat(),
        "updates_until": payload.updates_until.isoformat(),
        "key_id": payload.key_id,
    }


def dumps(payload: LicensePayload) -> bytes:
    """要簽章的 payload 位元組（簽發工具用；驗證時以收到的原始位元組為準，不重新序列化）。"""
    return json.dumps(to_json(payload), ensure_ascii=False, sort_keys=True).encode("utf-8")


def assemble(body: bytes, signature: bytes) -> str:
    """組出授權檔文字 `base64url(payload).base64url(signature)`。"""
    return f"{b64encode(body)}.{b64encode(signature)}"


def parse(text: str) -> tuple[LicensePayload, bytes, bytes]:
    """解析授權檔（不驗簽章）→ (內容, payload 原始位元組, 簽章)。
    格式錯誤時 `LicenseError("format")`。"""
    if not isinstance(text, str):
        raise LicenseError("format")
    stripped = text.strip()
    if not stripped or len(stripped) > MAX_TEXT_LENGTH:
        raise LicenseError("format")
    parts = stripped.split(".")
    if len(parts) != 2:
        raise LicenseError("format")
    body, signature = _b64decode(parts[0]), _b64decode(parts[1])
    if len(signature) != 64 or len(body) > MAX_BODY_BYTES:
        raise LicenseError("format")
    try:
        data = json.loads(body.decode("utf-8"))
        if not isinstance(data, dict):
            raise LicenseError("format")
        return from_json(data), body, signature
    except LicenseError:
        raise
    except (UnicodeDecodeError, ValueError, TypeError, OverflowError, RecursionError):
        # 不受信任的內容（例如很深的巢狀 JSON 會 RecursionError）一律當成格式錯誤，不讓它變成 500
        raise LicenseError("format") from None


def verify(text: str, keys: Mapping[str, Ed25519PublicKey]) -> LicensePayload:
    """解析並驗證簽章：格式錯 `format`、`key_id` 不在公鑰清單 `key_unknown`、
    簽章不符 `signature`。"""
    payload, body, signature = parse(text)
    key = keys.get(payload.key_id)
    if key is None:
        raise LicenseError("key_unknown")
    try:
        key.verify(signature, body)
    except InvalidSignature:
        raise LicenseError("signature") from None
    return payload
