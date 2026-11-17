"""銀行帳戶（`acc_bank_account`，細部設計 §5.2）。

- 權威鍵是 `(bank_code, account_no)`：帳號只留數字（6–16 碼），公司內唯一（已封存的也算）。
- 新增時在 `bank` 角色的母科目下自動建立子科目（例如 `1113-01`），名稱是 `display_name`；
  改顯示名稱時子科目名稱一起改；封存時子科目一起封存（餘額不為 0 時不能封存）。這個子科目
  不能再分細項（`service.add_child` 回 409 `account_linked`）。
- 現金帳戶（庫存現金、零用金）不用這張表，直接用 `cash` 角色的科目。
"""

import uuid
from datetime import date
from typing import Any

from sqlalchemy import select

from src.core import clock
from src.core.problem import Problem
from src.core.text import digits_only
from src.modules.erp.accounting.coa import service
from src.modules.erp.accounting.coa.entity import AccBankAccountRow, AccountRow
from src.modules.erp.common import master
from src.platform import audit
from src.platform.context import CommandContext

NAME_MAX = 60
ACCOUNT_DIGITS = (6, 16)
BRANCH_DIGITS = (1, 7)
CREATE_KEYS = frozenset({"bank_code", "branch_code", "account_no", "display_name", "opening_date"})
UPDATE_KEYS = frozenset({"display_name", "branch_code"})

audit.register_table(
    AccBankAccountRow.__tablename__,
    ("bank_code", "branch_code", "account_no", "display_name", "opening_date", "archived_at"),
)
audit.register_target("bank_account", "銀行帳戶")


def _invalid() -> Problem:
    return Problem(
        422,
        "bank_account_invalid",
        "銀行帳號要填 3 碼銀行代號與 6 至 16 碼數字帳號（可以有空格或橫線，系統只留數字）",
    )


def _missing() -> Problem:
    return Problem(404, "record_missing", "找不到這個銀行帳戶，可能不屬於這家公司")


def _digits(value: object, low: int, high: int) -> str:
    if not isinstance(value, str) or len(value) > 100:
        raise _invalid()
    digits = digits_only(value)
    if not low <= len(digits) <= high:
        raise _invalid()
    return digits


def _branch(value: object) -> str | None:
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return None
    if not isinstance(value, str) or len(value) > 100:
        raise Problem(422, "bank_account_invalid", "分行代號只能是數字，不知道可以不填")
    digits = digits_only(value)
    if not BRANCH_DIGITS[0] <= len(digits) <= BRANCH_DIGITS[1]:
        raise Problem(422, "bank_account_invalid", "分行代號只能是數字，不知道可以不填")
    return digits


def _display_name(value: object) -> str:
    text = master.text_value(value, field="display_name", max_len=NAME_MAX, code="payload_invalid")
    if text is None:
        raise service.invalid(f"請填帳戶名稱（{NAME_MAX} 字以內），例如「台北富邦活存」")
    return text


def _opening_date(value: object) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise service.invalid("開戶日期格式不正確，請用 YYYY-MM-DD")


def get_bank(
    ctx: CommandContext, rid: object, *, expect_version: int | None = None
) -> AccBankAccountRow:
    return master.load_row(
        ctx,
        AccBankAccountRow,
        {"company_id": ctx.require_workspace().id},
        rid,
        _missing(),
        expect_version=expect_version,
    )


def _sub_account(ctx: CommandContext, row: AccBankAccountRow) -> AccountRow:
    account = ctx.db.get(AccountRow, {"company_id": row.company_id, "id": row.account_id})
    assert account is not None
    return account


def create_bank(ctx: CommandContext, body: dict[str, Any], *_: Any) -> str:
    if not set(body) <= CREATE_KEYS:
        raise service.invalid("銀行帳戶只能填銀行代號、分行代號、帳號、帳戶名稱與開戶日期")
    bank_code = _digits(body.get("bank_code"), 3, 3)
    account_no = _digits(body.get("account_no"), *ACCOUNT_DIGITS)
    branch_code = _branch(body.get("branch_code"))
    name = _display_name(body.get("display_name"))
    opening = _opening_date(body.get("opening_date"))
    company_id = ctx.require_workspace().id
    stmt = select(AccBankAccountRow.id).where(
        AccBankAccountRow.company_id == company_id,
        AccBankAccountRow.bank_code == bank_code,
        AccBankAccountRow.account_no == account_no,
    )
    if ctx.db.execute(stmt).first() is not None:
        raise Problem(
            409,
            "bank_account_taken",
            f"銀行 {bank_code} 帳號 {account_no} 已經新增過了（已封存的帳戶也算），不能重複新增",
        )
    parent_id = service.role_account(ctx.db, company_id, "bank")
    parent = ctx.db.get(AccountRow, {"company_id": company_id, "id": parent_id})
    assert parent is not None
    code = service.child_code(ctx.db, company_id, parent)
    account, _moved = service.add_child(
        ctx, parent, code=code, name=name, explanation=f"銀行 {bank_code} 帳號 {account_no}"
    )
    row = AccBankAccountRow(
        company_id=company_id,
        id=uuid.uuid4(),
        bank_code=bank_code,
        branch_code=branch_code,
        account_no=account_no,
        display_name=name,
        account_id=account.id,
        opening_date=opening,
        created_at=ctx.now,
        updated_at=ctx.now,
    )
    ctx.db.add(row)
    ctx.db.flush()
    return str(row.id)


def update_bank(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    """只能改顯示名稱與分行代號；銀行代號與帳號是權威鍵，不能改（要改請封存後重新新增）。"""
    if not body or not set(body) <= UPDATE_KEYS:
        raise service.invalid(
            "銀行帳戶只能修改帳戶名稱與分行代號；銀行代號與帳號不能改，填錯請封存後重新新增"
        )
    row = get_bank(ctx, rid, expect_version=version)
    if row.archived_at is not None:
        raise Problem(409, "record_archived", "這個銀行帳戶已封存，不能再修改")
    if "branch_code" in body:
        row.branch_code = _branch(body["branch_code"])
    if "display_name" in body:
        name = _display_name(body["display_name"])
        if name != row.display_name:
            row.display_name = name
            account = _sub_account(ctx, row)
            account.name = name
            account.row_version += 1
            account.updated_at = ctx.now
            ctx.db.add(account)
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    return str(row.id)


def archive_bank(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    if body:
        raise service.invalid("封存銀行帳戶不需要其他欄位")
    row = get_bank(ctx, rid, expect_version=version)
    if row.archived_at is not None:
        raise Problem(409, "record_archived", "這個銀行帳戶已經封存")
    account = _sub_account(ctx, row)
    company_id = row.company_id
    # 只有餘額不為 0 時不能封存（帳戶結清後即使有過往傳票也可以封存）
    if service.balances(ctx.db, company_id).get(account.id, 0):
        raise Problem(
            409,
            "account_has_balance",
            f"「{row.display_name}」還有餘額，不能封存。請先把錢轉到其他帳戶，餘額為 0 後再封存",
        )
    row.archived_at = ctx.now
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    if account.archived_at is None:
        account.archived_at = ctx.now
        account.row_version += 1
        account.updated_at = ctx.now
        ctx.db.add(account)
    return str(row.id)


def bank_out(row: AccBankAccountRow, account: AccountRow | None) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "bank_code": row.bank_code,
        "branch_code": row.branch_code,
        "account_no": row.account_no,
        "display_name": row.display_name,
        "account_id": str(row.account_id),
        "account_code": account.code if account is not None else None,
        "opening_date": row.opening_date.isoformat() if row.opening_date is not None else None,
        "archived_at": clock.iso(row.archived_at) if row.archived_at is not None else None,
        "row_version": row.row_version,
    }


def list_banks(ctx: CommandContext, *, include_archived: bool) -> dict[str, Any]:
    company_id = ctx.require_workspace().id
    stmt = select(AccBankAccountRow, AccountRow).join(
        AccountRow,
        (AccountRow.company_id == AccBankAccountRow.company_id)
        & (AccountRow.id == AccBankAccountRow.account_id),
    )
    stmt = stmt.where(AccBankAccountRow.company_id == company_id)
    if not include_archived:
        stmt = stmt.where(AccBankAccountRow.archived_at.is_(None))
    rows = ctx.db.execute(stmt.order_by(AccountRow.code)).all()
    return {"items": [bank_out(bank, account) for bank, account in rows]}
