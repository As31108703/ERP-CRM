"""搬遷的期初應收（`migration.receivable`）與期初應付（`migration.payable`）（細部設計 §5.3.2
第 6、7 項）：開帳日前還沒收付清的單據，逐列寫成子專案 3 的期初未沖項目
（`accounting.opening.add_open_item`），開帳傳票過帳時由它們決定應收、應付統制科目的金額。

這兩種資料要會計模組（`KindDef.requires_module`）：會計模組未啟用時上傳 409
`not_available_in_production`（精靈顯示「會計模組完成後開放」）；已完成開帳時上傳 409
`opening_completed`（寫入時同樣檢查）。上傳參數只接受空的或 `existing_policy = "skip"`。
不能只匯入沒有問題的列（`allow_partial=False`：部分匯入會讓合計對不起來）。

預檢（只讀；往來對象以編號 `normalize_code` 整批比對，不以名稱比對；客戶只比對客戶、
供應商只比對供應商）：
- 往來對象編號不存在 → `party_missing`；
- 金額有小數 → `money_integer`；未結清金額 ≤ 0、大於原金額，或超出範圍 → `amount_invalid`；
- 單據日期在開帳日當天或之後 → `doc_after_opening`；到期日早於單據日期 → `due_before_doc`；
- 單據號碼、發票號碼太長 → `text_too_long`；
- 同一（往來對象, 單據號碼）兩列 → `duplicate_in_file`；已經有同一（往來對象, 單據號碼）的期初
  未沖項目 → `opening_exists`（單據號碼以 `normalize_code` 比對）。

寫入（背景工作，系統身分代表確認的人；不呼叫 `permissions.check`）：逐列
`add_open_item(ctx, side, party_id, doc_no, doc_date, due_date, original_amount, open_amount,
invoice_no)`，`created_ref` 是期初未沖項目 id。開帳傳票已過帳時 SP3 回 409 `opening_posted`
（訊息請使用者先沖回開帳傳票），與其他 `Problem` 一樣以 `RowCommitError` 拋出、整批回滾；
使用者取消略過的合計列也是。期初未沖項目的修改與移除走子專案 3 的期初餘額頁（本模組不另做）。
"""

import uuid
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any

from src.core.problem import Problem
from src.modules.erp.accounting.opening import service as acc_opening
from src.modules.erp.accounting.voucher.service import AMOUNT_MAX
from src.modules.erp.common.settings import opening_date
from src.modules.erp.inventory.codes import normalize_code
from src.modules.migration import fields, kinds, lookup, rules, state
from src.modules.migration.messages import OPENING_EXISTS_ITEM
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

ACCOUNTING = "accounting"
AMOUNTS = ("original_amount", "open_amount")


def _slash(day: date) -> str:
    return day.strftime("%Y/%m/%d")


def _not_available() -> Problem:
    return Problem(409, "not_available_in_production", "會計模組完成後開放")


def _upload_params(kdef: fields.KindDef) -> kinds.Params:
    base = kinds.params_for(kdef)

    def check(ctx: CommandContext, body: dict[str, Any]) -> dict[str, Any]:
        out = base(ctx, body)
        company = ctx.require_workspace()
        if ACCOUNTING not in company.modules:
            raise _not_available()
        if state.opening_completed(ctx.db, company.id):
            raise state.opening_completed_problem()
        return out

    return check


def _whole(value: Decimal) -> bool:
    return value == value.to_integral_value()


def _check_amounts(checks: rules.Checks, kdef: fields.KindDef, r: NormalizedRow) -> None:
    v = r.values
    whole = True
    for key in AMOUNTS:
        if not _whole(v[key]):
            whole = False
            checks.error(
                r.row_no, "money_integer", **rules.field_params(kdef, key), value=rules.num(v[key])
            )
    if not whole:
        return
    original, remaining = v["original_amount"], v["open_amount"]
    if not (0 < remaining <= original < AMOUNT_MAX):
        checks.error(
            r.row_no,
            "amount_invalid",
            field="open_amount",
            open_label=kdef.field("open_amount").label,
            open_amount=rules.num(remaining),
            original_amount=rules.num(original),
        )


def _precheck(side: str, collection: str, kdef: fields.KindDef) -> Callable[..., list[RowResult]]:
    party_label = kdef.field("party_code").label.removesuffix("編號")

    def precheck(
        ctx: CommandContext, _batch: ImpBatchRow, rows: list[NormalizedRow]
    ) -> list[RowResult]:
        checks = rules.Checks()
        company_id = ctx.require_workspace().id
        day = opening_date(ctx.db, company_id)
        matches = lookup.parties_by_code(
            ctx.db, company_id, collection, (r.values["party_code"] for r in rows), ()
        )
        party_of: dict[int, uuid.UUID] = {}
        for r in rows:
            v = r.values
            code = v["party_code"]
            ref = matches.by_code.get(normalize_code(code))
            if ref is None:
                checks.error(
                    r.row_no,
                    "party_missing",
                    **rules.field_params(kdef, "party_code"),
                    value=code,
                    party_label=party_label,
                )
            else:
                party_of[r.row_no] = ref.party_id
            limits = {"doc_no": acc_opening.DOC_NO_MAX, "invoice_no": acc_opening.DOC_NO_MAX}
            rules.too_long(checks, r, kdef, limits)
            _check_amounts(checks, kdef, r)
            if v["doc_date"] >= day:
                checks.error(
                    r.row_no,
                    "doc_after_opening",
                    field="doc_date",
                    value=_slash(v["doc_date"]),
                    opening_date=_slash(day),
                )
            elif v.get("due_date") is not None and v["due_date"] < v["doc_date"]:
                checks.error(
                    r.row_no,
                    "due_before_doc",
                    field="due_date",
                    value=_slash(v["due_date"]),
                    doc_date=_slash(v["doc_date"]),
                )
        dup = rules.dups(
            rows,
            lambda r: (normalize_code(r.values["party_code"]), normalize_code(r.values["doc_no"])),
        )
        existing = lookup.opening_item_keys(ctx.db, company_id, side, party_of.values())
        for r in rows:
            doc_no = r.values["doc_no"]
            if r.row_no in dup:
                checks.error(
                    r.row_no,
                    "duplicate_in_file",
                    **rules.field_params(kdef, "doc_no"),
                    value=doc_no,
                    other_row=dup[r.row_no],
                )
            elif (party_of.get(r.row_no), normalize_code(doc_no)) in existing:
                checks.error(
                    r.row_no,
                    "opening_exists",
                    field="doc_no",
                    target=f"{party_label} {r.values['party_code']} 的單據 {doc_no}",
                    hint=OPENING_EXISTS_ITEM,
                )
        return checks.out()

    return precheck


def _commit(side: str, collection: str, kind: str) -> Callable[..., CommitResult]:
    def commit(ctx: CommandContext, batch: ImpBatchRow, rows: list[ImpRowRow]) -> CommitResult:
        k = fileimport.get_kind(kind)
        assert k is not None
        company_id = ctx.require_workspace().id
        if state.opening_completed(ctx.db, company_id):
            raise state.opening_completed_problem()
        typed = [(r.row_no, fileimport.typed_values(k, r.values)) for r in rows]
        for row_no, v in typed:
            if kinds.is_total_row(kind, v):
                raise RowCommitError(row_no, rules.total_row_problem())
        matches = lookup.parties_by_code(
            ctx.db, company_id, collection, (v["party_code"] for _, v in typed), ()
        )
        for row_no, v in typed:
            party_id = matches.by_code[normalize_code(v["party_code"])].party_id
            item_id = rules.row_call(
                row_no,
                lambda v=v, party_id=party_id: acc_opening.add_open_item(
                    ctx,
                    side,  # type: ignore[arg-type]
                    party_id,
                    v["doc_no"],
                    v["doc_date"],
                    v.get("due_date"),
                    int(v["original_amount"]),
                    int(v["open_amount"]),
                    v.get("invoice_no"),
                ),
            )
            set_created_ref(ctx, batch.id, row_no, item_id)
        rules.finish(ctx, batch, kind, {"rows": len(typed)})
        return CommitResult(str(batch.id), {"created": len(typed), "skipped": 0})

    return commit


for _kdef, _side, _collection in (
    (fields.RECEIVABLE, "receivable", "customers"),
    (fields.PAYABLE, "payable", "suppliers"),
):
    kinds.register(
        _kdef.kind,
        precheck=_precheck(_side, _collection, _kdef),
        commit=_commit(_side, _collection, _kdef.kind),
        params=_upload_params(_kdef),
    )
