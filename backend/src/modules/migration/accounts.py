"""搬遷的新增科目（`migration.account`）與科目期初餘額（`migration.account_balance`）
（細部設計 §5.3.2 第 8 項）。

兩種資料都要會計模組（`KindDef.requires_module`）：會計模組未啟用時上傳 409
`not_available_in_production`；已完成開帳時上傳 409 `opening_completed`（寫入時同樣檢查）。
上傳參數只接受空的或 `existing_policy = "skip"`；不能只匯入沒有問題的列（`allow_partial=False`）。
科目一律以代碼（`normalize_code`）整批比對，不以名稱比對。

新增科目：
- 預檢：代碼已在科目表 → `account_exists`；檔案內代碼重複 → `duplicate_in_file`；上層科目
  不在科目表、也不是檔案裡其他列新增的科目（含互相引用的循環）→ `parent_missing`；上層科目
  已封存 → `parent_archived`；上層科目是銀行帳戶或通路帳號專用的科目 → `parent_linked`；上層
  科目可記帳而且已經有傳票 → `parent_has_entries`、已經有期初未沖項目 →
  `parent_has_open_items`（子專案 3 `add_child` 的規則，否則項目會留在不可記帳的科目）；上層科目
  第一次有子科目、身上的系統用途會移到新科目 → warning `parent_roles_move`（子專案 3
  `add_child` 的規則）；代碼、名稱太長 → `text_too_long`。
- 寫入：依上層科目排序（上層先寫，同一個檔案的子科目可以引用前面列新增的科目），逐列
  `accounting.api.create_account(ctx, code, name, parent_code)`；`created_ref` 是新科目 id。

科目期初餘額：
- 預檢：代碼不在科目表 → `account_missing`；不可記帳或已封存（統制科目除外，子專案 3 只拿
  它的數字比對）→ `account_not_postable`；要逐筆記往來對象的科目 → `party_required`（子專案 3
  的說明）；借貸都填 → `both_sides`；都空 → `amount_missing`；有小數 → `money_integer`；負數或
  超出範圍 → `money_invalid`；檔案內代碼重複 → `duplicate_in_file`；統制科目
  （`accounting.opening.CONTROL_ROLES`，由子專案 3 推得，這裡不列角色）有填而且與明細合計
  （`accounting.opening.status().control[].amount`，存貨依商品種類合計後四捨五入到元）不同 →
  `control_mismatch`；超過子專案 3 的上限（`LINES_MAX` 列）→ `too_many_accounts`；開帳傳票已經
  過帳 → 每列 `opening_posted`（子專案 3 不接受修改，寫入一定失敗）。
- 寫入：`accounting.opening.save(ctx, [OpeningLineIn(account_id, debit, credit), …])` 一次存成
  期初餘額草稿（統制科目的列照樣傳入，只供子專案 3 比對）；不在這裡過帳。寫入前重新比對統制
  科目（明細在預檢之後變了時整批失敗）。`created_ref` 是科目 id。

兩種的寫入都在背景工作以系統身分（代表確認的人）執行，不呼叫 `permissions.check`；任何
`Problem` 以 `RowCommitError` 拋出、整批回滾。
"""

import unicodedata
import uuid
from collections.abc import Iterable
from decimal import Decimal
from typing import Any

from sqlmodel import Session

from src.core.problem import Problem
from src.modules.erp.accounting import api as accounting_api
from src.modules.erp.accounting.coa import roles
from src.modules.erp.accounting.coa import service as coa
from src.modules.erp.accounting.coa.entity import AccountRow
from src.modules.erp.accounting.opening import service as acc_opening
from src.modules.erp.accounting.voucher import messages as voucher_messages
from src.modules.erp.accounting.voucher.service import AMOUNT_MAX
from src.modules.erp.inventory.codes import normalize_code
from src.modules.migration import fields, kinds, rules, state
from src.modules.migration.messages import (
    CONTROL_DETAIL_LABELS,
    MESSAGES,
    NOT_POSTABLE_ARCHIVED,
    NOT_POSTABLE_PARENT,
    OTHER_DOC_LABEL,
)
from src.modules.migration.open_items import finance_params
from src.platform.context import CommandContext
from src.platform.fileimport import kinds as fileimport
from src.platform.fileimport.entity import ImpBatchRow, ImpRowRow
from src.platform.fileimport.kinds import (
    CommitResult,
    NormalizedRow,
    RowCommitError,
    RowResult,
    set_created_ref,
)

ACCOUNT = fields.ACCOUNT
BALANCE = fields.ACCOUNT_BALANCE


def chart_by_code(db: Session, company_id: uuid.UUID) -> dict[str, AccountRow]:
    """公司的科目（含封存）：`normalize_code(代碼)` → 科目。"""
    return {normalize_code(a.code): a for a in coa.all_accounts(db, company_id)}


# --- 新增科目 -------------------------------------------------------------------------------


def _order(rows: Iterable[tuple[int, str, str]], existing: set[str]) -> tuple[list[int], set[int]]:
    """`(列號, 正規化代碼, 正規化上層代碼)` → （上層先寫的列號順序, 上層找不到的列號）。

    上層在科目表裡，或是已排進順序的列新增的科目時，這一列就可以寫；重複到沒有進展為止，
    剩下的（上層不存在或互相引用）是找不到上層的列。"""
    pending = list(rows)
    available = set(existing)
    order: list[int] = []
    while pending:
        ready = [r for r in pending if r[2] in available]
        if not ready:
            break
        for row_no, code, _parent in ready:
            order.append(row_no)
            available.add(code)
        done = {r[0] for r in ready}
        pending = [r for r in pending if r[0] not in done]
    return order, {r[0] for r in pending}


def _parent_missing(value: str) -> Problem:
    return Problem(
        409,
        "parent_missing",
        MESSAGES["parent_missing"].format(value=value),
        detail={"field": "parent_code"},
    )


def _account_precheck(
    ctx: CommandContext, _batch: ImpBatchRow, rows: list[NormalizedRow]
) -> list[RowResult]:
    checks = rules.Checks()
    company_id = ctx.require_workspace().id
    chart = chart_by_code(ctx.db, company_id)
    limits = {"code": coa.CODE_MAX, "name": coa.NAME_MAX}
    for r in rows:
        rules.too_long(checks, r, ACCOUNT, limits)
    dup = rules.dups(rows, lambda r: normalize_code(r.values["code"]))
    new_rows: list[tuple[int, str, str]] = []
    for r in rows:
        code = r.values["code"]
        found = chart.get(normalize_code(code))
        if r.row_no in dup:
            checks.error(
                r.row_no,
                "duplicate_in_file",
                **rules.field_params(ACCOUNT, "code"),
                value=code,
                other_row=dup[r.row_no],
            )
        elif found is not None:
            checks.error(
                r.row_no,
                "account_exists",
                **rules.field_params(ACCOUNT, "code"),
                value=code,
                name=found.name,
            )
        else:
            new_rows.append(
                (r.row_no, normalize_code(code), normalize_code(r.values["parent_code"]))
            )
    _order_checks(ctx.db, company_id, checks, rows, new_rows, chart)
    return checks.out()


def _order_checks(
    db: Session,
    company_id: uuid.UUID,
    checks: rules.Checks,
    rows: list[NormalizedRow],
    new_rows: list[tuple[int, str, str]],
    chart: dict[str, AccountRow],
) -> None:
    by_no = {r.row_no: r for r in rows}
    _order_list, missing = _order(new_rows, set(chart))
    with_entries = coa.accounts_with_entries(db, company_id)
    with_items = coa.accounts_with_open_items(db, company_id)
    linked = coa.linked_account_ids(db, company_id)
    held = coa.roles_by_account(db, company_id)
    first_child: set[uuid.UUID] = set()
    for row_no, _code, parent_key in new_rows:
        v = by_no[row_no].values
        parent = chart.get(parent_key)
        params = {**rules.field_params(ACCOUNT, "parent_code"), "value": v["parent_code"]}
        if row_no in missing:
            checks.error(row_no, "parent_missing", **params)
        elif parent is None:
            continue
        elif parent.archived_at is not None:
            checks.error(row_no, "parent_archived", **params, name=parent.name)
        elif parent.id in linked:
            checks.error(row_no, "parent_linked", **params, name=parent.name)
        elif parent.postable and parent.id in with_entries:
            checks.error(row_no, "parent_has_entries", **params, name=parent.name)
        elif parent.postable and parent.id in with_items:
            checks.error(row_no, "parent_has_open_items", **params, name=parent.name)
        elif parent.postable and parent.id not in first_child:
            first_child.add(parent.id)
            moving = [r for r in held.get(parent.id, []) if not roles.ROLES[r].parent]
            if moving:
                checks.warning(
                    row_no,
                    "parent_roles_move",
                    **params,
                    name=parent.name,
                    roles="、".join(roles.label(r) for r in moving),
                    child=v["code"],
                )


def _stored_code(code: str) -> str:
    """子專案 3 存科目代碼的寫法（`create_coded_child`：NFKC、去除前後空白）。"""
    return unicodedata.normalize("NFKC", code).strip()


def _account_commit(ctx: CommandContext, batch: ImpBatchRow, rows: list[ImpRowRow]) -> CommitResult:
    k = fileimport.get_kind(ACCOUNT.kind)
    assert k is not None
    company_id = ctx.require_workspace().id
    state.require_not_completed(ctx)
    typed = {r.row_no: fileimport.typed_values(k, r.values) for r in rows}
    chart = chart_by_code(ctx.db, company_id)
    codes = {key: a.code for key, a in chart.items()}
    keyed = [
        (row_no, normalize_code(v["code"]), normalize_code(v["parent_code"]))
        for row_no, v in typed.items()
    ]
    order, missing = _order(keyed, set(chart))
    if missing:
        row_no = min(missing)
        raise RowCommitError(row_no, _parent_missing(typed[row_no]["parent_code"]))
    for row_no in order:
        v = typed[row_no]
        parent_code = codes[normalize_code(v["parent_code"])]
        account_id = rules.row_call(
            row_no,
            lambda v=v, parent_code=parent_code: accounting_api.create_account(
                ctx, v["code"], v["name"], parent_code
            ),
        )
        codes[normalize_code(v["code"])] = _stored_code(v["code"])
        set_created_ref(ctx, batch.id, row_no, account_id)
    rules.finish(ctx, batch, ACCOUNT.kind, {"rows": len(order)})
    return CommitResult(str(batch.id), {"created": len(order), "skipped": 0})


# --- 科目期初餘額 ---------------------------------------------------------------------------


def _whole(value: Decimal) -> bool:
    return value == value.to_integral_value()


def _net(debit: int, credit: int, side: str) -> int:
    return debit - credit if side == "debit" else credit - debit


def control_labels(role: str) -> tuple[str, str]:
    """統制角色的（明細名稱, 單據名稱）：存貨角色是庫存期初開帳單；應收、應付本身
    （`accounting.opening.SIDE_ROLES` 的角色）是期初應收／應付明細；其他記未沖項目的角色
    （例如預付、預收）由角色名稱推得「期初{名稱}明細」、單據名稱是「單據」。"""
    if role in acc_opening.INVENTORY_ROLES:
        return CONTROL_DETAIL_LABELS["inventory"]
    for side, side_role in acc_opening.SIDE_ROLES.items():
        if role == side_role:
            return CONTROL_DETAIL_LABELS[side]
    return f"期初{roles.label(role)}明細", OTHER_DOC_LABEL


def mismatch_params(control: dict[str, Any], user: int) -> dict[str, str]:
    """`control_mismatch` 的參數（`status().control[]` 的一項與使用者填的數字）。"""
    detail_label, doc_label = control_labels(control["role"])
    y = voucher_messages.yuan
    return {
        "label": control["label"],
        "user": y(user),
        "detail_label": detail_label,
        "detail": y(control["amount"]),
        "diff": y(abs(user - control["amount"])),
        "doc_label": doc_label,
    }


def _controls(db: Session, company_id: uuid.UUID) -> dict[uuid.UUID, dict[str, Any]]:
    """統制科目 id → `accounting.opening.status().control[]` 的一項。"""
    return {uuid.UUID(c["account_id"]): c for c in acc_opening.status(db, company_id)["control"]}


def _amounts(checks: rules.Checks, r: NormalizedRow) -> tuple[int, int] | None:
    """借貸金額（整數元）；有問題時記下並回 None。"""
    debit, credit = r.values.get("debit"), r.values.get("credit")
    if debit is None and credit is None:
        checks.error(r.row_no, "amount_missing", field="debit")
        return None
    out: list[int] = []
    for key, value in (("debit", debit), ("credit", credit)):
        if value is None:
            out.append(0)
            continue
        params = {**rules.field_params(BALANCE, key), "value": rules.num(value)}
        if not _whole(value):
            checks.error(r.row_no, "money_integer", **params)
            return None
        if not 0 <= value < AMOUNT_MAX:
            checks.error(r.row_no, "money_invalid", **params)
            return None
        out.append(int(value))
    if out[0] and out[1]:
        checks.error(r.row_no, "both_sides", field="credit")
        return None
    return out[0], out[1]


def _balance_precheck(
    ctx: CommandContext, _batch: ImpBatchRow, rows: list[NormalizedRow]
) -> list[RowResult]:
    checks = rules.Checks()
    company_id = ctx.require_workspace().id
    if acc_opening.opening_voucher(ctx.db, company_id) is not None:
        # 開帳傳票已過帳：子專案 3 不接受修改期初餘額，寫入一定失敗，預檢就擋下
        for r in rows:
            checks.error(r.row_no, "opening_posted", field="code")
        return checks.out()
    chart = chart_by_code(ctx.db, company_id)
    controls = _controls(ctx.db, company_id)
    dup = rules.dups(rows, lambda r: normalize_code(r.values["code"]))
    for n, r in enumerate(rows, start=1):
        code = r.values["code"]
        params = {**rules.field_params(BALANCE, "code"), "value": code}
        account = chart.get(normalize_code(code))
        if n > acc_opening.LINES_MAX:
            checks.error(r.row_no, "too_many_accounts", field="code", max=acc_opening.LINES_MAX)
            continue
        if r.row_no in dup:
            checks.error(r.row_no, "duplicate_in_file", **params, other_row=dup[r.row_no])
            continue
        if account is None:
            checks.error(r.row_no, "account_missing", **params)
            continue
        amounts = _amounts(checks, r)
        control = controls.get(account.id)
        if control is None:
            if account.archived_at is not None or not account.postable:
                why = NOT_POSTABLE_ARCHIVED if account.archived_at else NOT_POSTABLE_PARENT
                checks.error(r.row_no, "account_not_postable", **params, name=account.name, why=why)
            elif account.requires_party:
                what = f"『{account.code} {account.name}』"
                message = acc_opening.party_account_message(ctx.db, company_id, account, what)
                checks.error(r.row_no, "party_required", field="code", message=message)
            continue
        if amounts is None:
            continue
        user = _net(*amounts, control["normal_side"])
        if user != control["amount"]:
            params = mismatch_params(control, user)
            checks.error(r.row_no, "control_mismatch", field="code", **params)
    return checks.out()


def _balance_commit(ctx: CommandContext, batch: ImpBatchRow, rows: list[ImpRowRow]) -> CommitResult:
    k = fileimport.get_kind(BALANCE.kind)
    assert k is not None
    company_id = ctx.require_workspace().id
    state.require_not_completed(ctx)
    typed = [(r.row_no, fileimport.typed_values(k, r.values)) for r in rows]
    for row_no, v in typed:
        if kinds.is_total_row(BALANCE.kind, v):
            raise RowCommitError(row_no, rules.total_row_problem())
    chart = chart_by_code(ctx.db, company_id)
    controls = _controls(ctx.db, company_id)
    lines: list[acc_opening.OpeningLineIn] = []
    for row_no, v in typed:
        account = chart.get(normalize_code(v["code"]))
        if account is None:
            message = MESSAGES["account_missing"].format(value=v["code"])
            raise RowCommitError(row_no, Problem(409, "account_missing", message))
        debit, credit = int(v.get("debit") or 0), int(v.get("credit") or 0)
        control = controls.get(account.id)
        if control is not None:
            user = _net(debit, credit, control["normal_side"])
            if user != control["amount"]:
                message = MESSAGES["control_mismatch"].format(**mismatch_params(control, user))
                raise RowCommitError(row_no, Problem(409, "control_mismatch", message))
        lines.append(acc_opening.OpeningLineIn(account.id, debit, credit))
        set_created_ref(ctx, batch.id, row_no, account.id)
    if typed:
        rules.row_call(typed[0][0], lambda: acc_opening.save(ctx, lines))
    rules.finish(ctx, batch, BALANCE.kind, {"rows": len(typed)})
    return CommitResult(str(batch.id), {"created": len(typed), "skipped": 0})


kinds.register(
    ACCOUNT.kind,
    precheck=_account_precheck,
    commit=_account_commit,
    params=finance_params(ACCOUNT),
)
kinds.register(
    BALANCE.kind,
    precheck=_balance_precheck,
    commit=_balance_commit,
    params=finance_params(BALANCE),
)
