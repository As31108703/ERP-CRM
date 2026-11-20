"""正式模式的角色與權限（細部設計 §5.5）。

`ROLE_PERMISSIONS` 是產品規則本身（每個角色能做什麼），不是比對資料用的別名表；
之後的子專案新增模組時，在同一張表加入新的權限。

有效角色每次請求都重新計算（`effective_roles`），不做快取：成員被移除、角色被調整，
下一個請求就生效。
"""

import uuid

from sqlalchemy import text
from sqlmodel import Session

from src.core.problem import Problem
from src.platform.context import CommandContext

OWNER = "owner"
ACCOUNTANT = "accountant"
SALES = "sales"
WAREHOUSE = "warehouse"
BOOKKEEPER = "bookkeeper"
# 平台支援人員的虛擬角色（見 `_VIRTUAL_PERMISSIONS`）
PLATFORM_SUPPORT = "platform_support"

_ALL = (OWNER, ACCOUNTANT, SALES, WAREHOUSE, BOOKKEEPER)

# 角色的白話名稱（後端定義；例如月結記下「記帳士 王小明」）
ROLE_LABELS: dict[str, str] = {
    OWNER: "老闆",
    ACCOUNTANT: "會計",
    SALES: "業務",
    WAREHOUSE: "倉管",
    BOOKKEEPER: "記帳士",
    PLATFORM_SUPPORT: "平台支援人員",
}
# 每個角色能做什麼（邀請與調整角色時給的一句話；後端定義，前端照登）。內容要跟下面的
# `_TABLE` 一致：改了權限表就一起改這裡（權限名稱是程式代碼，沒辦法直接組成白話句子）
ROLE_HINTS: dict[str, str] = {
    OWNER: "什麼都能做，包括管理成員、電子發票設定、通路與物流設定、API 金鑰、"
    "重開已結帳的月份與年度、從舊系統搬資料、方案與帳單、完整資料匯出、支援授權、"
    "系統授權與診斷包、個資請求",
    ACCOUNTANT: "記帳、收付款與對帳、月結與年結、營業稅申報與成本結算，"
    "開立、作廢與折讓電子發票、登錄外部發票，也管客戶、銷貨、進貨與記帳事務所委任，"
    "查看通路與物流，從舊系統搬資料、個資請求",
    SALES: "管理客戶與聯絡人、開銷貨單與零售、手動開立發票，上傳平台報表、出貨與單號，"
    "看得到客戶欠款",
    WAREHOUSE: "進貨、管理庫存與生產工單，上傳平台報表、出貨與單號，看得到電子發票，匯入期初庫存",
    BOOKKEEPER: "記帳、確認傳票、收付款與對帳、月結與年結（含重開）、營業稅申報與成本結算，"
    "登錄外部發票，查看通路與物流，匯入期初應收應付與科目餘額",
}


def role_label(role: str) -> str:
    """角色的白話名稱；不認得的角色照原樣。"""
    return ROLE_LABELS.get(role, role)


def role_labels(roles: list[str] | tuple[str, ...]) -> list[str]:
    """與 `roles` 同順序的白話名稱（輸出的 `role_labels`）。"""
    return [role_label(r) for r in roles]


# 同一個人有幾個角色時，月結記錄哪一個身分（產品規則：委任的記帳士優先，其次老闆、會計）
CLOSE_ROLE_ORDER: tuple[str, ...] = (BOOKKEEPER, OWNER, ACCOUNTANT)


def _granted(*roles: str) -> set[str]:
    return set(roles)


# 權限 → 擁有它的角色（照抄地基 §5.5、子專案 2 §5.14、子專案 3 §5.17、子專案 4 §5.11 與
# 子專案 5 §5.19 的表格，一列一個權限）
_TABLE: dict[str, set[str]] = {
    "crm:read": _granted(*_ALL),
    "crm:write": _granted(OWNER, ACCOUNTANT, SALES),
    "company:read": _granted(*_ALL),
    "company:manage": _granted(OWNER),
    "company:manage_members": _granted(OWNER),
    "company:manage_engagements": _granted(OWNER, ACCOUNTANT),
    "audit:read": _granted(OWNER, ACCOUNTANT, BOOKKEEPER),
    "guide:write": _granted(OWNER, ACCOUNTANT, SALES, WAREHOUSE),
    # 子專案 2 §5.14：進銷存與製造
    "inventory:read": _granted(*_ALL),
    "inventory:write": _granted(OWNER, WAREHOUSE),
    "inventory:manage": _granted(OWNER, ACCOUNTANT),
    "purchasing:read": _granted(OWNER, ACCOUNTANT, WAREHOUSE, BOOKKEEPER),
    "purchasing:write": _granted(OWNER, ACCOUNTANT, WAREHOUSE),
    "sales:read": _granted(*_ALL),
    "sales:write": _granted(OWNER, ACCOUNTANT, SALES),
    "sales:ship": _granted(OWNER, SALES, WAREHOUSE),
    "retail:read": _granted(*_ALL),
    "retail:write": _granted(OWNER, ACCOUNTANT, SALES),
    "manufacturing:read": _granted(OWNER, ACCOUNTANT, WAREHOUSE, BOOKKEEPER),
    "manufacturing:write": _granted(OWNER, WAREHOUSE),
    "cost:read": _granted(OWNER, ACCOUNTANT, BOOKKEEPER),
    "cost:close": _granted(OWNER, ACCOUNTANT, BOOKKEEPER),
    # 子專案 3 §5.17：會計
    "accounting:read": _granted(OWNER, ACCOUNTANT, BOOKKEEPER),
    "accounting:write": _granted(OWNER, ACCOUNTANT, BOOKKEEPER),
    "accounting:review": _granted(OWNER, ACCOUNTANT, BOOKKEEPER),
    "accounting:settings": _granted(OWNER, ACCOUNTANT, BOOKKEEPER),
    "accounting:close": _granted(OWNER, ACCOUNTANT, BOOKKEEPER),
    "accounting:reopen": _granted(OWNER, BOOKKEEPER),
    "arap:read": _granted(OWNER, ACCOUNTANT, SALES, BOOKKEEPER),
    "arap:write": _granted(OWNER, ACCOUNTANT, BOOKKEEPER),
    "expense:write": _granted(*_ALL),
    "recon:write": _granted(OWNER, ACCOUNTANT, BOOKKEEPER),
    "vat:read": _granted(OWNER, ACCOUNTANT, BOOKKEEPER),
    "vat:prepare": _granted(OWNER, ACCOUNTANT, BOOKKEEPER),
    # 子專案 4 §5.11：電子發票
    "einvoice:read": _granted(*_ALL),
    "einvoice:issue": _granted(OWNER, ACCOUNTANT, SALES),
    "einvoice:void": _granted(OWNER, ACCOUNTANT),
    "einvoice:register_external": _granted(OWNER, ACCOUNTANT, BOOKKEEPER),
    "einvoice:manage": _granted(OWNER),
    # 子專案 5 §5.19：通路、物流與開發者
    "channels:read": _granted(*_ALL),
    "channels:write": _granted(OWNER, SALES, WAREHOUSE),
    "channels:manage": _granted(OWNER),
    "logistics:read": _granted(*_ALL),
    "logistics:write": _granted(OWNER, SALES, WAREHOUSE),
    "logistics:manage": _granted(OWNER),
    "developer:manage": _granted(OWNER),
    # 子專案 6 §5.3.10：資料搬遷（記帳士可以做科目期初餘額，但完成開帳要公司自己的人按）
    "migration:read": _granted(OWNER, ACCOUNTANT, WAREHOUSE, BOOKKEEPER),
    "migration:master": _granted(OWNER, ACCOUNTANT),
    "migration:inventory": _granted(OWNER, ACCOUNTANT, WAREHOUSE),
    "migration:finance": _granted(OWNER, ACCOUNTANT, BOOKKEEPER),
    "migration:complete": _granted(OWNER, ACCOUNTANT),
    # 子專案 6 §5.5、§5.5.6、§5.6：方案與帳單、完整資料匯出、支援授權（只有老闆）
    "billing:manage": _granted(OWNER),
    "company:export": _granted(OWNER),
    "support:grant": _granted(OWNER),
    # 子專案 6 §5.4：自架版的系統授權（上傳授權檔，只有老闆）
    "license:manage": _granted(OWNER),
    # 子專案 6 §5.7：當事人的個資請求（查找、匯出、停止利用並遮蔽）
    "privacy:manage": _granted(OWNER, ACCOUNTANT),
}

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    role: frozenset(p for p, roles in _TABLE.items() if role in roles) for role in _ALL
}

# 平台支援人員的虛擬角色（子專案 6 Task 12，preflight R-27）：只在支援授權有效期間以唯讀身分查看，
# 不是公司的角色，不能指派（不在 `assignable_roles`，`effective_roles` 也不會給）。權限由權限表
# 機械推得：每個以 `:read` 結尾的權限，但不含 `audit:read`（稽核紀錄只給公司自己的人），加上
# `company:read`；沒有任何寫入、管理或匯出的權限
SUPPORT_EXCLUDED = frozenset({"audit:read"})
_VIRTUAL_PERMISSIONS: dict[str, frozenset[str]] = {
    PLATFORM_SUPPORT: frozenset(
        p for p in _TABLE if p.endswith(":read") and p not in SUPPORT_EXCLUDED
    )
    | {"company:read"},
}


# 選單分組 → 預設展開這個分組的角色（產品規則：記帳士與會計每天都在「會計」分組裡工作，
# 其他角色預設收合）。前端依 `nav_open_groups` 決定預設展開，不另外對照角色
NAV_OPEN_GROUPS: dict[str, frozenset[str]] = {
    "accounting": frozenset({ACCOUNTANT, BOOKKEEPER}),
}


def nav_open_groups(roles: frozenset[str]) -> list[str]:
    """有效角色預設展開的選單分組（依 `NAV_OPEN_GROUPS` 的順序）。"""
    return [group for group, openers in NAV_OPEN_GROUPS.items() if roles & openers]


def known_permissions() -> frozenset[str]:
    """權限表中的所有權限名稱（命令表啟動檢查用）。"""
    return frozenset(_TABLE)


# 公司內可以直接指派的角色。bookkeeper 在雲端版只能經由事務所委任取得（Task 7），
# 自架版沒有事務所，改為公司內直接指派（§9 第 8 點）
COMPANY_ROLES = (OWNER, ACCOUNTANT, SALES, WAREHOUSE)
SELF_HOSTED_ROLES = (*COMPANY_ROLES, BOOKKEEPER)


def assignable_roles(deployment: str) -> tuple[str, ...]:
    return SELF_HOSTED_ROLES if deployment == "self_hosted" else COMPANY_ROLES


def role_options(deployment: str) -> list[dict[str, str]]:
    """公司內可以直接指派的角色選項 `[{value, label, hint}]`（成員頁的邀請與調整角色）。"""
    return [
        {"value": r, "label": role_label(r), "hint": ROLE_HINTS.get(r, "")}
        for r in assignable_roles(deployment)
    ]


def permissions_of(roles: frozenset[str]) -> frozenset[str]:
    """角色的權限聯集；未知角色沒有任何權限。"""
    out: set[str] = set()
    for role in roles:
        out |= ROLE_PERMISSIONS.get(role, _VIRTUAL_PERMISSIONS.get(role, frozenset()))
    return frozenset(out)


def has(roles: frozenset[str], permission: str) -> bool:
    return permission in permissions_of(roles)


def check(ctx: CommandContext, permission: str) -> None:
    """目前的有效角色沒有這個權限時 403 permission_denied。"""
    if not has(ctx.roles, permission):
        raise Problem(403, "permission_denied", "你的角色沒有這項操作的權限")


_OWNER_EMAILS = text(
    "SELECT a.email FROM membership m "
    "JOIN membership_role r ON r.company_id = m.company_id AND r.account_id = m.account_id "
    "JOIN account a ON a.id = m.account_id "
    "WHERE m.company_id = :c AND m.status = 'active' AND r.role = :owner "
    "AND a.disabled_at IS NULL ORDER BY a.email"
)


def owner_emails(db: Session, company_id: uuid.UUID) -> list[str]:
    """公司所有有效 owner 的 email（成員資格有效、帳號未停用），依 email 排序；
    給系統寄給老闆的通知（webhook 自動停用、訂閱提醒信）。"""
    return list(db.execute(_OWNER_EMAILS, {"c": company_id, "owner": OWNER}).scalars())


def company_missing() -> Problem:
    """不是公司成員、也不是有效的記帳士：與公司不存在相同，不透露公司是否存在。"""
    return Problem(404, "company_missing", "找不到這家公司，或你沒有存取權")


_MEMBER_ROLES = text(
    """
    SELECT r.role
    FROM membership m
    JOIN workspace w ON w.id = m.company_id
    JOIN membership_role r ON r.company_id = m.company_id AND r.account_id = m.account_id
    WHERE m.company_id = :company AND m.account_id = :account
      AND m.status = 'active' AND w.archived_at IS NULL AND w.tax_id IS NOT NULL
    """
)


def direct_roles(roles: frozenset[str], deployment: str) -> frozenset[str]:
    """membership_role 中這個部署承認的角色：雲端版的 bookkeeper 只能經由事務所委任取得
    （Task 7），直接寫在成員角色裡的 bookkeeper 一律不算。"""
    return roles & frozenset(assignable_roles(deployment))


def member_roles(
    db: Session, account_id: uuid.UUID, company_id: uuid.UUID, *, deployment: str = "cloud"
) -> frozenset[str]:
    """自己的 membership 角色（成員資格有效、公司未封存），依部署過濾（見 `direct_roles`）。"""
    rows = db.execute(_MEMBER_ROLES, {"company": company_id, "account": account_id})
    return direct_roles(frozenset(rows.scalars()), deployment)


# 有效的委任：委任 active、公司未封存，本人是事務所的有效成員，而且是 firm_owner 或被指派的
# 同仁。同一個人經由兩家事務所都能進入同一家公司時，取最早生效的委任（結果固定）
_ENGAGEMENT_FIRM = text(
    """
    SELECT e.firm_id
    FROM engagement e
    JOIN workspace w ON w.id = e.company_id
    JOIN firm_member fm ON fm.firm_id = e.firm_id AND fm.account_id = :account
    WHERE e.company_id = :company AND e.status = 'active'
      AND w.archived_at IS NULL AND w.tax_id IS NOT NULL
      AND fm.status = 'active'
      AND (
        fm.role = 'firm_owner'
        OR EXISTS (
          SELECT 1 FROM engagement_assignment a
          WHERE a.engagement_id = e.id AND a.account_id = :account
        )
      )
    ORDER BY e.activated_at, e.id
    LIMIT 1
    """
)


def _engagement_roles(
    db: Session, account_id: uuid.UUID, company_id: uuid.UUID, deployment: str
) -> tuple[frozenset[str], uuid.UUID | None]:
    """雲端版：有 active 委任，且本人是事務所的 firm_owner 或被指派、仍在職的同仁 → bookkeeper，
    並回傳事務所 id（稽核紀錄的 firm_id）。自架版沒有事務所。每次請求重新查詢，委任結束、
    同仁被移出或取消指派，下一個請求就失效。"""
    if deployment != "cloud":
        return frozenset(), None
    firm_id = db.execute(_ENGAGEMENT_FIRM, {"account": account_id, "company": company_id}).scalar()
    if firm_id is None:
        return frozenset(), None
    return frozenset({BOOKKEEPER}), firm_id


def effective_roles(
    db: Session, account_id: uuid.UUID, company_id: uuid.UUID, *, deployment: str = "cloud"
) -> tuple[frozenset[str], uuid.UUID | None]:
    """帳號在公司內的有效角色與（只以記帳士身分進入時的）事務所 id。

    來源依序為：
    1. 自己的 membership 角色（自架版直接指派的 bookkeeper 也在這裡；雲端版不承認直接指派的
       bookkeeper，讀取時就過濾掉）；
    2. 雲端版的事務所委任（`_engagement_roles`，虛擬角色 bookkeeper，帶事務所 id）。
    兩者都沒有時 404 company_missing。每次請求都重新計算。
    `deployment` 預設為較嚴格的 cloud，呼叫端傳 `settings.app.deployment`。"""
    direct = member_roles(db, account_id, company_id, deployment=deployment)
    firm_roles, firm_id = _engagement_roles(db, account_id, company_id, deployment)
    roles = direct | firm_roles
    if not roles:
        raise company_missing()
    # 只有完全經由委任進入（沒有自己的公司角色）才算「代表事務所」操作：公司的直接成員
    # 同時是受委任事務所的同仁時，以自己的公司角色操作，稽核紀錄不帶 firm_id
    return roles, firm_id if firm_roles and not direct else None
