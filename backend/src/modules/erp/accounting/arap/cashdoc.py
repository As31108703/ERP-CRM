"""收款單與付款單共用的流程（兩者對稱，差別由 `CashSpec` 與各自的分錄決定）。

- 建立／修改草稿：檢查欄位、往來對象、銀行帳戶、要沖的未沖項目（同公司、同方向、同往來對象、
  不超過未沖金額）與「勾選合計不能超過可抵金額」；只檢查開帳日（草稿不記帳）；
- 確認（`post`）：重新檢查後產生自動傳票（`kind = "auto"`、`source_kind` 是單據表名稱），把傳票
  產生的項目與勾選的項目逐筆配對（`open_items.match`），支票另建 `acc_check`；
- 作廢：草稿直接作廢；已確認的先取消配對再沖回傳票（`common.undo`），還沒兌現的支票改為作廢。
  支票已兌現或退票、多收（多付）的部分已經被抵用時不能作廢（`void.reason` 說明原因）。
- `bank_line_id`（只在建立時寫入）：建立與確認時都以 `recon.links.check` 檢查（明細還沒對上、
  沒有被別張單據占用、匯款、同帳戶、同方向、銀行金額相同：收款 `amount`、付款 `amount + fee`）；
  確認時把明細標為對上這張單據，作廢已確認的單據時放回「還沒對上」。
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select

from src.core.problem import Problem
from src.modules.erp import date_guard
from src.modules.erp.accounting.arap import common
from src.modules.erp.accounting.arap.entity import CheckRow
from src.modules.erp.accounting.archive import attachments
from src.modules.erp.accounting.recon import links
from src.modules.erp.accounting.voucher import messages, open_items
from src.modules.erp.accounting.voucher import service as voucher_service
from src.modules.erp.accounting.voucher.entity import OpenItemRow, VoucherLineRow
from src.modules.erp.accounting.voucher.service import LineIn, VoucherIn
from src.modules.erp.common import docs, master
from src.platform.context import CommandContext

BASE_KEYS = frozenset(
    {
        "party_kind",
        "party_id",
        "doc_date",
        "method",
        "amount",
        "fee",
        "allocations",
        "bank_account_id",
        "check_no",
        "check_due_date",
        "notes",
    }
)


@dataclass(frozen=True)
class Parsed:
    party_kind: str | None
    party_id: uuid.UUID | None
    doc_date: Any
    method: str
    bank_account_id: uuid.UUID | None
    check_no: str | None
    check_due_date: Any
    amount: int
    fee: int
    allocs: list[tuple[uuid.UUID, int]]
    notes: str | None
    extra: dict[str, Any]


# 單據、往來對象、可抵金額 → 分錄（不含沖帳項目的列；由 `post` 依勾選加上）
LinesFn = Callable[[CommandContext, Any, int], list[LineIn]]


@dataclass(frozen=True)
class CashSpec:
    kind: str
    model: type[Any]
    alloc_model: type[Any]
    prefix: str
    # 未沖項目的方向（`receivable`／`payable`）與要沖的那一邊（應收是借方、應付是貸方）
    side: str
    item_dc: str
    party_kinds: tuple[str, ...]
    allow_no_party: bool
    party_noun: str
    # 「收款」「付款」與動詞（「收」「付」）
    noun: str
    verb: str
    post_label: str
    # 這張單據的額外欄位（收款的 excess_as）：body → 欄位值
    extra_keys: frozenset[str]
    parse_extra: Callable[[dict[str, Any], Any], dict[str, Any]]
    # 可抵金額（收款含對方少匯的匯費，付款不含）
    usable: Callable[[int, int], int]
    exceeds_code: str
    exceeds_message: Callable[[int, int, int], str]
    # 錢那一邊與匯費、多收多付的分錄
    money_lines: LinesFn
    excess_label: Callable[[Any, int], str | None]
    # 原始憑證附件的擁有者種類（`archive.attachments`）
    attachment_owner: str
    # 單據在銀行帳戶的金額（存入為正、支出為負）：(amount, fee) → 金額，對銀行明細用
    bank_movement: Callable[[int, int], int]


# --- 解析 -------------------------------------------------------------------------------------


def parse(ctx: CommandContext, spec: CashSpec, body: dict[str, Any], current: Any | None) -> Parsed:
    allowed = BASE_KEYS | spec.extra_keys | ({"bank_line_id"} if current is None else frozenset())
    common.only_keys(body, frozenset(allowed))
    kind = body.get("party_kind")
    if kind is None and body.get("party_id") is None and spec.allow_no_party:
        party_kind, party_id = None, None
    else:
        party_kind, party_id = common.party(
            ctx, kind, body.get("party_id"), spec.party_kinds, spec.party_noun
        )
    when = common.doc_date(ctx, body.get("doc_date"), spec.kind, common.ONLY_OPENING)
    method = body.get("method")
    if method not in common.METHOD_LABELS:
        raise common.invalid("請選擇方式：匯款、現金或支票")
    bank_id = None
    if method == common.BANK:
        bank_id = common.bank_account(ctx, body.get("bank_account_id")).id
    elif body.get("bank_account_id") not in (None, ""):
        raise common.invalid("只有匯款要選銀行帳戶")
    check_no = check_due = None
    if method == common.CHECK:
        check_no = common.text(body.get("check_no"), "check_no", common.CHECK_NO_MAX)
        due = body.get("check_due_date")
        if check_no is None or due in (None, ""):
            raise common.invalid("支票要填票號與到期日")
        check_due = common.date_value(due, "支票到期日")
        if party_kind is None:
            raise common.invalid(f"開支票要選{spec.party_noun}")
    elif body.get("check_no") not in (None, "") or body.get("check_due_date") not in (None, ""):
        raise common.invalid("只有支票要填票號與到期日")
    total = common.amount(body.get("amount"), f"{spec.noun}金額", positive=True)
    fee = common.amount(body.get("fee", 0), "匯費", positive=False)
    if fee and method != common.BANK:
        raise common.invalid("只有匯款會有匯費；現金或支票請把匯費留白")
    allocs = common.parse_allocs(body.get("allocations"))
    extra = spec.parse_extra(body, current)
    if current is None and body.get("bank_line_id") not in (None, ""):
        extra["bank_line_id"] = master.id_value(
            body.get("bank_line_id"), "bank_line_id", code="payload_invalid"
        )
    return Parsed(
        party_kind=party_kind,
        party_id=party_id,
        doc_date=when,
        method=str(method),
        bank_account_id=bank_id,
        check_no=check_no,
        check_due_date=check_due,
        amount=total,
        fee=fee,
        allocs=allocs,
        notes=common.notes(body),
        extra=extra,
    )


def check_allocs(
    ctx: CommandContext,
    spec: CashSpec,
    party_kind: str | None,
    party_id: uuid.UUID | None,
    allocs: list[tuple[uuid.UUID, int]],
    usable: int,
) -> dict[uuid.UUID, OpenItemRow]:
    items = common.load_items(ctx, [item_id for item_id, _ in allocs])
    for item_id, wanted in allocs:
        item = items[item_id]
        if item.side != spec.side or item.dc != spec.item_dc:
            raise common.invalid(f"「{common.item_label(item)}」不是可以在{spec.noun}單沖的單據")
        if (item.party_kind, item.party_id) != (party_kind, party_id):
            who = spec.party_noun if party_kind is not None else "「其他」"
            raise common.invalid(f"「{common.item_label(item)}」不是這位{who}的單據")
        if wanted > item.open_amount:
            raise common.exceeds(item, wanted, spec.verb)
    allocated = sum(a for _, a in allocs)
    if allocated > usable:
        raise Problem(
            422, spec.exceeds_code, spec.exceeds_message(allocated, usable, usable - allocated)
        )
    if party_id is None and allocated < usable:
        raise common.invalid(
            f"{spec.noun}給「其他」時，金額要等於勾選的合計"
            f"（現在多了 {common.yuan(usable - allocated)} 元）"
        )
    return items


def _alloc_rows(spec: CashSpec, allocs: list[tuple[uuid.UUID, int]]) -> list[Any]:
    return [
        spec.alloc_model(doc_id=uuid.uuid4(), line_no=0, open_item_id=item_id, amount=a)
        for item_id, a in allocs
    ]


def _apply(doc: Any, p: Parsed) -> None:
    doc.party_kind = p.party_kind
    doc.party_id = p.party_id
    doc.doc_date = p.doc_date
    doc.method = p.method
    doc.bank_account_id = p.bank_account_id
    doc.check_no = p.check_no
    doc.check_due_date = p.check_due_date
    doc.amount = p.amount
    doc.fee = p.fee
    doc.notes = p.notes
    for key, value in p.extra.items():
        setattr(doc, key, value)


# --- 命令 -------------------------------------------------------------------------------------


def _check_line(
    ctx: CommandContext,
    spec: CashSpec,
    line_id: uuid.UUID,
    doc_id: uuid.UUID | None,
    method: str,
    bank_account_id: uuid.UUID | None,
    amount: int,
    fee: int,
) -> Any:
    return links.check(
        ctx,
        line_id,
        kind=spec.kind,
        doc_id=doc_id,
        bank_method=method == common.BANK,
        bank_account_id=bank_account_id,
        movement=spec.bank_movement(amount, fee),
        fee=fee,
    )


def create(ctx: CommandContext, spec: CashSpec, body: dict[str, Any]) -> str:
    p = parse(ctx, spec, body, None)
    check_allocs(ctx, spec, p.party_kind, p.party_id, p.allocs, spec.usable(p.amount, p.fee))
    line_id = p.extra.get("bank_line_id")
    if line_id is not None:
        _check_line(ctx, spec, line_id, None, p.method, p.bank_account_id, p.amount, p.fee)
    doc = docs.new_doc(ctx, spec.model, doc_date=p.doc_date, amount=p.amount, method=p.method)
    _apply(doc, p)
    ctx.db.add(doc)
    ctx.db.flush()
    docs.replace_lines(ctx, spec.alloc_model, doc, _alloc_rows(spec, p.allocs))
    return str(doc.id)


def update(
    ctx: CommandContext, spec: CashSpec, body: dict[str, Any], doc_id: str, version: int
) -> str:
    doc = docs.load(ctx, spec.model, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="修改")
    p = parse(ctx, spec, body, doc)
    check_allocs(ctx, spec, p.party_kind, p.party_id, p.allocs, spec.usable(p.amount, p.fee))
    _apply(doc, p)
    docs.replace_lines(ctx, spec.alloc_model, doc, _alloc_rows(spec, p.allocs))
    docs.touch(ctx, doc)
    return str(doc.id)


def allocs_of(ctx: CommandContext, spec: CashSpec, doc: Any) -> list[Any]:
    m: Any = spec.alloc_model
    stmt = (
        select(m).where(m.workspace_id == doc.workspace_id, m.doc_id == doc.id).order_by(m.line_no)
    )
    return list(ctx.db.execute(stmt).scalars())


def summary_text(ctx: CommandContext, spec: CashSpec, doc: Any) -> str:
    company_id = ctx.require_workspace().id
    who = common.party_name(ctx.db, company_id, doc.party_kind, doc.party_id) or "其他"
    return f"{spec.noun} {doc.doc_no} {who}"


def post(
    ctx: CommandContext, spec: CashSpec, body: dict[str, Any], doc_id: str, version: int
) -> str:
    common.only_keys(body, frozenset())
    doc = docs.load(ctx, spec.model, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb=spec.post_label)
    company_id = ctx.require_workspace().id
    date_guard.check(ctx, doc.doc_date, spec.kind, only=common.ONLY_ACCOUNTING)
    if doc.bank_account_id is not None:
        common.bank_account(ctx, str(doc.bank_account_id))
    if doc.party_id is not None and (
        voucher_service.party_kind_of(ctx.db, company_id, doc.party_id) != doc.party_kind
    ):
        raise common.record_missing(spec.party_noun)
    rows = allocs_of(ctx, spec, doc)
    allocs = [(r.open_item_id, r.amount) for r in rows]
    usable = spec.usable(doc.amount, doc.fee)
    items = check_allocs(ctx, spec, doc.party_kind, doc.party_id, allocs, usable)
    line = None
    if doc.bank_line_id is not None:
        line = _check_line(
            ctx,
            spec,
            doc.bank_line_id,
            doc.id,
            doc.method,
            doc.bank_account_id,
            doc.amount,
            doc.fee,
        )
    # 要沖的項目依科目合併成一列（沖帳那一邊：收款貸、付款借）
    by_account: dict[uuid.UUID, int] = {}
    for item_id, a in allocs:
        account_id = items[item_id].account_id
        by_account[account_id] = by_account.get(account_id, 0) + a
    settle_debit = spec.item_dc == "credit"
    item_lines = [
        LineIn(
            account_id=account_id,
            debit=total if settle_debit else 0,
            credit=0 if settle_debit else total,
            party_kind=doc.party_kind,
            party_id=doc.party_id,
            memo=f"{spec.noun} {doc.doc_no}",
        )
        for account_id, total in by_account.items()
    ]
    excess = usable - sum(a for _, a in allocs)
    lines = item_lines + spec.money_lines(ctx, doc, excess)
    voucher_id = voucher_service.create_and_post(
        ctx,
        VoucherIn(
            voucher_date=doc.doc_date,
            summary=summary_text(ctx, spec, doc),
            lines=lines,
            kind=messages.AUTO,
            source_kind=spec.kind,
            source_id=str(doc.id),
            source_doc_kind=spec.kind,
            source_doc_id=doc.id,
            source_doc_no=doc.doc_no,
        ),
    )
    posted = voucher_service.lines_of(ctx.db, company_id, voucher_id)
    created = _created_items(posted, set(by_account), settle_debit)
    for item_id, a in allocs:
        mine = created[items[item_id].account_id]
        debit, credit = (mine, item_id) if settle_debit else (item_id, mine)
        open_items.match(
            ctx,
            debit,
            credit,
            a,
            source_kind=spec.kind,
            source_id=str(doc.id),
            matched_on=doc.doc_date,
        )
    if doc.method == common.CHECK:
        _new_check(ctx, spec, doc)
    if line is not None:
        links.mark_matched(
            ctx, line, kind=spec.kind, doc_id=doc.id, doc_no=doc.doc_no, voucher_id=voucher_id
        )
    docs.mark_posted(ctx, doc)
    return str(doc.id)


def _created_items(
    lines: list[VoucherLineRow], accounts: set[uuid.UUID], settle_debit: bool
) -> dict[uuid.UUID, uuid.UUID]:
    out: dict[uuid.UUID, uuid.UUID] = {}
    for line in lines:
        on_side = line.debit > 0 if settle_debit else line.credit > 0
        if line.account_id in accounts and on_side and line.account_id not in out:
            if line.open_item_id is None:
                raise Problem(
                    409,
                    "account_role_missing",
                    "要沖的單據所在的科目已經不逐筆記錄未沖項目（科目角色被移走了），"
                    "請記帳士確認科目設定後再試",
                )
            out[line.account_id] = line.open_item_id
    return out


def _new_check(ctx: CommandContext, spec: CashSpec, doc: Any) -> None:
    incoming = spec.side == open_items.RECEIVABLE
    ctx.db.add(
        CheckRow(
            company_id=doc.workspace_id,
            id=uuid.uuid4(),
            direction="in" if incoming else "out",
            check_no=doc.check_no,
            due_date=doc.check_due_date,
            amount=doc.amount,
            party_kind=doc.party_kind,
            party_id=doc.party_id,
            status="holding",
            receipt_id=doc.id if incoming else None,
            payment_id=None if incoming else doc.id,
            created_at=ctx.now,
            updated_at=ctx.now,
        )
    )
    ctx.db.flush()


def check_of(ctx: CommandContext, spec: CashSpec, doc: Any) -> CheckRow | None:
    column = CheckRow.receipt_id if spec.side == open_items.RECEIVABLE else CheckRow.payment_id
    stmt = select(CheckRow).where(CheckRow.company_id == doc.workspace_id, column == doc.id)
    return ctx.db.execute(stmt).scalars().first()


def blockers(ctx: CommandContext, spec: CashSpec, doc: Any) -> list[docs.VoidBlocker]:
    if doc.status != docs.POSTED:
        return []
    out: list[docs.VoidBlocker] = []
    check = check_of(ctx, spec, doc)
    if check is not None and check.status != "holding":
        state = "兌現" if check.status == "cleared" else "退票"
        out.append(
            docs.VoidBlocker(
                f"支票 {check.check_no} 已經{state}，不能作廢這張{spec.noun}單",
            )
        )
    if common.used_elsewhere(ctx.db, doc.workspace_id, spec.kind, doc.id):
        out.append(
            docs.VoidBlocker(
                f"這張{spec.noun}單多{spec.verb}的錢已經在沖帳時抵用了，請先取消那張沖帳，"
                "再作廢這張單據"
            )
        )
    return out


def void(
    ctx: CommandContext, spec: CashSpec, body: dict[str, Any], doc_id: str, version: int
) -> str:
    common.only_keys(body, frozenset({"reason"}))
    reason = docs.void_reason(body.get("reason"))
    doc = docs.load(ctx, spec.model, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, docs.POSTED, verb="作廢")
    if doc.status == docs.POSTED:
        # 先把作廢會動到的項目一次依 id 排序加鎖（單據傳票建立的項目、單據每筆沖帳的兩邊，
        # 以及它們的沖回對象），再判斷「多收（多付）的部分有沒有被抵用」：與並行的沖帳同一個
        # 加鎖順序，之後 unmatch 再鎖這些列不會有反向等待
        company_id = doc.workspace_id
        ids: set[uuid.UUID] = set()
        voucher = common.posted_voucher(ctx.db, company_id, spec.kind, doc.id)
        if voucher is not None:
            ids |= {i.id for i in common.voucher_items(ctx.db, company_id, voucher.id)}
        for m in common.active_matches(ctx.db, company_id, spec.kind, doc.id):
            ids |= {m.debit_item_id, m.credit_item_id}
        ids |= open_items.reversal_counterparts(ctx, company_id, ids)
        open_items.lock_items(ctx.db, company_id, list(ids))
        docs.ensure_voidable(blockers(ctx, spec, doc))
        common.undo(ctx, spec.kind, doc, reason)
        links.release(ctx, spec.kind, doc.id)
        check = check_of(ctx, spec, doc)
        if check is not None:
            check.status = "voided"
            check.row_version += 1
            check.updated_at = ctx.now
            ctx.db.add(check)
    docs.mark_voided(ctx, doc, reason)
    return str(doc.id)


# --- 輸出 -------------------------------------------------------------------------------------


def _actions(doc: Any, spec: CashSpec) -> tuple[dict[str, str] | None, list[dict[str, str]]]:
    if doc.status != docs.DRAFT:
        return None, []
    noun = f"{spec.noun}單"
    return {"verb": "post", "label": spec.post_label}, [
        {"verb": "update", "label": f"修改{noun}"},
        {"verb": "void", "label": f"作廢{noun}"},
    ]


def out(ctx: CommandContext, spec: CashSpec, doc: Any) -> dict[str, Any]:
    company_id = ctx.require_workspace().id
    rows = allocs_of(ctx, spec, doc)
    items = {
        row.id: row
        for row in ctx.db.execute(
            select(OpenItemRow).where(
                OpenItemRow.company_id == company_id,
                OpenItemRow.id.in_([r.open_item_id for r in rows]),  # type: ignore[attr-defined]
            )
        ).scalars()
    }
    allocations = [
        {
            "open_item_id": str(r.open_item_id),
            "amount": r.amount,
            "doc_no": items[r.open_item_id].doc_no if r.open_item_id in items else None,
            "doc_kind": items[r.open_item_id].doc_kind if r.open_item_id in items else None,
            "doc_id": (
                str(items[r.open_item_id].doc_id)
                if r.open_item_id in items and items[r.open_item_id].doc_id is not None
                else None
            ),
            "doc_date": (
                items[r.open_item_id].doc_date.isoformat() if r.open_item_id in items else None
            ),
        }
        for r in rows
    ]
    next_action, secondary = _actions(doc, spec)
    blocked = blockers(ctx, spec, doc)
    data = docs.header_out(
        doc,
        lines=allocations,
        flow=[],
        void=docs.void_out(blocked, allowed_status=doc.status in (docs.DRAFT, docs.POSTED)),
        next_action=next_action,
    )
    excess = spec.usable(doc.amount, doc.fee) - sum(r.amount for r in rows)
    check = check_of(ctx, spec, doc)
    data.update(
        {
            "status_label": docs.status_label(doc),
            "secondary_actions": secondary,
            "party_kind": doc.party_kind,
            "party_id": str(doc.party_id) if doc.party_id is not None else None,
            "party_name": common.party_name(ctx.db, company_id, doc.party_kind, doc.party_id),
            "method": doc.method,
            "method_label": common.METHOD_LABELS[doc.method],
            "bank_account_id": str(doc.bank_account_id) if doc.bank_account_id else None,
            "bank_account_name": common.bank_name(ctx.db, company_id, doc.bank_account_id),
            "check_no": doc.check_no,
            "check_due_date": doc.check_due_date.isoformat() if doc.check_due_date else None,
            "check_status": check.status if check is not None else None,
            "amount": doc.amount,
            "fee": doc.fee,
            "allocations": allocations,
            "excess_label": spec.excess_label(doc, excess),
            "bank_line_id": str(doc.bank_line_id) if doc.bank_line_id else None,
            "vouchers": common.vouchers_of(ctx.db, company_id, spec.kind, doc.id),
            "attachments": attachments.of_owner(ctx.db, company_id, spec.attachment_owner, doc.id),
        }
    )
    return data


def summary(ctx: CommandContext, spec: CashSpec, doc: Any) -> dict[str, Any]:
    company_id = ctx.require_workspace().id
    return {
        "id": str(doc.id),
        "doc_no": doc.doc_no,
        "doc_date": doc.doc_date.isoformat(),
        "status": doc.status,
        "party_kind": doc.party_kind,
        "party_name": common.party_name(ctx.db, company_id, doc.party_kind, doc.party_id),
        "method": doc.method,
        "method_label": common.METHOD_LABELS[doc.method],
        "total": doc.amount,
        "row_version": doc.row_version,
    }
