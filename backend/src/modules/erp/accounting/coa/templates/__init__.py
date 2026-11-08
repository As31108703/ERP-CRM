"""科目表範本（法規產品規則）：官方《商業會計項目表》與中小企業精選範本。

- 官方表：`official/tw112.csv`、`official/tw117.csv`（`code,name,level`），由
  `scripts/extract_coa.py` 從經濟部官方 PDF 抽取（來源見 `official/README.md`）。
- 範本：`tw112.py`、`tw117.py` 的 `ACCOUNTS`（建立公司時預先建立的科目，含上層的一至三級
  項目）與 `ROLE_CODES`（每個系統角色預設落在哪個代碼）。代碼與名稱完全照官方表。

規則（都由官方表本身推得，沒有另外維護的清單）：
- 上一級：官方表中排在前面、級數較小的最近一列（官方表的二、三級有時是範圍，例如
  `11-12`、`515-516`，也有少數項目沒有完全對應的上一級代碼，例如 `561` 列在 `51` 之後）。
- 類別：一級代碼（1 資產、2 負債、3 權益、4 營業收入、5 營業成本、6 營業費用、
  7 營業外收益及費損、8 所得稅）。
- 工費類別：三級項目 `514`（直接人工）之下為 `mfg_labor`，`515-516`（製造費用）之下為
  `mfg_overhead`。
- 正常餘額方向：依類別；官方名稱以「備抵」「累計」開頭的是抵銷科目（方向相反）；
  營業外收益及費損中名稱含「收入」或「利益」的在貸方。範本可對個別科目另外標記
  （例如銷貨退回、銷貨折讓在借方）。

匯入本模組時執行 `check()`：每個角色在兩個範本都有代碼且類別相符、範本代碼與名稱都在官方表、
每個範本科目的上一級也在範本中。不符時拒絕啟動。
"""

import csv
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from types import ModuleType

from src.modules.erp.accounting.coa import roles
from src.modules.erp.accounting.coa.roles import Side

OFFICIAL_DIR = Path(__file__).resolve().parent.parent / "official"

TW_112 = "tw-112"
TW_117 = "tw-117"

# 一級代碼 → 類別（官方表的一級項目）
_CATEGORY_BY_DIGIT = {
    "1": roles.ASSET,
    "2": roles.LIABILITY,
    "3": roles.EQUITY,
    "4": roles.REVENUE,
    "5": roles.COST,
    "6": roles.EXPENSE,
    "7": roles.NON_OPERATING,
    "8": roles.INCOME_TAX,
}
LABOR_GROUP = "514"
OVERHEAD_GROUP = "515"
CONTRA_PREFIXES = ("備抵", "累計")
GAIN_WORDS = ("收入", "利益")


@dataclass(frozen=True)
class TemplateAccount:
    code: str
    name: str
    explanation: str | None = None
    # 與規則推得的方向不同時才標記
    normal_side: Side | None = None


@dataclass(frozen=True)
class OfficialRow:
    code: str
    name: str
    level: int


def _modules() -> dict[str, ModuleType]:
    from src.modules.erp.accounting.coa.templates import tw112, tw117

    return {TW_112: tw112, TW_117: tw117}


def template(key: str) -> ModuleType:
    return _modules()[key]


@cache
def official(key: str) -> tuple[OfficialRow, ...]:
    """官方表（依官方順序）。"""
    name = {TW_112: "tw112.csv", TW_117: "tw117.csv"}[key]
    with (OFFICIAL_DIR / name).open(encoding="utf-8", newline="") as fh:
        return tuple(OfficialRow(r["code"], r["name"], int(r["level"])) for r in csv.DictReader(fh))


@cache
def official_by_code(key: str) -> dict[str, OfficialRow]:
    return {r.code: r for r in official(key)}


@cache
def official_parents(key: str) -> dict[str, str | None]:
    """每個官方代碼的上一級：前面級數較小的最近一列。"""
    out: dict[str, str | None] = {}
    stack: list[OfficialRow] = []
    for row in official(key):
        while stack and stack[-1].level >= row.level:
            stack.pop()
        out[row.code] = stack[-1].code if stack else None
        stack.append(row)
    return out


@cache
def official_leaves(key: str) -> tuple[OfficialRow, ...]:
    """官方表中底下沒有其他項目的項目（可以直接記帳的層級）。"""
    parents = set(p for p in official_parents(key).values() if p is not None)
    return tuple(r for r in official(key) if r.code not in parents)


def _covers(code: str, group: str) -> bool:
    """官方代碼 `code`（可能是範圍，例如 `515-516`）是否涵蓋 `group`。"""
    first, _, last = code.partition("-")
    if not last:
        return first == group
    return len(first) == len(group) and int(first) <= int(group) <= int(last)


def category_of(code: str) -> str:
    return _CATEGORY_BY_DIGIT[code[0]]


def cost_class_of(key: str, code: str) -> str | None:
    """官方代碼的工費類別（三級 514 → mfg_labor，515-516 → mfg_overhead），其他為 None。"""
    parents = official_parents(key)
    current: str | None = code
    while current is not None:
        if _covers(current, LABOR_GROUP):
            return "mfg_labor"
        if _covers(current, OVERHEAD_GROUP):
            return "mfg_overhead"
        current = parents.get(current)
    return None


def normal_side_of(category: str, name: str, override: Side | None = None) -> Side:
    if override is not None:
        return override
    side = roles.CATEGORY_SIDES[category]
    if category == roles.NON_OPERATING and any(w in name for w in GAIN_WORDS):
        side = "credit"
    if name.startswith(CONTRA_PREFIXES):
        side = "credit" if side == "debit" else "debit"
    return side


def template_parents(key: str) -> dict[str, str | None]:
    """範本科目的上一級（官方表的上一級；範本一定包含它，見 `check`）。"""
    parents = official_parents(key)
    return {a.code: parents[a.code] for a in template(key).ACCOUNTS}


def check() -> None:
    """啟動檢查（見模組說明）。"""
    problems: list[str] = []
    for key, module in _modules().items():
        by_code = official_by_code(key)
        accounts = {a.code: a for a in module.ACCOUNTS}
        if len(accounts) != len(module.ACCOUNTS):
            problems.append(f"{key} 範本代碼重複")
        for account in module.ACCOUNTS:
            row = by_code.get(account.code)
            if row is None or row.name != account.name:
                problems.append(f"{key} 範本 {account.code} {account.name} 與官方表不符")
        for code, parent in template_parents(key).items():
            if parent is not None and parent not in accounts:
                problems.append(f"{key} 範本 {code} 的上一級 {parent} 不在範本中")
        for role, definition in roles.ROLES.items():
            code = module.ROLE_CODES.get(role)
            if code is None or code not in accounts:
                problems.append(f"{key} 範本沒有角色 {role} 的代碼")
                continue
            if category_of(code) != definition.category:
                problems.append(f"{key} 角色 {role} 的類別與 {code} 不符")
        if set(module.ROLE_CODES) - set(roles.ROLES):
            problems.append(f"{key} 範本有不認得的角色")
    if problems:
        raise RuntimeError("科目表範本檢查失敗：" + "；".join(problems))
