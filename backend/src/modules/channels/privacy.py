"""平台訂單的個資遮蔽（細部設計 §5.17）：只保留姓氏（姓名的第一個字）與電話末三碼。

- `masked_unified(unified)`：回傳遮蔽後的複本（不改原值）。買方與收件人的姓名、電話照上面的規則；
  Email、平台帳號、地址、買家備註與載具號碼整個拿掉；超商品牌與門市（不是個人資料）保留。
- 給沒有 `channels:write` 的角色（會計、記帳士）看訂單詳情時使用；訂單結案 180 天後由背景工作
  遮蔽存著的內容時也用同一套規則（Task 17）。
"""

import copy
from typing import Any

MASK = "•••"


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
    digits = [c for c in value if c.isdigit()]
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
