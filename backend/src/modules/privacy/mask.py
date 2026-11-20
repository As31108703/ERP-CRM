"""個資的遮罩顯示與限制顯示（子專案 6 Task 20）。

遮罩（`should_mask`）：有效角色沒有老闆、會計、記帳士（只有業務、倉管，或平台支援人員）時，
清單與明細的電話、地址以遮罩顯示；要看完整值按「顯示」（`POST /api/v1/privacy/reveal`，
命令 `pii.reveal`，每次寫稽核 `pii.revealed`，只記欄位名稱、不記值）。
- 哪些欄位是個資：各資料表的 `audit.register_table(..., personal=…)` 宣告（`personal_columns`），
  不另外維護欄位清單；
- 怎麼遮：依欄位名稱的通用規則（`mask_value`）：名稱含 `phone`／`mobile`／`tel` 的是電話
  （`mask_phone`），含 `address` 的是地址（`mask_address`），其他個資欄位（姓名、email）不遮；
  JSON 欄位（例如訂單的買方 `{name, phone, email, address}`）以同一規則逐鍵處理。
出貨標籤、揀貨單等工作輸出不遮罩（不經過這裡）。

限制顯示（`restricted_ids`）：停止利用並遮蔽後依法保留的帳務單據登記在 `pii_restriction`；
角色不含老闆、會計、記帳士的人讀到時，買方姓名、電話、地址、email、載具輸出為 null，並帶
`pii_restricted: true`（`blank_personal`）。
"""

import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import bindparam, text

from src.core.text import digits_only
from src.platform import audit, permissions
from src.platform.context import CommandContext

# 看得到完整個資與依法保留單據的角色（查帳）
FULL_VIEW = frozenset({permissions.OWNER, permissions.ACCOUNTANT, permissions.BOOKKEEPER})
MASK = "***"
RESTRICTED_KEY = "pii_restricted"
# 輸出中哪些欄位是遮罩值（畫面據此在遮罩值旁顯示「顯示」按鈕；完整值的人不會有這個鍵）
MASKED_KEY = "pii_masked"
_NAME_TOKENS = re.compile(r"[a-z0-9]+")
_PHONE_TOKENS = frozenset({"phone", "mobile", "tel"})
_ADDRESS_TOKENS = frozenset({"address"})
# 地址保留到第一個「市｜縣」與其後的「區｜鄉｜鎮｜市」（各段最多 6 個字，避免保留到街道）
_ADDRESS_RE = re.compile(r"^\s*([^市縣]{1,6}[市縣])([^區鄉鎮市]{1,6}[區鄉鎮市])?")


def should_mask(ctx: CommandContext) -> bool:
    """正式模式、有效角色不含老闆、會計、記帳士（只有業務、倉管）時為 True。"""
    if ctx.mode != "production":
        return False
    return bool(ctx.roles) and not (ctx.roles & FULL_VIEW)


def can_see_restricted(ctx: CommandContext) -> bool:
    """看得到限制顯示的單據個資：老闆、會計、記帳士（模擬模式沒有限制）。"""
    return ctx.mode != "production" or bool(ctx.roles & FULL_VIEW)


def mask_phone(s: str) -> str:
    """只留數字後保留前 4 碼與末 3 碼，中間 `***`（`0912345678` → `0912***678`）；
    少於 8 碼時只留末 3 碼。"""
    digits = digits_only(s)
    if not digits:
        return MASK if s.strip() else s
    if len(digits) < 8:
        return MASK + digits[-3:] if len(digits) > 3 else MASK
    return f"{digits[:4]}{MASK}{digits[-3:]}"


def mask_address(s: str) -> str:
    """保留到第一個「市｜縣」與「區｜鄉｜鎮｜市」，其餘 `***`（`臺北市大安區忠孝東路一段 1 號`
    → `臺北市大安區***`）；找不到時整個遮住。"""
    if not s.strip():
        return s
    match = _ADDRESS_RE.match(s)
    if match is None:
        return MASK
    return match.group(1) + (match.group(2) or "") + MASK


def _tokens(name: str) -> set[str]:
    return set(_NAME_TOKENS.findall(name.casefold()))


def mask_value(field: str, value: Any) -> Any:
    """依欄位名稱遮罩一個值；JSON 物件與陣列逐項處理，其他型別照原樣。"""
    if isinstance(value, dict):
        return {k: mask_value(str(k), v) for k, v in value.items()}
    if isinstance(value, list):
        return [mask_value(field, v) for v in value]
    if not isinstance(value, str):
        return value
    tokens = _tokens(field)
    if tokens & _PHONE_TOKENS:
        return mask_phone(value)
    if tokens & _ADDRESS_TOKENS:
        return mask_address(value)
    return value


def mask_personal(
    ctx: CommandContext, table: str, item: dict[str, Any], row: Any = None
) -> dict[str, Any]:
    """`should_mask` 時把 `item` 中這張表的個資欄位（`audit.personal_columns`）遮罩；
    其他情況照原樣（同一個 dict）。真的改成遮罩值的欄位列在 `pii_masked`（例如 `["phone"]`、
    訂單的 `["buyer"]`），沒有遮罩任何欄位時不加這個鍵。"""
    if not should_mask(ctx):
        return item
    masked: list[str] = []
    for name in audit.personal_columns(table, row):
        if name in item:
            value = mask_value(name, item[name])
            if value != item[name]:
                masked.append(name)
            item[name] = value
    if masked:
        item[MASKED_KEY] = sorted(masked)
    return item


def _restore(name: str, new: Any, current: Any) -> Any:
    if isinstance(new, dict) and isinstance(current, dict):
        return {k: _restore(str(k), v, current.get(k)) for k, v in new.items()}
    if (
        isinstance(new, str)
        and isinstance(current, str)
        and new != current
        and new == mask_value(name, current)
    ):
        return current
    return new


def keep_unmasked(body: dict[str, Any], table: str, current: Any) -> dict[str, Any]:
    """寫入時：個資欄位送來的值正好是目前值的遮罩樣子（畫面拿遮罩值存回）時，改回目前的值，
    不讓遮罩寫進資料。回傳新的 dict。"""
    out = dict(body)
    for name in audit.personal_columns(table, current):
        if name in out:
            out[name] = _restore(name, out[name], getattr(current, name, None))
    return out


def blank_personal(value: Any) -> Any:
    """限制顯示：字串改成 None，JSON 物件與陣列逐項處理，其他型別照原樣。"""
    if isinstance(value, dict):
        return {k: blank_personal(v) for k, v in value.items()}
    if isinstance(value, list):
        return [blank_personal(v) for v in value]
    return None if isinstance(value, str) else value


_RESTRICTED = text(
    "SELECT target_id FROM pii_restriction WHERE company_id = :c AND target_table = :t "
    "AND target_id IN :ids"
).bindparams(bindparam("ids", expanding=True))


def restricted_ids(ctx: CommandContext, table: str, ids: Iterable[object]) -> set[str]:
    """`ids` 中登記為限制顯示、而目前的人看不到的目標（字串 id）。看得到的人一律空集合。"""
    keys = sorted({str(i) for i in ids if i is not None})
    if not keys or can_see_restricted(ctx) or ctx.workspace is None:
        return set()
    rows = ctx.db.execute(_RESTRICTED, {"c": ctx.workspace.id, "t": table, "ids": keys})
    return {str(r) for r in rows.scalars()}


# 清單與匯出先一次查好整頁的限制顯示（`prefetch_restricted`），逐列的 `is_restricted` 直接用；
# 存在這個請求的讀取交易（`Session.info`），交易結束就丟掉
_CACHE = "erpcrm.pii_restricted"


def prefetch_restricted(ctx: CommandContext, table: str, ids: Iterable[object]) -> None:
    """清單或匯出的一頁：一次查好 `ids` 的限制顯示，之後的 `is_restricted` 不再逐列查詢。"""
    keys = {str(i) for i in ids if i is not None}
    if not keys:
        return
    found = restricted_ids(ctx, table, keys)
    cache = ctx.db.info.setdefault(_CACHE, {}).setdefault(table, {})
    for key in keys:
        cache[key] = key in found


def is_restricted(ctx: CommandContext, table: str, target_id: object) -> bool:
    cached = ctx.db.info.get(_CACHE, {}).get(table, {}).get(str(target_id))
    if cached is not None:
        return bool(cached)
    return bool(restricted_ids(ctx, table, [target_id]))


# --- 顯示完整個資的目標 ------------------------------------------------------------------------


@dataclass(frozen=True)
class RevealTarget:
    kind: str
    table: str
    # 讀取這份清單需要的權限（例如客戶 `crm:read`、訂單 `sales:read`）
    permission: str
    id_column: str = "id"
    company_column: str = "company_id"


_REVEAL: dict[str, RevealTarget] = {}


def register_reveal(
    kind: str,
    table: str,
    permission: str,
    *,
    id_column: str = "id",
    company_column: str = "company_id",
) -> None:
    """登記可以「顯示完整個資」的目標種類（由擁有資料表的模組登記）。同名時取代。"""
    _REVEAL[kind] = RevealTarget(kind, table, permission, id_column, company_column)


def reveal_target(kind: object) -> RevealTarget | None:
    return _REVEAL.get(kind) if isinstance(kind, str) else None


def reveal_kinds() -> list[str]:
    return sorted(_REVEAL)


def parse_uuid(value: object) -> uuid.UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None
