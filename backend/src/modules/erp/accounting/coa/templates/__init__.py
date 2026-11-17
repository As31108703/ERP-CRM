"""科目表範本（法規產品規則）：官方《商業會計項目表》與中小企業精選範本。

- 官方表：`official/tw112.csv`、`official/tw117.csv`（`code,name,level`），由
  `scripts/extract_coa.py` 從經濟部官方 PDF 抽取（來源見 `official/README.md`）。
- 範本：`tw112.py`、`tw117.py` 的 `ACCOUNTS`（建立公司時預先建立的官方科目，含上層的一至三級
  項目）、`SUB_ACCOUNTS`（系統子科目：官方表沒有讓每個角色各有一個科目時，在最接近的官方
  科目下預先建立，代碼依子科目規則 `{母科目代碼}-{n:02d}`）與 `ROLE_CODES`（每個系統角色預設
  落在哪個代碼；每個角色各在一個科目上，月結的尾差、存貨檢查才能讀各自的餘額）。

規則（都由官方表本身推得，沒有另外維護的清單）：
- 上一級：官方表中排在前面、級數較小的最近一列（官方表的二、三級有時是範圍，例如
  `11-12`、`515-516`，也有少數項目沒有完全對應的上一級代碼，例如 `561` 列在 `51` 之後）。
- 類別：一級代碼（1 資產、2 負債、3 權益、4 營業收入、5 營業成本、6 營業費用、
  7 營業外收益及費損、8 所得稅）。
- 工費類別：三級項目 `514`（直接人工）之下為 `mfg_labor`，`515-516`（製造費用）之下為
  `mfg_overhead`。
- 正常餘額方向：依類別（`roles.CATEGORY_SIDES`）；範本對個別科目明確標記例外（備抵、累計
  折舊、銷貨退回與折讓、營業外的收益）。「加入標準科目」加入的科目先用類別的方向，在還沒有
  過帳明細前可以由使用者修改（不以名稱關鍵字猜測）。
- 可以加入的標準科目：官方表中沒有下層項目的每一列（記帳的層級；有下層的項目不能直接記帳）。
  通常是四級項目，但也有少數三級項目本身沒有下層（例如 112 年度版的 `218` 應付建造合約款、
  117 年度版的 `234` 合約負債—非流動），它們也可以直接記帳。一級 8 之下只有 `82`（所得稅費用）
  屬於所得稅類別；其他 8 字頭是損益表的小計與其他綜合損益，不能加入。

匯入本模組時執行 `check()`：每個角色在兩個範本都有代碼且類別、方向相符；不同角色不在同一個
科目；一般角色的科目可以入帳；範本代碼與名稱都在官方表；系統子科目的代碼符合子科目規則；
每個範本科目的上一級也在範本中。不符時拒絕啟動。
"""

import csv
import re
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
# 工費類別（科目的 `cost_class`）與白話名稱
LABOR = "mfg_labor"
OVERHEAD = "mfg_overhead"
COST_CLASS_LABELS: dict[str, str] = {LABOR: "直接人工", OVERHEAD: "製造費用"}
# 一級 8 之下只有這個二級項目是所得稅費用（其他是小計與其他綜合損益）
INCOME_TAX_GROUP = "82"
SUB_CODE = re.compile(r"(.+)-(\d{2})")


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
def standard_rows(key: str) -> tuple[OfficialRow, ...]:
    """「加入標準科目」可以加入的官方項目：沒有下層項目的列（由官方表的結構推得，不依級數）；
    8 字頭只收 `82` 之下。"""
    parents = official_parents(key)
    has_children = {p for p in parents.values() if p is not None}

    def under_tax(code: str) -> bool:
        current: str | None = code
        while current is not None:
            if current == INCOME_TAX_GROUP:
                return True
            current = parents.get(current)
        return False

    return tuple(
        r
        for r in official(key)
        if r.code not in has_children and (not r.code.startswith("8") or under_tax(r.code))
    )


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
            return LABOR
        if _covers(current, OVERHEAD_GROUP):
            return OVERHEAD
        current = parents.get(current)
    return None


def normal_side_of(category: str, override: Side | None = None) -> Side:
    """正常餘額方向：範本明確標記的優先，否則依類別。"""
    return override if override is not None else roles.CATEGORY_SIDES[category]


def sub_parent(code: str) -> str | None:
    """系統子科目（`1237-01`）的母科目代碼；不是子科目代碼時為 None。"""
    match = SUB_CODE.fullmatch(code)
    return match.group(1) if match else None


def template_accounts(key: str) -> tuple[TemplateAccount, ...]:
    """範本的全部科目：官方科目在前，系統子科目在後（上一級一定排在前面）。"""
    module = template(key)
    return tuple(module.ACCOUNTS) + tuple(module.SUB_ACCOUNTS)


def template_parents(key: str) -> dict[str, str | None]:
    """範本科目的上一級：官方科目依官方表，系統子科目是代碼中的母科目。"""
    parents = official_parents(key)
    out: dict[str, str | None] = {a.code: parents[a.code] for a in template(key).ACCOUNTS}
    for sub in template(key).SUB_ACCOUNTS:
        out[sub.code] = sub_parent(sub.code)
    return out


def _check_subs(key: str, problems: list[str]) -> None:
    module = template(key)
    official_codes = {a.code for a in module.ACCOUNTS}
    numbers: dict[str, list[int]] = {}
    for sub in module.SUB_ACCOUNTS:
        match = SUB_CODE.fullmatch(sub.code)
        if match is None or match.group(1) not in official_codes:
            problems.append(f"{key} 系統子科目 {sub.code} 的代碼不符合子科目規則")
            continue
        numbers.setdefault(match.group(1), []).append(int(match.group(2)))
    for parent, used in numbers.items():
        if used != list(range(1, len(used) + 1)):
            problems.append(f"{key} {parent} 的系統子科目要從 01 依序編號")


def check() -> None:
    """啟動檢查（見模組說明）。"""
    problems: list[str] = []
    for key, module in _modules().items():
        by_code = official_by_code(key)
        everything = template_accounts(key)
        accounts = {a.code: a for a in everything}
        if len(accounts) != len(everything):
            problems.append(f"{key} 範本代碼重複")
        for account in module.ACCOUNTS:
            row = by_code.get(account.code)
            if row is None or row.name != account.name:
                problems.append(f"{key} 範本 {account.code} {account.name} 與官方表不符")
        _check_subs(key, problems)
        parents = template_parents(key)
        for code, parent in parents.items():
            if parent is not None and parent not in accounts:
                problems.append(f"{key} 範本 {code} 的上一級 {parent} 不在範本中")
        has_children = {p for p in parents.values() if p is not None}
        seen: dict[str, str] = {}
        for role, definition in roles.ROLES.items():
            code = module.ROLE_CODES.get(role)
            if code is None or code not in accounts:
                problems.append(f"{key} 範本沒有角色 {role} 的代碼")
                continue
            if code in seen:
                problems.append(f"{key} 角色 {seen[code]} 與 {role} 在同一個科目 {code}")
            seen[code] = role
            category = category_of(code)
            if category != definition.category:
                problems.append(f"{key} 角色 {role} 的類別與 {code} 不符")
            side = normal_side_of(category, _side(accounts, parents, code))
            if side != definition.normal_side:
                problems.append(f"{key} 角色 {role} 的正常餘額方向與 {code} 不符")
            if not definition.parent and code in has_children:
                problems.append(f"{key} 角色 {role} 的科目 {code} 有細項，不能入帳")
        if set(module.ROLE_CODES) - set(roles.ROLES):
            problems.append(f"{key} 範本有不認得的角色")
    if problems:
        raise RuntimeError("科目表範本檢查失敗：" + "；".join(problems))


def _side(
    accounts: dict[str, TemplateAccount], parents: dict[str, str | None], code: str
) -> Side | None:
    """範本科目標記的方向；系統子科目沿用母科目的標記。"""
    current: str | None = code
    while current is not None:
        if accounts[current].normal_side is not None:
            return accounts[current].normal_side
        if sub_parent(current) is None:
            return None
        current = parents[current]
    return None


def template_side(key: str, code: str) -> Side:
    """範本科目（含系統子科目）的正常餘額方向。"""
    accounts = {a.code: a for a in template_accounts(key)}
    return normal_side_of(category_of(code), _side(accounts, template_parents(key), code))
