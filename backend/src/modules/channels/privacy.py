"""平台訂單的個資遮蔽（細部設計 §5.17）：只保留姓氏（姓名的第一個字）與電話末三碼。

- `masked_unified(unified)`：回傳遮蔽後的複本（不改原值）。買方與收件人的姓名、電話照上面的規則；
  Email、平台帳號、地址、買家備註與載具號碼整個拿掉；超商品牌與門市（不是個人資料）保留。
- 給沒有 `channels:write` 的角色（會計、記帳士）看訂單詳情時使用。
- `mask_person(person)`、`masked_for_storage(unified)`：訂單結案 180 天後由背景工作
  （`channels.purge_pii`，Task 17）把存著的內容改成這個樣子，不能還原：姓名留第一個字加「○○」、
  電話只留末三碼（前面補 `*`）、Email、地址與平台帳號清空、超商門市保留；買家備註與載具號碼清空。
"""

import copy
import re
import unicodedata
from typing import Any

MASK = "•••"
# `mask_person` 遮蔽後的電話（與資料庫 channel_masked_party 的規則相同）
_MASKED_PHONE = re.compile(r"\*+(?:[0-9]{3})?", re.ASCII)
_ASCII_DIGITS = frozenset("0123456789")


def _phone_digits(value: str) -> list[str]:
    """電話裡的數字：先做 NFKC（全形數字 `０` 轉成 `0`），只取 ASCII 的 0–9，與資料庫
    `channel_masked_party` 的 `[0-9]` 同一個定義（`str.isdigit()` 也接受其他文字的數字，
    例如 `٣`，遮蔽後的值會被資料庫拒絕）。"""
    return [c for c in unicodedata.normalize("NFKC", value) if c in _ASCII_DIGITS]


def mask_name(value: object) -> str | None:
    """姓名只留第一個字（姓氏），其餘以「○」代替。"""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    return text[0] + "○" * max(len(text) - 1, 1)


def mask_phone(value: object) -> str | None:
    """電話只留末三碼。"""
    if not isinstance(value, str):
        return None
    digits = _phone_digits(value)
    if len(digits) < 3:
        return MASK if value.strip() else None
    return MASK + "".join(digits[-3:])


def _party(data: object) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return data  # type: ignore[return-value]
    out: dict[str, Any] = {key: None for key in data}
    out["name"] = mask_name(data.get("name"))
    out["phone"] = mask_phone(data.get("phone"))
    if "cvs" in data:
        out["cvs"] = data.get("cvs")
    return out


def masked_unified(unified: dict[str, Any]) -> dict[str, Any]:
    """遮蔽買方與收件人、買家備註與載具號碼後的統一訂單（複本）。"""
    out = copy.deepcopy(unified)
    for key in ("buyer", "recipient"):
        if key in out:
            out[key] = _party(out[key])
    if "note" in out and out["note"] is not None:
        out["note"] = None
    hint = out.get("invoice_hint")
    if isinstance(hint, dict) and hint.get("carrier_id") is not None:
        hint["carrier_id"] = MASK
    return out


def mask_person(person: dict[str, Any]) -> dict[str, Any]:
    """存檔用的遮蔽（不能還原）：`{"name": "王○○", "phone": "*******678", "email": None,
    "address": None}`。原有的鍵都保留（值清空），超商門市 `cvs` 照原樣。遮蔽過的再遮蔽一次
    結果不變。"""
    out: dict[str, Any] = {key: None for key in person}
    name = person.get("name")
    if isinstance(name, str) and name.strip():
        out["name"] = name.strip()[0] + "○○"
    phone = person.get("phone")
    normalized = unicodedata.normalize("NFKC", phone) if isinstance(phone, str) else None
    if normalized is not None and _MASKED_PHONE.fullmatch(normalized):
        # 已經遮蔽過（例如重新遮蔽舊的修訂）：原樣保留，不再少掉末三碼
        out["phone"] = normalized
    elif isinstance(phone, str):
        digits = _phone_digits(phone)
        if len(digits) > 3:
            out["phone"] = "*" * (len(digits) - 3) + "".join(digits[-3:])
        elif digits:
            out["phone"] = "*" * len(digits)
    if "cvs" in person:
        out["cvs"] = person.get("cvs")
    return out


def masked_for_storage(unified: dict[str, Any]) -> dict[str, Any]:
    """遮蔽買方、收件人、買家備註與發票載具號碼後的統一訂單（複本）；其他內容不變。"""
    out = copy.deepcopy(unified)
    for key in ("buyer", "recipient"):
        if isinstance(out.get(key), dict):
            out[key] = mask_person(out[key])
    if out.get("note") is not None:
        out["note"] = None
    hint = out.get("invoice_hint")
    if isinstance(hint, dict) and hint.get("carrier_id") is not None:
        hint["carrier_id"] = None
    return out
