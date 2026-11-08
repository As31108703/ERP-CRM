"""科目表的規則與命令（細部設計 §5.2）。

- 角色查詢：`role_account(db, company_id, role)`、`RoleAccounts`（一個命令內快取）。
- 子科目：`child_code`、`add_child`（母科目第一次有子科目時變成不可入帳，原本在它身上的
  非 parent 角色自動移到新的子科目，避免角色留在不可入帳的科目上）。
- 命令：`account.create`（新增子科目）、`account.add_standard`（加入標準科目）、
  `account.update`、`account.archive`、`account.move_role`。
- 傳票的掛鉤：科目是否已有過帳明細、各科目目前餘額，由傳票的 Task 以 `register_ledger`
  登記；登記之前一律視為沒有明細、餘額 0。
"""

import re
import unicodedata
import uuid
from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlmodel import Session

from src.core.problem import Problem
from src.modules.erp.accounting import settings as acc_settings
from src.modules.erp.accounting.coa import roles, templates
from src.modules.erp.accounting.coa.entity import AccBankAccountRow, AccountRoleRow, AccountRow
from src.modules.erp.common import master
from src.platform import audit
from src.platform.context import CommandContext

NAME_MAX = 60
EXPLANATION_MAX = 500
CODE_MAX = 30

audit.register_table(
    AccountRow.__tablename__,
    ("code", "name", "parent_id", "postable", "requires_party", "explanation", "archived_at"),
)
audit.register_table(AccountRoleRow.__tablename__, ("account_id",))
audit.register_target("account", "會計科目")

# --- 傳票的掛鉤 ---------------------------------------------------------------------------

HasEntries = Callable[[Session, uuid.UUID, uuid.UUID], bool]
Balances = Callable[[Session, uuid.UUID], dict[uuid.UUID, int]]


def _no_entries(_db: Session, _company_id: uuid.UUID, _account_id: uuid.UUID) -> bool:
    return False


def _no_balances(_db: Session, _company_id: uuid.UUID) -> dict[uuid.UUID, int]:
    return {}


_ledger: dict[str, Any] = {"has_entries": _no_entries, "balances": _no_balances}


def register_ledger(*, has_entries: HasEntries, balances: Balances) -> None:
    """傳票的 Task 登記：`has_entries(db, company_id, account_id)` 科目是否已有過帳明細；
    `balances(db, company_id)` 各科目目前餘額（依科目正常餘額方向，整數元）。"""
    _ledger["has_entries"] = has_entries
    _ledger["balances"] = balances


def has_entries(db: Session, company_id: uuid.UUID, account_id: uuid.UUID) -> bool:
    return _ledger["has_entries"](db, company_id, account_id)


def balances(db: Session, company_id: uuid.UUID) -> dict[uuid.UUID, int]:
    return _ledger["balances"](db, company_id)


# --- 錯誤 -----------------------------------------------------------------------------------


def invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


def account_missing() -> Problem:
    return Problem(404, "record_missing", "找不到這個科目，可能已被刪除或不屬於這家公司")


def archived() -> Problem:
    return Problem(409, "record_archived", "這個科目已封存，不能再使用")


def role_missing(role: str) -> Problem:
    name = roles.label(role)
    return Problem(
        409,
        "account_role_missing",
        f"系統找不到『{name}』要記在哪個科目。請到科目表把『{name}』角色放到一個科目上",
        detail={"role": role},
    )


def has_balance_for_child(row: AccountRow) -> Problem:
    return Problem(
        409,
        "account_has_balance",
        f"『{row.code} {row.name}』已經有傳票，不能再分細項；請改在同一層新增科目，"
        "或把角色移到新科目",
    )


def code_taken(code: str) -> Problem:
    return Problem(409, "code_taken", f"科目代碼 {code} 已經有了，請換一個代碼")


# --- 查詢 -----------------------------------------------------------------------------------


def _key(company_id: uuid.UUID | str) -> uuid.UUID:
    return company_id if isinstance(company_id, uuid.UUID) else uuid.UUID(str(company_id))


def all_accounts(db: Session, company_id: uuid.UUID) -> list[AccountRow]:
    stmt = select(AccountRow).where(AccountRow.company_id == company_id)
    return sorted(db.execute(stmt).scalars(), key=lambda r: r.code)


def role_map(db: Session, company_id: uuid.UUID) -> dict[str, uuid.UUID]:
    stmt = select(AccountRoleRow).where(AccountRoleRow.company_id == company_id)
    return {r.role: r.account_id for r in db.execute(stmt).scalars()}


def roles_by_account(db: Session, company_id: uuid.UUID) -> dict[uuid.UUID, list[str]]:
    out: dict[uuid.UUID, list[str]] = {}
    for role, account_id in role_map(db, company_id).items():
        out.setdefault(account_id, []).append(role)
    return {k: roles.ordered(v) for k, v in out.items()}


def _has_children(db: Session, company_id: uuid.UUID, account_id: uuid.UUID) -> bool:
    stmt = select(AccountRow.id).where(
        AccountRow.company_id == company_id, AccountRow.parent_id == account_id
    )
    return db.execute(stmt.limit(1)).first() is not None


def _bank_of(db: Session, company_id: uuid.UUID, account_id: uuid.UUID) -> AccBankAccountRow | None:
    stmt = select(AccBankAccountRow).where(
        AccBankAccountRow.company_id == company_id, AccBankAccountRow.account_id == account_id
    )
    return db.execute(stmt).scalars().first()


def role_account(db: Session, company_id: uuid.UUID | str, role: str) -> uuid.UUID:
    """角色所在的科目 id。角色不在未封存、可入帳（parent 角色不需可入帳）的科目上時
    409 `account_role_missing`。"""
    cid = _key(company_id)
    row = db.get(AccountRoleRow, {"company_id": cid, "role": role})
    account = (
        db.get(AccountRow, {"company_id": cid, "id": row.account_id}) if row is not None else None
    )
    if (
        account is None
        or account.archived_at is not None
        or not (account.postable or roles.ROLES[role].parent)
    ):
        raise role_missing(role)
    return account.id


class RoleAccounts:
    """一個命令內的角色查詢：第一次用到某個角色時才查，之後用同一個結果。"""

    def __init__(self, db: Session, company_id: uuid.UUID | str) -> None:
        self._db = db
        self._company_id = _key(company_id)
        self._cache: dict[str, uuid.UUID] = {}

    def get(self, role: str) -> uuid.UUID:
        if role not in self._cache:
            self._cache[role] = role_account(self._db, self._company_id, role)
        return self._cache[role]


def child_code(db: Session, company_id: uuid.UUID, parent: AccountRow) -> str:
    """子科目的代碼：`{母科目代碼}-{n:02d}`，n 從 01 起，取目前最大的下一號。"""
    pattern = re.compile(re.escape(parent.code) + r"-(\d+)")
    stmt = select(AccountRow.code).where(
        AccountRow.company_id == company_id, AccountRow.code.startswith(parent.code + "-")
    )
    used = [int(m.group(1)) for c in db.execute(stmt).scalars() if (m := pattern.fullmatch(c))]
    return f"{parent.code}-{max(used, default=0) + 1:02d}"


def _code_exists(db: Session, company_id: uuid.UUID, code: str) -> bool:
    stmt = select(AccountRow.id).where(AccountRow.company_id == company_id, AccountRow.code == code)
    return db.execute(stmt).first() is not None


def get_account(
    ctx: CommandContext, rid: object, *, expect_version: int | None = None
) -> AccountRow:
    return master.load_row(
        ctx,
        AccountRow,
        {"company_id": ctx.require_workspace().id},
        rid,
        account_missing(),
        expect_version=expect_version,
    )


# --- 子科目 ---------------------------------------------------------------------------------


def _touch(ctx: CommandContext, row: AccountRow) -> None:
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)


def _move(ctx: CommandContext, role: str, account: AccountRow) -> None:
    company_id = ctx.require_workspace().id
    row = ctx.db.get(AccountRoleRow, {"company_id": company_id, "role": role})
    if row is None:
        row = AccountRoleRow(company_id=company_id, role=role, account_id=account.id)
    row.account_id = account.id
    row.updated_at = ctx.now
    ctx.db.add(row)
    if roles.ROLES[role].requires_party and not account.requires_party:
        account.requires_party = True
        _touch(ctx, account)


def add_child(
    ctx: CommandContext,
    parent: AccountRow,
    *,
    code: str,
    name: str,
    explanation: str | None = None,
    template_code: str | None = None,
    channel_account_id: uuid.UUID | None = None,
) -> tuple[AccountRow, list[str]]:
    """在 `parent` 下新增一個科目，回傳（新科目, 自動移過來的角色）。

    子科目繼承母科目的類別、正常餘額方向、是否需要往來對象、工費類別與說明。母科目原本
    可以入帳時：已有過帳明細 409 `account_has_balance`；否則變成不可入帳，身上的非 parent
    角色移到這個子科目。"""
    company_id = ctx.require_workspace().id
    if parent.archived_at is not None:
        raise archived()
    if _code_exists(ctx.db, company_id, code):
        raise code_taken(code)
    moved: list[str] = []
    if parent.postable:
        if has_entries(ctx.db, company_id, parent.id):
            raise has_balance_for_child(parent)
        parent.postable = False
        _touch(ctx, parent)
    child = AccountRow(
        company_id=company_id,
        id=uuid.uuid4(),
        code=code,
        name=name,
        parent_id=parent.id,
        level=parent.level + 1,
        category=parent.category,
        normal_side=parent.normal_side,
        postable=True,
        cost_class=parent.cost_class,
        requires_party=parent.requires_party,
        template_code=template_code,
        explanation=explanation if explanation is not None else parent.explanation,
        channel_account_id=channel_account_id,
        created_at=ctx.now,
        updated_at=ctx.now,
    )
    ctx.db.add(child)
    ctx.db.flush()
    if not parent.postable:
        held = [r for r, a in role_map(ctx.db, company_id).items() if a == parent.id]
        moved = [r for r in roles.ordered(held) if not roles.ROLES[r].parent]
        for role in moved:
            _move(ctx, role, child)
    return child, moved


# --- 命令 -----------------------------------------------------------------------------------


def _name(value: object) -> str:
    text = master.text_value(value, field="name", max_len=NAME_MAX, code="payload_invalid")
    if text is None:
        raise invalid(f"請填科目名稱（{NAME_MAX} 字以內）")
    return text


def _explanation(value: object) -> str | None:
    return master.text_value(
        value, field="explanation", max_len=EXPLANATION_MAX, code="payload_invalid"
    )


def _parent(ctx: CommandContext, value: object) -> AccountRow:
    parent_id = master.id_value(value, "parent_id", code="payload_invalid")
    if parent_id is None:
        raise invalid("請選要在哪個科目底下新增細項")
    return get_account(ctx, parent_id)


def create_child(ctx: CommandContext, body: dict[str, Any]) -> tuple[str, list[str]]:
    """`account.create {parent_id, name, explanation?}`：新增子科目，代碼自動編號。"""
    if not set(body) <= {"parent_id", "name", "explanation"}:
        raise invalid("新增子科目只能填母科目、名稱與說明")
    parent = _parent(ctx, body.get("parent_id"))
    name = _name(body.get("name"))
    explanation = _explanation(body.get("explanation"))
    code = child_code(ctx.db, ctx.require_workspace().id, parent)
    child, moved = add_child(ctx, parent, code=code, name=name, explanation=explanation)
    return str(child.id), moved


def _template_key(ctx: CommandContext) -> str:
    return acc_settings.get(ctx.db, ctx.require_workspace().id).coa_template


def add_standard(ctx: CommandContext, body: dict[str, Any]) -> tuple[str, list[str]]:
    """`account.add_standard {template_code}`：加入官方表的科目（名稱照官方）。官方的上一級
    還不在科目表時一併加入。"""
    if set(body) != {"template_code"} or not isinstance(body["template_code"], str):
        raise invalid("加入標準科目只要選一個官方科目表的代碼")
    key = _template_key(ctx)
    code = unicodedata.normalize("NFKC", body["template_code"]).strip().upper()
    leaves = {r.code for r in templates.official_leaves(key)}
    if code not in leaves:
        raise invalid(f"官方科目表沒有可以加入的代碼 {code}；請從「加入標準科目」的清單選擇")
    company_id = ctx.require_workspace().id
    by_code = {r.code: r for r in all_accounts(ctx.db, company_id)}
    if code in by_code:
        raise code_taken(code)
    parents = templates.official_parents(key)
    chain = [code]
    while (parent := parents[chain[-1]]) is not None and parent not in by_code:
        chain.append(parent)
    official = templates.official_by_code(key)
    top = parents[chain[-1]]
    moved: list[str] = []
    row: AccountRow | None = None
    for current in reversed(chain):
        entry = official[current]
        parent_row = row if row is not None else (by_code[top] if top is not None else None)
        if parent_row is None:
            category = templates.category_of(current)
            row = AccountRow(
                company_id=company_id,
                id=uuid.uuid4(),
                code=current,
                name=entry.name,
                level=entry.level,
                category=category,
                normal_side=templates.normal_side_of(category, entry.name),
                postable=True,
                cost_class=templates.cost_class_of(key, current),
                template_code=current,
                created_at=ctx.now,
                updated_at=ctx.now,
            )
            ctx.db.add(row)
            ctx.db.flush()
            continue
        row, moved_here = add_child(
            ctx, parent_row, code=current, name=entry.name, template_code=current
        )
        moved += moved_here
        # 官方科目的屬性依官方表，不繼承上一級的說明與方向
        row.level = entry.level
        row.explanation = None
        row.normal_side = templates.normal_side_of(row.category, entry.name)
        row.cost_class = templates.cost_class_of(key, current)
        ctx.db.add(row)
    assert row is not None
    return str(row.id), moved


def create_coded_child(ctx: CommandContext, code: str, name: str, parent_code: str) -> uuid.UUID:
    """搬遷精靈用：在代碼為 `parent_code` 的科目下新增代碼為 `code` 的子科目。"""
    company_id = ctx.require_workspace().id
    code = unicodedata.normalize("NFKC", code).strip()
    if not code or len(code) > CODE_MAX:
        raise invalid(f"科目代碼要填 1 到 {CODE_MAX} 個字")
    stmt = select(AccountRow).where(
        AccountRow.company_id == company_id, AccountRow.code == parent_code
    )
    parent = ctx.db.execute(stmt).scalars().first()
    if parent is None:
        raise account_missing()
    child, _moved = add_child(ctx, parent, code=code, name=_name(name))
    return child.id


def update_account(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    """`account.update {name?, explanation?}`。官方科目（`template_code`）與銀行帳戶的科目
    不能在這裡改名稱。"""
    if not body or not set(body) <= {"name", "explanation"}:
        raise invalid("只能修改科目名稱與說明")
    row = get_account(ctx, rid, expect_version=version)
    if row.archived_at is not None:
        raise archived()
    if "name" in body:
        name = _name(body["name"])
        if name != row.name:
            if row.template_code is not None:
                raise invalid("這是官方科目表的科目，名稱照官方，不能修改；可以改說明")
            if _bank_of(ctx.db, row.company_id, row.id) is not None:
                raise invalid("這是銀行帳戶的科目，名稱請到「銀行帳戶」修改")
            row.name = name
    if "explanation" in body:
        row.explanation = _explanation(body["explanation"])
    _touch(ctx, row)
    return str(row.id)


def archive_account(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    """`account.archive`：有角色、有未封存的細項、有餘額或有傳票時不能封存。"""
    if body:
        raise invalid("封存科目不需要其他欄位")
    row = get_account(ctx, rid, expect_version=version)
    if row.archived_at is not None:
        raise archived()
    company_id = row.company_id
    held = roles.ordered([r for r, a in role_map(ctx.db, company_id).items() if a == row.id])
    if held:
        names = "、".join(f"『{roles.label(r)}』" for r in held)
        raise Problem(
            409,
            "account_role_missing",
            f"『{row.code} {row.name}』身上有系統角色 {names}，封存後系統會找不到要記在哪個"
            "科目。請先把角色移到其他科目再封存",
            detail={"roles": held},
        )
    if _bank_of(ctx.db, company_id, row.id) is not None:
        raise invalid("這是銀行帳戶的科目，請到「銀行帳戶」封存")
    stmt = select(AccountRow.id).where(
        AccountRow.company_id == company_id,
        AccountRow.parent_id == row.id,
        AccountRow.archived_at.is_(None),
    )
    if ctx.db.execute(stmt.limit(1)).first() is not None:
        raise Problem(
            409,
            "account_has_balance",
            f"『{row.code} {row.name}』底下還有沒封存的細項，請先封存細項",
        )
    if has_entries(ctx.db, company_id, row.id) or balances(ctx.db, company_id).get(row.id, 0):
        raise Problem(
            409,
            "account_has_balance",
            f"『{row.code} {row.name}』已經有傳票或還有餘額，不能封存。科目不會刪除，"
            "不用的科目可以留著不選",
        )
    row.archived_at = ctx.now
    _touch(ctx, row)
    return str(row.id)


def _eligible(db: Session, role: str, account: AccountRow) -> bool:
    """`account` 能不能放這個角色：同類別、未封存；一般角色要可入帳，parent 角色要是母科目
    （已有子科目，或還沒有過帳明細、之後可以分細項）。"""
    definition = roles.ROLES[role]
    if account.archived_at is not None or account.category != definition.category:
        return False
    if not definition.parent:
        return account.postable
    return not account.postable or not has_entries(db, account.company_id, account.id)


def role_targets(db: Session, company_id: uuid.UUID, role: str) -> list[dict[str, str]]:
    """角色可以移過去的科目 `[{id, code, name}]`（不含目前所在的科目）。"""
    if role not in roles.ROLES:
        raise invalid("沒有這個系統角色")
    current = role_map(db, company_id).get(role)
    return [
        {"id": str(a.id), "code": a.code, "name": a.name}
        for a in all_accounts(db, company_id)
        if a.id != current and _eligible(db, role, a)
    ]


def move_role(ctx: CommandContext, body: dict[str, Any], role: str) -> str:
    """`account.move_role {to_account_id}`（路徑上的角色）。目標必須同類別且可入帳（parent
    角色必須是母科目），否則 422 `payload_invalid`。"""
    if role not in roles.ROLES:
        raise invalid("沒有這個系統角色")
    if set(body) != {"to_account_id"}:
        raise invalid("請選要把角色移到哪個科目")
    target_id = master.id_value(body["to_account_id"], "to_account_id", code="payload_invalid")
    if target_id is None:
        raise invalid("請選要把角色移到哪個科目")
    target = get_account(ctx, target_id)
    definition = roles.ROLES[role]
    if not _eligible(ctx.db, role, target):
        need = "母科目" if definition.parent else "可以入帳的科目"
        category = roles.CATEGORY_LABELS[definition.category]
        raise invalid(
            f"『{definition.label}』只能放在{category}類、未封存的{need}上；"
            f"『{target.code} {target.name}』不符合"
        )
    company_id = target.company_id
    current = role_map(ctx.db, company_id).get(role)
    before = ctx.db.get(AccountRow, {"company_id": company_id, "id": current}) if current else None
    _move(ctx, role, target)
    audit.note(
        ctx,
        target_kind="account",
        target_id=str(target.id),
        changes={
            role: {
                "from": f"{before.code} {before.name}" if before is not None else None,
                "to": f"{target.code} {target.name}",
            }
        },
    )
    return str(target.id)


# --- 輸出 -----------------------------------------------------------------------------------


def account_out(row: AccountRow, held: list[str]) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "code": row.code,
        "name": row.name,
        "parent_id": str(row.parent_id) if row.parent_id is not None else None,
        "level": row.level,
        "category": row.category,
        "category_label": roles.CATEGORY_LABELS[row.category],
        "normal_side": row.normal_side,
        "postable": row.postable,
        "system_roles": held,
        "system_role": held[0] if len(held) == 1 else None,
        "cost_class": row.cost_class,
        "requires_party": row.requires_party,
        "explanation": row.explanation,
        "template_code": row.template_code,
        "channel_account_id": (
            str(row.channel_account_id) if row.channel_account_id is not None else None
        ),
        "archived": row.archived_at is not None,
        "row_version": row.row_version,
    }


def chart(
    db: Session, company_id: uuid.UUID | str, *, include_archived: bool = True
) -> list[dict[str, Any]]:
    cid = _key(company_id)
    held = roles_by_account(db, cid)
    return [
        account_out(a, held.get(a.id, []))
        for a in all_accounts(db, cid)
        if include_archived or a.archived_at is None
    ]


def standard_accounts(db: Session, company_id: uuid.UUID, q: str | None) -> list[dict[str, Any]]:
    """官方表中尚未加入的科目（可以直接記帳的層級）；`q` 以 NFKC＋casefold 比對代碼或名稱。"""
    key = acc_settings.get(db, company_id).coa_template
    taken = set()
    for a in all_accounts(db, company_id):
        taken.add(a.code)
        if a.template_code:
            taken.add(a.template_code)
    needle = unicodedata.normalize("NFKC", q).casefold().strip() if q else ""

    def hit(text: str) -> bool:
        return needle in unicodedata.normalize("NFKC", text).casefold()

    return [
        {"code": r.code, "name": r.name, "level": r.level}
        for r in templates.official_leaves(key)
        if r.code not in taken and (not needle or hit(r.code) or hit(r.name))
    ]
