"""期初餘額與開帳傳票（藍圖 #69、#70）。

- `save(ctx, lines, *, expect_version=None)`：存草稿（`acc_opening_draft`，每家公司一列）。
  統制科目（`ar`、`ap`、`other_payable` 與四個存貨角色）的列只當「使用者填的數字」保存，
  不進傳票；請求裡沒有某個統制科目的列時保留原本填的數字，借貸都填 0 的列表示清掉。
- `post(ctx, *, suspense=False)`：過帳開帳傳票（`kind = source_kind = "opening"`，日期是開帳日）。
  統制科目的金額由系統決定：`ar`／`ap`／`other_payable` 是期初未沖項目的合計（依科目與往來
  對象各一列），存貨角色是庫存期初開帳單（`inventory.api.opening_value`）依商品種類合計後
  四捨五入到元。不平衡時 422 `opening_unbalanced`；`suspense=True` 時差額記到
  `opening_suspense`（期初待確認）並在摘要註明。已過帳 409 `opening_posted`。
- `reverse(ctx, reason)`：沖回開帳傳票（只能在開帳日，開帳月鎖定時 409 `period_locked`），
  草稿恢復可改。
- `add_open_item(...)`：新增期初未沖項目（不產生傳票；`doc_kind = "acc_opening"`、沒有
  `origin_voucher_line_id`）。開帳傳票已過帳時 409 `opening_posted`。
- `update_open_item(ctx, item_id, ...)`／`delete_open_item(ctx, item_id)`：修改（欄位與檢查同新增）
  或移除期初未沖項目；開帳傳票已過帳 409 `opening_posted`、已被沖過 409 `opening_item_matched`、
  移除時還有單據連到它 409 `opening_item_in_use`。
- 過帳時期初未沖項目的單據日期都要在開帳日或之前（開帳日之後改早了），否則 409
  `opening_item_after_opening`（Task 5 M3）。
- `skip(ctx)`：「從今天開始，沒有期初餘額」：庫存期初開帳單金額全為 0、也沒有期初未沖項目時
  設 `opening_skipped = true`，否則 409 `opening_required`。
- `status(db, company_id)`：狀態、草稿、統制科目對照、合計、開帳精靈的步驟。

狀態由資料推得：有過帳且未沖回的開帳傳票為 `posted`，否則會計設定 `opening_skipped` 為
`skipped`，其餘為 `draft`。同一家公司的寫入命令都先鎖住草稿列，彼此依序執行。

開帳日：開帳傳票過帳後算「已有過帳傳票」，開帳日不能再改；沖回後（開帳傳票與沖回傳票互相
抵銷，`settings.has_posted_vouchers` 不計）又可以修改，重新過帳時用當時的開帳日。

在製品（`wip`、`subcontract_wip`）不是統制科目，照使用者填的數字記（期初在製品的處理方式
待使用者決定）。
"""

import uuid
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem
from src.core.twd import round_dollars
from src.modules.erp.accounting import settings as acc_settings
from src.modules.erp.accounting.coa import roles
from src.modules.erp.accounting.coa import service as coa
from src.modules.erp.accounting.coa.entity import AccBankAccountRow, AccountRow
from src.modules.erp.accounting.opening.entity import OpeningDraftRow
from src.modules.erp.accounting.voucher import corrections, display, messages, periods
from src.modules.erp.accounting.voucher import service as vouchers
from src.modules.erp.accounting.voucher.entity import ItemMatchRow, OpenItemRow, VoucherRow
from src.modules.erp.accounting.voucher.service import LineIn, VoucherIn
from src.modules.erp.common.settings import opening_date
from src.modules.erp.inventory import api as inventory_api
from src.modules.erp.inventory.bundles import STOCKED_TYPES
from src.platform import audit
from src.platform.context import CommandContext

MODULE = "accounting"
DRAFT = "draft"
POSTED = "posted"
SKIPPED = "skipped"
SOURCE_KIND = "opening"
OPEN_ITEM_DOC_KIND = "acc_opening"
DOC_NO_MAX = 50
LINES_MAX = 500

# 期初未沖項目合計決定金額的統制角色：所有逐筆記未沖項目的角色（`RoleDef.open_items`）
OPEN_ITEM_ROLES: tuple[str, ...] = tuple(r.key for r in roles.ROLES.values() if r.open_items)
# 庫存期初開帳單決定金額的角色：商品種類 `t` 的存貨記在角色 `inventory_{t}`（角色鍵的命名規則）
INVENTORY_ROLES: dict[str, str] = {f"inventory_{t}": t for t in sorted(STOCKED_TYPES)}
for _role in (*OPEN_ITEM_ROLES, *INVENTORY_ROLES):
    if _role not in roles.ROLES:
        raise RuntimeError(f"期初餘額的統制角色 {_role} 沒有定義")
CONTROL_ROLES: tuple[str, ...] = tuple(roles.ordered({*OPEN_ITEM_ROLES, *INVENTORY_ROLES}))
SIDE_ROLES = {"receivable": "ar", "payable": "ap"}

STEP_STATUS_LABELS = {"done": "完成", "todo": "還沒做", "warn": "要注意", "blocked": "還不能做"}

audit.register_table(OpeningDraftRow.__tablename__, ("lines",))
audit.register_target("acc_opening", "期初餘額")


@dataclass
class OpeningLineIn:
    account_id: uuid.UUID
    debit: int = 0
    credit: int = 0
    # 內部用：存檔時這一列是哪個統制角色的「使用者數字」（角色之後移到別的科目，這一列仍不入帳）
    role: str | None = None


# --- 錯誤 -------------------------------------------------------------------------------------


def _invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


def _posted(action: str) -> Problem:
    return Problem(409, "opening_posted", f"開帳傳票已經過帳，要{action}，請先沖回開帳傳票")


# --- 讀取 -------------------------------------------------------------------------------------


def _key(company_id: uuid.UUID | str) -> uuid.UUID:
    return company_id if isinstance(company_id, uuid.UUID) else uuid.UUID(str(company_id))


def opening_voucher(db: Session, company_id: uuid.UUID) -> VoucherRow | None:
    """過帳且還沒沖回的開帳傳票。"""
    stmt = (
        select(VoucherRow)
        .where(
            VoucherRow.company_id == company_id,
            VoucherRow.kind == messages.OPENING,
            VoucherRow.source_kind == SOURCE_KIND,
            VoucherRow.status == messages.POSTED,
            VoucherRow.reversed_by_voucher_id.is_(None),  # type: ignore[union-attr]
        )
        .order_by(VoucherRow.seq.desc())  # type: ignore[union-attr]
        .limit(1)
    )
    return db.execute(stmt).scalars().first()


def state_of(db: Session, company_id: uuid.UUID) -> tuple[str, VoucherRow | None]:
    voucher = opening_voucher(db, company_id)
    if voucher is not None:
        return POSTED, voucher
    if acc_settings.get(db, company_id).opening_skipped:
        return SKIPPED, None
    return DRAFT, None


def _draft(db: Session, company_id: uuid.UUID) -> OpeningDraftRow | None:
    return db.get(OpeningDraftRow, company_id)


def _lock_draft(ctx: CommandContext) -> OpeningDraftRow:
    """草稿列（沒有時建立）並加列鎖：同一家公司的期初命令依序執行。"""
    company_id = ctx.require_workspace().id
    ctx.db.execute(
        text(
            "INSERT INTO acc_opening_draft (company_id, lines, row_version, updated_at)"
            " VALUES (:c, '[]'::jsonb, 1, :now) ON CONFLICT (company_id) DO NOTHING"
        ),
        {"c": company_id, "now": ctx.now},
    )
    row = ctx.db.get(OpeningDraftRow, company_id, with_for_update=True, populate_existing=True)
    assert row is not None
    return row


def _draft_lines(row: OpeningDraftRow | None) -> list[OpeningLineIn]:
    if row is None:
        return []
    return [
        OpeningLineIn(
            uuid.UUID(item["account_id"]),
            int(item["debit"]),
            int(item["credit"]),
            item.get("role") if item.get("role") in CONTROL_ROLES else None,
        )
        for item in row.lines
    ]


def _control_accounts(db: Session, company_id: uuid.UUID) -> dict[uuid.UUID, str]:
    """統制角色所在的科目 id → 角色（同一科目有多個統制角色時取宣告順序的第一個）。"""
    out: dict[uuid.UUID, str] = {}
    role_map = coa.role_map(db, company_id)
    for role in CONTROL_ROLES:
        account_id = role_map.get(role)
        if account_id is not None:
            out.setdefault(account_id, role)
    return out


def opening_items(db: Session, company_id: uuid.UUID) -> list[OpenItemRow]:
    stmt = (
        select(OpenItemRow)
        .where(
            OpenItemRow.company_id == company_id,
            OpenItemRow.doc_kind == OPEN_ITEM_DOC_KIND,
            OpenItemRow.origin_voucher_line_id.is_(None),  # type: ignore[union-attr]
        )
        .order_by(OpenItemRow.doc_date, OpenItemRow.created_at, OpenItemRow.id)
    )
    return list(db.execute(stmt).scalars())


def _signed(item: OpenItemRow) -> int:
    return item.amount if item.dc == "debit" else -item.amount


def inventory_values(db: Session, company_id: uuid.UUID) -> dict[str, int]:
    """存貨角色 → 庫存期初開帳單的金額（元，依商品種類合計後四捨五入）。"""
    by_type = inventory_api.opening_value(db, company_id)
    return {role: round_dollars(by_type.get(t, 0)) for role, t in INVENTORY_ROLES.items()}


def _net(debit: int, credit: int, role: str) -> int:
    """正常餘額方向的淨額。"""
    return debit - credit if roles.ROLES[role].normal_side == "debit" else credit - debit


def _dc(amount: int, side: str) -> tuple[int, int]:
    """正常方向 `side` 的淨額 → （借, 貸）；負數記在反方向。"""
    if (amount >= 0) == (side == "debit"):
        return abs(amount), 0
    return 0, abs(amount)


@dataclass
class _Plan:
    lines: list[LineIn]
    control: list[dict[str, Any]]
    user_lines: list[OpeningLineIn]

    @property
    def debit(self) -> int:
        return sum(line.debit for line in self.lines)

    @property
    def credit(self) -> int:
        return sum(line.credit for line in self.lines)


def _plan(db: Session, company_id: uuid.UUID, draft: list[OpeningLineIn]) -> _Plan:
    """依草稿、期初未沖項目與庫存期初開帳單算出開帳傳票的明細與統制科目對照。"""
    control_accounts = _control_accounts(db, company_id)
    role_map = coa.role_map(db, company_id)
    user_lines: list[OpeningLineIn] = []
    user_amounts: dict[str, int] = {}
    for line in draft:
        role = line.role or control_accounts.get(line.account_id)
        if role is None:
            user_lines.append(line)
        else:
            user_amounts[role] = _net(line.debit, line.credit, role)
    lines = [LineIn(account_id=x.account_id, debit=x.debit, credit=x.credit) for x in user_lines]

    items = opening_items(db, company_id)
    by_party: dict[tuple[uuid.UUID, str | None, uuid.UUID | None], int] = {}
    for item in items:
        k = (item.account_id, item.party_kind, item.party_id)
        by_party[k] = by_party.get(k, 0) + _signed(item)
    names = display.party_names(
        db, company_id, {(pk, pid) for _a, pk, pid in by_party if pk and pid}
    )
    order = {role_map[r]: n for n, r in enumerate(OPEN_ITEM_ROLES) if r in role_map}

    def sort_key(k: tuple[uuid.UUID, str | None, uuid.UUID | None]) -> tuple[int, str, str]:
        account_id, pk, pid = k
        name = names.get((pk, pid), "") if pk and pid else ""
        return order.get(account_id, len(order)), name, str(pid)

    for account_id, pk, pid in sorted(by_party, key=sort_key):
        net = by_party[(account_id, pk, pid)]
        if net == 0:
            continue
        debit, credit = _dc(net, "debit")
        lines.append(
            LineIn(
                account_id=account_id,
                debit=debit,
                credit=credit,
                party_kind=pk,
                party_id=pid,
                memo="期初未沖項目合計",
            )
        )

    inventory = inventory_values(db, company_id)
    for role in INVENTORY_ROLES:
        amount = inventory[role]
        if amount == 0 or role not in role_map:
            continue
        debit, credit = _dc(amount, roles.ROLES[role].normal_side)
        lines.append(
            LineIn(
                account_id=role_map[role],
                debit=debit,
                credit=credit,
                memo="庫存期初開帳單",
            )
        )

    control: list[dict[str, Any]] = []
    for role in CONTROL_ROLES:
        if role not in role_map:
            continue
        label = roles.label(role)
        user = user_amounts.get(role)
        if role in INVENTORY_ROLES:
            amount = inventory[role]
            message = _inventory_message(amount, user)
        else:
            role_items = [i for i in items if i.account_id == role_map[role]]
            signed = sum(_signed(i) for i in role_items)
            amount = signed if roles.ROLES[role].normal_side == "debit" else -signed
            message = _items_message(label, amount, user, len(role_items))
        control.append(
            {
                "role": role,
                "label": label,
                # 填「使用者的數字」時送這個科目（金額照角色的正常方向 `normal_side` 轉成借或貸）
                "account_id": str(role_map[role]),
                "normal_side": roles.ROLES[role].normal_side,
                "amount": amount,
                "user_amount": user,
                "diff": user - amount if user is not None else 0,
                "message": message,
            }
        )
    return _Plan(lines=lines, control=control, user_lines=user_lines)


def _inventory_message(amount: int, user: int | None) -> str:
    y = messages.yuan
    if user is None:
        return f"存貨期初金額用庫存期初開帳單的 {y(amount)} 元"
    if user == amount:
        return f"存貨期初金額 {y(user)} 元與庫存期初開帳單的 {y(amount)} 元相符"
    return (
        f"存貨期初金額 {y(user)} 元與庫存期初開帳單的 {y(amount)} 元不同，"
        f"差 {y(abs(user - amount))} 元；開帳傳票會用庫存的 {y(amount)} 元"
    )


def _items_message(label: str, amount: int, user: int | None, count: int) -> str:
    y = messages.yuan
    if user is None:
        return f"{label}期初金額用期初未沖項目合計 {y(amount)} 元（{count} 筆）"
    if user == amount:
        return f"{label}期初金額 {y(user)} 元與期初未沖項目合計的 {y(amount)} 元相符"
    return (
        f"{label}期初金額 {y(user)} 元與期初未沖項目合計的 {y(amount)} 元不同，"
        f"差 {y(abs(user - amount))} 元；開帳傳票會用期初未沖項目的 {y(amount)} 元"
    )


def _account_out(account: AccountRow) -> dict[str, Any]:
    return {
        "id": str(account.id),
        "code": account.code,
        "name": account.name,
        "explanation": account.explanation,
    }


def _step(
    key: str,
    title: str,
    why: str,
    status: str,
    *,
    required: bool,
    summary: str,
    fix: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "key": key,
        "title": title,
        "why": why,
        "status": status,
        "status_label": STEP_STATUS_LABELS[status],
        "required": required,
        "summary": summary,
        "fix": fix,
    }


def _steps(
    db: Session,
    company_id: uuid.UUID,
    state: str,
    voucher: VoucherRow | None,
    plan: _Plan,
    totals: tuple[int, int],
    account_count: int,
) -> list[dict[str, Any]]:
    template = acc_settings.COA_TEMPLATE_LABELS[acc_settings.get(db, company_id).coa_template]
    banks = db.execute(
        select(func.count())
        .select_from(AccBankAccountRow)
        .where(
            AccBankAccountRow.company_id == company_id,
            AccBankAccountRow.archived_at.is_(None),  # type: ignore[union-attr]
        )
    ).scalar_one()
    finished = state in (POSTED, SKIPPED)
    y = messages.yuan
    if state == POSTED:
        balances = f"開帳傳票借方 {y(totals[0])}、貸方 {y(totals[1])}"
    elif state == SKIPPED:
        balances = "已選擇沒有期初餘額"
    elif plan.lines:
        balances = f"目前借方 {y(plan.debit)}、貸方 {y(plan.credit)}"
    else:
        balances = "還沒有輸入"
    if voucher is not None:
        done = f"開帳傳票 {voucher.doc_no} 已過帳，可以開始記帳"
    elif state == SKIPPED:
        done = "從開帳日開始記帳，沒有開帳傳票"
    else:
        done = "期初餘額過帳後就可以開始記帳"
    return [
        _step(
            "chart",
            "確認科目表",
            "期初餘額要記在正確的科目",
            "done",
            required=True,
            summary=f"{template}，共 {account_count} 個科目",
            fix={"label": "打開科目表", "to": "/erp/accounting/accounts"},
        ),
        _step(
            "bank_accounts",
            "新增銀行帳戶",
            "銀行裡的錢要分帳戶記，期初餘額才能記到各個帳戶",
            "done" if banks else "todo",
            required=False,
            summary=f"已有 {banks} 個銀行帳戶" if banks else "還沒有銀行帳戶",
            fix={"label": "新增銀行帳戶", "to": "/erp/accounting/bank-accounts"},
        ),
        _step(
            "balances",
            "輸入期初餘額",
            "帳要從開帳日正確的餘額開始",
            "done" if finished else "todo",
            required=True,
            summary=balances,
        ),
        _step(
            "done",
            "完成",
            "開帳傳票過帳後才能開始記帳",
            "done" if finished else "todo",
            required=True,
            summary=done,
        ),
    ]


def _state_label(db: Session, company_id: uuid.UUID, state: str, voucher: VoucherRow | None) -> str:
    day = clock.slash_date(opening_date(db, company_id))
    if voucher is not None:
        return f"開帳傳票 {voucher.doc_no} 已過帳（開帳日 {day}）。要修改期初餘額，請先沖回開帳傳票"
    if state == SKIPPED:
        return (
            f"已選擇沒有期初餘額，從開帳日 {day} 開始記帳。"
            "之後發現有期初餘額，仍可以輸入並過帳開帳傳票"
        )
    return f"期初餘額還沒過帳（開帳日 {day}）。輸入完後過帳開帳傳票，帳才會從正確的餘額開始"


def status(db: Session, company_id: uuid.UUID | str) -> dict[str, Any]:
    """`{state, state_label, voucher_id, lines, control, debit_total, credit_total, row_version,
    steps}`。`lines` 是使用者填的非統制科目（`[{account: {id, code, name, explanation},
    debit, credit}]`）；統制科目使用者填的數字在 `control[].user_amount`。合計是開帳傳票會有的
    金額（不含期初待確認）；已過帳時是開帳傳票的合計（含期初待確認）。"""
    cid = _key(company_id)
    state, voucher = state_of(db, cid)
    row = _draft(db, cid)
    plan = _plan(db, cid, _draft_lines(row))
    accounts = {a.id: a for a in coa.all_accounts(db, cid)}
    if voucher is not None:
        # 已過帳：以開帳傳票為準（含期初待確認）
        posted = vouchers.lines_of(db, cid, voucher.id)
        totals = (sum(x.debit for x in posted), sum(x.credit for x in posted))
    else:
        totals = (plan.debit, plan.credit)
    shown = sorted(
        (line for line in plan.user_lines if line.account_id in accounts),
        key=lambda line: accounts[line.account_id].code,
    )
    return {
        "state": state,
        "state_label": _state_label(db, cid, state, voucher),
        "voucher_id": str(voucher.id) if voucher is not None else None,
        "lines": [
            {
                "account": _account_out(accounts[line.account_id]),
                "debit": line.debit,
                "credit": line.credit,
            }
            for line in shown
        ],
        "control": plan.control,
        "debit_total": totals[0],
        "credit_total": totals[1],
        "row_version": row.row_version if row is not None else 1,
        "steps": _steps(db, cid, state, voucher, plan, totals, len(accounts)),
        "open_item_roles": open_item_roles(db, cid),
    }


def open_item_roles(db: Session, company_id: uuid.UUID) -> list[dict[str, Any]]:
    """可以新增期初未沖項目的角色（`RoleDef.open_items`，公司有對應科目的）：
    `[{role, label, side, requires_party}]`，`side` 是 `receivable`（別人欠我們）或 `payable`。"""
    role_map = coa.role_map(db, company_id)
    return [
        {
            "role": role,
            "label": roles.label(role),
            "side": open_items_side(role),
            "requires_party": roles.ROLES[role].requires_party,
        }
        for role in OPEN_ITEM_ROLES
        if role in role_map
    ]


def open_items_out(db: Session, company_id: uuid.UUID | str) -> list[dict[str, Any]]:
    cid = _key(company_id)
    items = opening_items(db, cid)
    names = display.party_names(
        db, cid, {(i.party_kind, i.party_id) for i in items if i.party_kind and i.party_id}
    )
    roles_of = coa.roles_by_account(db, cid)
    ids = [i.id for i in items]
    matched: set[uuid.UUID] = set()
    if ids:
        for debit_id, credit_id in db.execute(
            select(ItemMatchRow.debit_item_id, ItemMatchRow.credit_item_id).where(
                ItemMatchRow.company_id == cid,
                ItemMatchRow.voided_at.is_(None),  # type: ignore[union-attr]
                (ItemMatchRow.debit_item_id.in_(ids))  # type: ignore[attr-defined]
                | (ItemMatchRow.credit_item_id.in_(ids)),  # type: ignore[attr-defined]
            )
        ):
            matched.update((debit_id, credit_id))
    out = []
    for i in items:
        role = next((r for r in roles_of.get(i.account_id, []) if r in OPEN_ITEM_ROLES), None)
        out.append(
            {
                "id": str(i.id),
                "side": i.side,
                "role": role,
                "role_label": roles.label(role) if role is not None else None,
                "party_kind": i.party_kind,
                "party_id": str(i.party_id) if i.party_id is not None else None,
                "party_name": (
                    names.get((i.party_kind, i.party_id), "")
                    if i.party_kind and i.party_id
                    else None
                ),
                "doc_no": i.doc_no,
                "doc_date": i.doc_date.isoformat(),
                "due_date": i.due_date.isoformat() if i.due_date else None,
                "invoice_no": i.invoice_no,
                "original_amount": i.original_amount,
                "amount": i.amount,
                "open_amount": i.open_amount,
                # 已經被收付款沖過（不能修改或刪除）
                "matched": i.settled_amount != 0 or i.id in matched,
            }
        )
    return out


# --- 命令 -------------------------------------------------------------------------------------


def _amount(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise Problem(422, "amount_not_integer", f"{what}的金額要填整數元")
    if not 0 <= value < vouchers.AMOUNT_MAX:
        raise _invalid(f"{what}的金額不在允許的範圍")
    return value


def _check_lines(ctx: CommandContext, lines: list[OpeningLineIn]) -> None:
    company_id = ctx.require_workspace().id
    if len(lines) > LINES_MAX:
        raise _invalid(f"期初餘額最多 {LINES_MAX} 個科目")
    accounts = {a.id: a for a in coa.all_accounts(ctx.db, company_id)}
    control = _control_accounts(ctx.db, company_id)
    seen: set[uuid.UUID] = set()
    for line in lines:
        account = accounts.get(line.account_id)
        if account is None:
            raise vouchers.record_missing()
        what = f"『{account.code} {account.name}』"
        _amount(line.debit, what)
        _amount(line.credit, what)
        if line.debit > 0 and line.credit > 0:
            raise _invalid(f"{what}只能在借方或貸方其中一邊填金額")
        if line.account_id in seen:
            raise _invalid(f"{what}填了兩次，同一個科目只能填一列")
        seen.add(line.account_id)
        if line.account_id in control or (line.debit == 0 and line.credit == 0):
            continue
        if account.archived_at is not None or not account.postable:
            raise Problem(
                422,
                "account_not_postable",
                f"{what}"
                + ("已經封存" if account.archived_at is not None else "底下還有細項")
                + "，請改選可以記帳的科目",
                detail={"account_id": str(account.id)},
            )
        if account.requires_party:
            raise Problem(
                422,
                "party_required",
                party_account_message(ctx.db, company_id, account, what),
                detail={"account_id": str(account.id)},
            )


def party_account_message(
    db: Session, company_id: uuid.UUID, account: AccountRow, what: str
) -> str:
    """要帶往來對象、又不逐筆記未沖項目的科目（例如應收票據）：期初表沒有往來對象，說明完整的
    補記路徑（先記期初待確認，過帳後用一般傳票逐筆轉回）。"""
    suspense = roles.label("opening_suspense")
    debit_side = account.normal_side == "debit"
    first, second = ("借", "貸") if debit_side else ("貸", "借")
    return (
        f"{what}要記到每一位客戶或供應商，期初餘額表不能直接填總數。"
        f"請先把這筆金額記到『{suspense}』（{'借' if debit_side else '貸'}方），"
        f"開帳傳票過帳後再開一般傳票：{first}{what}（選往來對象，逐筆）、"
        f"{second}『{suspense}』，把期初待確認沖成 0"
    )


def save(
    ctx: CommandContext, lines: list[OpeningLineIn], *, expect_version: int | None = None
) -> None:
    """存草稿（整份取代非統制科目的列；統制科目沒有出現在請求裡時保留原本的數字）。"""
    company_id = ctx.require_workspace().id
    _check_lines(ctx, lines)
    row = _lock_draft(ctx)
    if expect_version is not None and row.row_version != expect_version:
        raise Problem(
            409,
            "record_stale",
            "期初餘額剛被別人修改，請重新整理後再改",
            detail={"current_version": row.row_version},
        )
    if opening_voucher(ctx.db, company_id) is not None:
        raise _posted("修改期初餘額")
    control = _control_accounts(ctx.db, company_id)
    for line in lines:
        line.role = control.get(line.account_id)
    given = {line.role for line in lines if line.role is not None}
    kept = [line for line in _draft_lines(row) if line.role is not None and line.role not in given]
    merged = kept + [line for line in lines if line.debit > 0 or line.credit > 0]
    row.lines = [
        {"account_id": str(line.account_id), "debit": line.debit, "credit": line.credit}
        | ({"role": line.role} if line.role is not None else {})
        for line in merged
    ]
    # 填了任何金額就不是「沒有期初餘額」；空白存檔不改變選擇
    if merged:
        _set_skipped(ctx, False)
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    ctx.db.flush()


def _check_period(ctx: CommandContext, day: date) -> None:
    row = periods.locked_row(ctx.db, ctx.require_workspace().id, periods.period_of(day))
    if row is not None:
        raise Problem(
            409,
            "period_locked",
            messages.opening_locked(row, day),
            detail={"period": row.period},
        )


def _set_skipped(ctx: CommandContext, value: bool) -> None:
    company_id = ctx.require_workspace().id
    setting = ctx.db.get(
        acc_settings.AccSettingRow, company_id, with_for_update=True, populate_existing=True
    )
    assert setting is not None
    if setting.opening_skipped == value:
        return
    setting.opening_skipped = value
    setting.row_version += 1
    setting.updated_at = ctx.now
    ctx.db.add(setting)
    ctx.db.flush()


def post(ctx: CommandContext, *, suspense: bool = False) -> uuid.UUID:
    company_id = ctx.require_workspace().id
    row = _lock_draft(ctx)
    if opening_voucher(ctx.db, company_id) is not None:
        raise Problem(409, "opening_posted", "開帳傳票已經過帳了；要修改期初餘額，請先沖回開帳傳票")
    # 開帳日加共享鎖：與修改開帳日（FOR UPDATE）互斥，開帳傳票不會落在新開帳日之前
    day = ctx.db.execute(
        text("SELECT opening_date FROM erp_company_setting WHERE company_id = :c FOR SHARE"),
        {"c": company_id},
    ).scalar_one()
    _check_period(ctx, day)
    late = [i for i in opening_items(ctx.db, company_id) if i.doc_date > day]
    if late:
        # 開帳日改到比期初未沖項目還早（M3）：這些項目不是開帳日那天就有的，要先改日期或刪掉
        numbers = "、".join(i.doc_no or "OPENING" for i in late[:5]) + (
            " 等" if len(late) > 5 else ""
        )
        raise Problem(
            409,
            "opening_item_after_opening",
            f"有 {len(late)} 筆期初未沖項目（{numbers}）的單據日期晚於開帳日"
            f"（{clock.slash_date(day)}），請把日期改成開帳日或之前，或移除這些項目再過帳",
        )
    plan = _plan(ctx.db, company_id, _draft_lines(row))
    lines = plan.lines
    debit, credit = plan.debit, plan.credit
    if debit == 0 and credit == 0:
        raise Problem(
            422,
            "opening_empty",
            "還沒有輸入任何期初餘額。公司剛成立、沒有期初餘額的話，請選「從今天開始，沒有期初餘額」",
        )
    y = messages.yuan
    summary = f"開帳傳票（開帳日 {clock.slash_date(day)}）"
    if debit != credit:
        diff = abs(debit - credit)
        if not suspense:
            raise Problem(
                422,
                "opening_unbalanced",
                f"期初餘額借方 {y(debit)}、貸方 {y(credit)}，差 {y(diff)} 元。"
                "常見原因是漏填股本或累積盈虧；不確定時可以先把差額記到『期初待確認』，"
                "之後請記帳士調整。",
                detail={"debit": debit, "credit": credit, "diff": diff},
            )
        suspense_id = coa.role_account(ctx.db, company_id, "opening_suspense")
        lines = [
            *lines,
            LineIn(
                account_id=suspense_id,
                debit=diff if credit > debit else 0,
                credit=diff if debit > credit else 0,
                memo="期初差額待確認",
            ),
        ]
        summary += f"；借貸差額 {y(diff)} 元記到期初待確認，之後請記帳士調整"
    voucher_id = vouchers.create_and_post(
        ctx,
        VoucherIn(
            voucher_date=day,
            summary=summary,
            lines=lines,
            kind=messages.OPENING,
            source_kind=SOURCE_KIND,
            source_id=str(company_id),
            source_seq=corrections.next_seq(ctx.db, company_id, SOURCE_KIND, str(company_id)),
        ),
    )
    _set_skipped(ctx, False)
    return voucher_id


def reverse(ctx: CommandContext, reason: str) -> uuid.UUID:
    company_id = ctx.require_workspace().id
    _lock_draft(ctx)
    voucher = opening_voucher(ctx.db, company_id)
    if voucher is None:
        raise Problem(409, "opening_not_posted", "開帳傳票還沒有過帳，不需要沖回")
    return corrections.reverse(ctx, voucher.id, reason=reason)


def _text(value: object, what: str, *, required: bool) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise _invalid(f"請填{what}")
        return None
    if not isinstance(value, str) or len(value.strip()) > DOC_NO_MAX:
        raise _invalid(f"{what}要是 {DOC_NO_MAX} 字以內的文字")
    return value.strip()


@dataclass
class _ItemValues:
    account_id: uuid.UUID
    side: str
    dc: str
    party_kind: str | None
    party_id: uuid.UUID | None
    doc_no: str
    invoice_no: str | None
    doc_date: date
    due_date: date | None
    original: int
    remaining: int


def _item_values(
    ctx: CommandContext,
    side: str,
    party_id: uuid.UUID | None,
    doc_no: str,
    doc_date: date,
    due_date: date | None,
    original_amount: int,
    open_amount: int,
    invoice_no: str | None,
    party_kind: str | None,
    role: str | None,
) -> _ItemValues:
    """新增與修改期初未沖項目共用的檢查（不加鎖；科目由角色決定）。"""
    company_id = ctx.require_workspace().id
    if side not in SIDE_ROLES:
        raise _invalid("請選擇是應收（別人欠我們）還是應付（我們欠別人）")
    target = role or SIDE_ROLES[side]
    if target not in OPEN_ITEM_ROLES or open_items_side(target) != side:
        raise _invalid("這個科目不能新增這一邊的期初未沖項目")
    definition = roles.ROLES[target]
    kind: str | None = None
    if party_id is None:
        if definition.requires_party:
            raise _invalid("請選擇客戶或供應商")
    else:
        kind = vouchers.party_kind_of(ctx.db, company_id, party_id)
        if kind is None:
            raise vouchers.record_missing("往來對象")
        if party_kind is not None and party_kind != kind:
            raise _invalid("往來對象種類不正確")
    number = _text(doc_no, "單號（只知道總額時填 OPENING）", required=True)
    assert number is not None
    invoice = _text(invoice_no, "發票號碼", required=False)
    day = opening_date(ctx.db, company_id)
    if not isinstance(doc_date, date) or doc_date > day:
        raise _invalid(f"期初未沖項目的日期要在開帳日（{clock.slash_date(day)}）或之前")
    if due_date is not None and due_date < doc_date:
        raise _invalid("到期日不能早於單據日期")
    original = _amount(original_amount, "原始金額")
    remaining = _amount(open_amount, "未沖金額")
    if remaining <= 0 or remaining > original:
        raise _invalid("未沖金額要大於 0，而且不能超過原始金額")
    return _ItemValues(
        account_id=coa.role_account(ctx.db, company_id, target),
        side=side,
        dc=definition.normal_side,
        party_kind=kind,
        party_id=party_id,
        doc_no=number,
        invoice_no=invoice,
        doc_date=doc_date,
        due_date=due_date,
        original=original,
        remaining=remaining,
    )


def add_open_item(
    ctx: CommandContext,
    side: Literal["receivable", "payable"],
    party_id: uuid.UUID | None,
    doc_no: str,
    doc_date: date,
    due_date: date | None,
    original_amount: int,
    open_amount: int,
    invoice_no: str | None = None,
    *,
    party_kind: str | None = None,
    role: str | None = None,
) -> uuid.UUID:
    """新增期初未沖項目。`role` 是任何逐筆記未沖項目的角色（`RoleDef.open_items`：應收、預付貨款、
    應付、其他應付、預收貨款），預設應收 `ar`、應付 `ap`，方向要與 `side` 相符；不要求往來對象的
    角色（其他應付）可以沒有往來對象。往來對象的種類由往來對象本身決定（客戶、供應商或通路帳號），
    有給 `party_kind` 時要相符。`amount = open_amount`，`original_amount` 只供顯示。"""
    company_id = ctx.require_workspace().id
    values = _item_values(
        ctx,
        side,
        party_id,
        doc_no,
        doc_date,
        due_date,
        original_amount,
        open_amount,
        invoice_no,
        party_kind,
        role,
    )
    _lock_draft(ctx)
    if opening_voucher(ctx.db, company_id) is not None:
        raise _posted("新增期初未沖項目")
    item = OpenItemRow(
        company_id=company_id,
        id=uuid.uuid4(),
        account_id=values.account_id,
        side=values.side,
        dc=values.dc,
        party_kind=values.party_kind,
        party_id=values.party_id,
        origin_voucher_line_id=None,
        doc_kind=OPEN_ITEM_DOC_KIND,
        doc_id=None,
        doc_no=values.doc_no,
        invoice_no=values.invoice_no,
        doc_date=values.doc_date,
        due_date=values.due_date,
        amount=values.remaining,
        settled_amount=0,
        original_amount=values.original,
        status="open",
        created_at=ctx.now,
    )
    ctx.db.add(item)
    ctx.db.flush()
    # 有期初未沖項目就不是「沒有期初餘額」
    _set_skipped(ctx, False)
    return item.id


def _locked_item(ctx: CommandContext, item_id: uuid.UUID, action: str) -> OpenItemRow:
    """要修改或刪除的期初未沖項目（先鎖草稿列、再鎖項目列）。不是這家公司的期初項目時 404；
    開帳傳票已過帳 409 `opening_posted`；已經被收付款沖過 409 `opening_item_matched`。"""
    company_id = ctx.require_workspace().id
    _lock_draft(ctx)
    item = ctx.db.execute(
        select(OpenItemRow)
        .where(
            OpenItemRow.company_id == company_id,
            OpenItemRow.id == item_id,
            OpenItemRow.doc_kind == OPEN_ITEM_DOC_KIND,
            OpenItemRow.origin_voucher_line_id.is_(None),  # type: ignore[union-attr]
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if item is None:
        raise vouchers.record_missing("期初未沖項目")
    if opening_voucher(ctx.db, company_id) is not None:
        raise _posted(f"{action}期初未沖項目")
    matched = ctx.db.execute(
        select(func.count())
        .select_from(ItemMatchRow)
        .where(
            ItemMatchRow.company_id == company_id,
            (ItemMatchRow.debit_item_id == item.id) | (ItemMatchRow.credit_item_id == item.id),
            ItemMatchRow.voided_at.is_(None),  # type: ignore[union-attr]
        )
    ).scalar_one()
    if item.settled_amount != 0 or matched:
        raise Problem(
            409,
            "opening_item_matched",
            f"期初未沖項目 {item.doc_no} 已經被收款或付款沖過，不能{action}；"
            "要改的話請先作廢沖到它的收款單或付款單",
        )
    return item


def update_open_item(
    ctx: CommandContext,
    item_id: uuid.UUID,
    side: Literal["receivable", "payable"],
    party_id: uuid.UUID | None,
    doc_no: str,
    doc_date: date,
    due_date: date | None,
    original_amount: int,
    open_amount: int,
    invoice_no: str | None = None,
    *,
    party_kind: str | None = None,
    role: str | None = None,
) -> None:
    """修改期初未沖項目（整份取代，欄位與檢查同新增）。"""
    values = _item_values(
        ctx,
        side,
        party_id,
        doc_no,
        doc_date,
        due_date,
        original_amount,
        open_amount,
        invoice_no,
        party_kind,
        role,
    )
    item = _locked_item(ctx, item_id, "修改")
    before = _item_snapshot(item)
    item.account_id = values.account_id
    item.side = values.side
    item.dc = values.dc
    item.party_kind = values.party_kind
    item.party_id = values.party_id
    item.doc_no = values.doc_no
    item.invoice_no = values.invoice_no
    item.doc_date = values.doc_date
    item.due_date = values.due_date
    item.amount = values.remaining
    item.original_amount = values.original
    ctx.db.add(item)
    ctx.db.flush()
    after = _item_snapshot(item)
    changes = {k: {"from": before[k], "to": after[k]} for k in before if before[k] != after[k]}
    # acc_open_item 不是自動稽核的資料表：改了哪些欄位（前後的值）記在開帳的稽核紀錄
    audit.note(
        ctx,
        target_kind="acc_opening",
        target_id=str(item_id),
        changes=changes,
    )


def _item_snapshot(item: OpenItemRow) -> dict[str, Any]:
    """稽核用的期初未沖項目內容（修改記前後、移除記移除前的值）。"""
    return {
        "doc_no": item.doc_no,
        "doc_date": item.doc_date.isoformat(),
        "due_date": item.due_date.isoformat() if item.due_date is not None else None,
        "invoice_no": item.invoice_no,
        "amount": item.amount,
        "original_amount": item.original_amount,
        "party_kind": item.party_kind,
        "party_id": str(item.party_id) if item.party_id is not None else None,
        "account_id": str(item.account_id),
    }


def delete_open_item(ctx: CommandContext, item_id: uuid.UUID) -> None:
    """移除期初未沖項目（開帳傳票還沒過帳、也沒有被沖過的才可以；稽核記下移除的內容）。"""
    item = _locked_item(ctx, item_id, "移除")
    removed = _item_snapshot(item)
    try:
        with ctx.db.begin_nested():
            ctx.db.delete(item)
            ctx.db.flush()
    except IntegrityError:
        # 還有單據（收付款單、沖帳單的草稿或已作廢的）連到這筆項目：資料庫的外鍵擋下
        raise Problem(
            409,
            "opening_item_in_use",
            f"期初未沖項目 {item.doc_no} 已經被收款單、付款單或沖帳單用過（包括草稿或已作廢的），"
            "不能移除；金額或日期不對的話請改用「修改」",
        ) from None
    audit.note(
        ctx,
        target_kind="acc_opening",
        target_id=str(item_id),
        changes={"open_item": {"from": removed, "to": None}},
    )


def open_items_side(role: str) -> str:
    return "receivable" if roles.ROLES[role].normal_side == "debit" else "payable"


def guard_inventory_opening(ctx: CommandContext, verb: str) -> None:
    """庫存期初開帳單過帳或作廢前的檢查（由 `accounting.module` 登記到 `inventory.opening`）：
    開帳傳票已過帳、或已選「沒有期初餘額」時 409，總帳的期初存貨才不會和庫存脫鉤。
    先鎖草稿列，與過帳開帳傳票依序執行。"""
    company = ctx.require_workspace()
    if MODULE not in company.modules:
        return
    _lock_draft(ctx)
    state, voucher = state_of(ctx.db, company.id)
    if voucher is not None:
        raise Problem(
            409,
            "opening_posted",
            f"開帳傳票 {voucher.doc_no} 已經過帳，存貨的期初金額已經記進帳裡。要{verb}庫存期初"
            f"開帳單，請先到『期初餘額』沖回開帳傳票，{verb}後再重新過帳開帳傳票",
        )
    if state == SKIPPED:
        raise Problem(
            409,
            "opening_skipped",
            f"已選擇「沒有期初餘額」，{verb}庫存期初開帳單會讓帳上的存貨和庫存對不起來。"
            f"請先到『期初餘額』取消「沒有期初餘額」（輸入並儲存期初餘額即可），再{verb}",
        )


def skip(ctx: CommandContext) -> None:
    company_id = ctx.require_workspace().id
    _lock_draft(ctx)
    if opening_voucher(ctx.db, company_id) is not None:
        raise _posted("改成沒有期初餘額")
    inventory = sum(inventory_values(ctx.db, company_id).values())
    if inventory != 0:
        raise Problem(
            409,
            "opening_required",
            f"庫存期初開帳單有 {messages.yuan(inventory)} 元的存貨，要先輸入期初餘額，帳才平衡",
        )
    count = len(opening_items(ctx.db, company_id))
    if count:
        raise Problem(
            409,
            "opening_required",
            f"已經輸入 {count} 筆期初未沖項目（應收或應付），要先輸入期初餘額並過帳開帳傳票，"
            "帳才平衡",
        )
    _set_skipped(ctx, True)


__all__ = [
    "DRAFT",
    "POSTED",
    "SKIPPED",
    "OpeningLineIn",
    "add_open_item",
    "delete_open_item",
    "open_item_roles",
    "open_items_out",
    "post",
    "reverse",
    "save",
    "skip",
    "status",
    "update_open_item",
]
