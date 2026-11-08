"""委外加工精簡版（子專案 2 §5.9）：協力廠倉、發料到協力廠、委外完工入庫與加工費事件。

- 協力廠倉：每家委外供應商一個（`kind = "subcontractor"`、`nettable = false`、
  名稱「{供應商名稱}（委外）」、`party_id` 是供應商 id），委外工單下達時以 `ensure_warehouse` 建立；
  不計入可售量與 MRP。協力廠的剩料以調撥單從協力廠倉調回。
- 發料到協力廠（委外工單的領料單，見 `issues`）：自家倉 `subcontract_out`（負）、協力廠倉
  `subcontract_in`（正），加 `sent_qty`；委外完工入庫的倒扣料從協力廠倉扣（見 `fg_receipts`）。
- 加工費（元）：`fee_net`（`>= 0` 的整數）、`fee_tax_type`，稅以 `add_tax`；供應商發票號碼沿用
  進貨單的規則（`receipts.invoice_no`，格式錯誤 422 `invoice_no_invalid`）。已過帳的完工入庫單有
  加工費時寫一筆 `purchasing.subcontract_fee_posted`（`occurred_on` 是完工入庫的單據日期），
  作廢時以 `reversal.emit_reversal` 寫反向事件。加工費 0 元（`fee_net == 0`）視為已填，但不寫
  事件（沒有金額的傳票無從入帳），作廢時也就沒有反向事件。
- 成本結算用：`fees_by_receipt`、`missing_fees`。
"""

import uuid
from typing import Any

from sqlalchemy import and_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import Session

from src.core.money import INT_MAX
from src.core.problem import Problem
from src.core.tax import TAX_TYPES, add_tax
from src.modules.erp.common import docs, reversal, routes
from src.modules.erp.common.qty import format_qty
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory import warehouses
from src.modules.erp.inventory.entity import WarehouseRow
from src.modules.erp.manufacturing.wo_entity import FgReceiptRow, WorkOrderRow
from src.modules.erp.purchasing import lines as pur_lines
from src.modules.erp.purchasing import receipts
from src.platform import events, permissions
from src.platform.context import CommandContext

WAREHOUSE_KIND = "subcontractor"
SUFFIX = "（委外）"
FEE_EVENT = "purchasing.subcontract_fee_posted"
FEE_KEYS = frozenset({"fee_net", "fee_tax_type", "supplier_invoice_no", "supplier_invoice_date"})
DEFAULT_TAX_TYPE = "taxable"
FEE_PERMISSION = "purchasing:write"
SEND_HINT = "請先把材料發到協力廠（在工單按「發料到協力廠」），再做完工入庫。"


# --- 協力廠倉 ---------------------------------------------------------------------------


def _find_warehouse(ctx: CommandContext, supplier_id: uuid.UUID) -> WarehouseRow | None:
    company_id = ctx.require_workspace().id
    return ctx.db.execute(
        select(WarehouseRow).where(
            WarehouseRow.workspace_id == company_id,
            WarehouseRow.kind == WAREHOUSE_KIND,
            WarehouseRow.party_id == supplier_id,
        )
    ).scalar_one_or_none()


def ensure_warehouse(ctx: CommandContext, supplier_id: uuid.UUID) -> uuid.UUID:
    """這家供應商的協力廠倉，沒有時建立；已封存的改回使用中（封存時沒有庫存，不影響帳）。"""
    found = _find_warehouse(ctx, supplier_id)
    if found is not None:
        if found.archived_at is not None:
            found.archived_at = None
            found.row_version += 1
            found.updated_at = ctx.now
            ctx.db.add(found)
            ctx.db.flush()
        return found.id
    party, _profile = pur_lines.supplier(ctx, supplier_id, active=False)
    code, key = warehouses.auto_code(ctx)
    # 同時下達兩張同供應商的工單時，第二筆插入碰到唯一索引就不插入，改讀先建好的那一筆
    ctx.db.execute(
        pg_insert(WarehouseRow)
        .values(
            workspace_id=ctx.require_workspace().id,
            id=uuid.uuid4(),
            code=code,
            code_key=key,
            name=f"{party.name[: warehouses.NAME_MAX - len(SUFFIX)]}{SUFFIX}",
            kind=WAREHOUSE_KIND,
            nettable=False,
            party_id=party.id,
            row_version=1,
            created_at=ctx.now,
            updated_at=ctx.now,
        )
        .on_conflict_do_nothing(
            index_elements=["workspace_id", "party_id"],
            index_where=text("kind = 'subcontractor'"),
        )
    )
    found = _find_warehouse(ctx, party.id)
    assert found is not None
    return found.id


def warehouse_name(ctx: CommandContext, wo: WorkOrderRow) -> str:
    """委外工單的協力廠倉名稱「{供應商}（委外）」（不建立倉庫）。"""
    assert wo.subcontract and wo.supplier_id is not None
    found = _find_warehouse(ctx, wo.supplier_id)
    if found is not None:
        return found.name
    party, _profile = pur_lines.supplier(ctx, wo.supplier_id, active=False)
    return f"{party.name}{SUFFIX}"


def warehouse_of(ctx: CommandContext, wo: WorkOrderRow) -> uuid.UUID:
    """委外工單的協力廠倉（下達時已建立；舊資料沒有時補建）。"""
    assert wo.subcontract and wo.supplier_id is not None
    return ensure_warehouse(ctx, wo.supplier_id)


def with_send_hint(problem: Problem) -> Problem:
    """協力廠倉的庫存不足：在 A 的訊息後面加上「請先把材料發到協力廠」。"""
    if problem.code != "stock_insufficient":
        return problem
    return Problem(
        problem.status,
        problem.code,
        f"{problem.message}{SEND_HINT}",
        detail=problem.detail,
    )


# --- 加工費 -----------------------------------------------------------------------------


def has_fee_values(body: dict[str, Any]) -> bool:
    return any(body.get(k) not in (None, "") for k in FEE_KEYS)


def require_fee_permission(ctx: CommandContext) -> None:
    """加工費是應付帳款的來源：填寫（含帶著加工費過帳）要有 `purchasing:write`。"""
    if not permissions.has(ctx.roles, FEE_PERMISSION):
        raise Problem(
            403,
            "permission_denied",
            "委外加工費要由有採購權限的同事填寫；請把加工費欄位留空，過帳後再請他們補填",
        )


def not_subcontract() -> Problem:
    return dl.payload_invalid("這張工單不是委外加工，不能填寫加工費或供應商發票")


def _fee_net(value: object) -> int:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= INT_MAX:
        raise Problem(
            422,
            "payload_invalid",
            "加工費要填 0 以上的整數（元，未稅）",
            detail={"field": "fee_net"},
        )
    return value


def _tax_type(value: object) -> str:
    if value not in TAX_TYPES:
        raise Problem(
            422, "payload_invalid", "稅別要選應稅、零稅率或免稅", detail={"field": "fee_tax_type"}
        )
    return str(value)


def apply_fee(doc: FgReceiptRow, body: dict[str, Any]) -> None:
    """把 body 中有給的加工費欄位寫到完工入庫單（空值清除），並重算稅額與總額。"""
    if "fee_net" in body:
        value = body.get("fee_net")
        doc.fee_net = None if value in (None, "") else _fee_net(value)
    if "fee_tax_type" in body and body.get("fee_tax_type") not in (None, ""):
        doc.fee_tax_type = _tax_type(body.get("fee_tax_type"))
    if "supplier_invoice_no" in body:
        value = body.get("supplier_invoice_no")
        doc.supplier_invoice_no = None if value in (None, "") else receipts.invoice_no(value)
    if "supplier_invoice_date" in body:
        value = body.get("supplier_invoice_date")
        doc.supplier_invoice_date = (
            None
            if value in (None, "")
            else routes.parse_date(value, "date_invalid", "發票日期格式不正確")
        )
    if doc.fee_net is None:
        doc.fee_tax_type = doc.fee_tax = doc.fee_total = None
        return
    doc.fee_tax_type = doc.fee_tax_type or DEFAULT_TAX_TYPE
    _net, doc.fee_tax, doc.fee_total = add_tax(doc.fee_net, doc.fee_tax_type)  # type: ignore[arg-type]


def fee_payload(ctx: CommandContext, doc: FgReceiptRow, wo: WorkOrderRow) -> dict[str, Any]:
    company = ctx.require_workspace()
    profile = pur_lines.find_profile(ctx.db, company.id, wo.supplier_id)
    return {
        "schema": 1,
        "supplier_id": str(wo.supplier_id),
        "supplier_tax_id": profile.tax_id if profile else None,
        "payment_terms": {
            "kind": profile.payment_terms if profile else "cash",
            "terms_days": profile.terms_days if profile else 0,
        },
        "work_order_id": str(wo.id),
        "work_order_no": wo.doc_no,
        "fg_receipt_id": str(doc.id),
        "item_id": str(wo.item_id),
        "qty": format_qty(doc.qty),
        "tax_type": doc.fee_tax_type,
        "net": doc.fee_net,
        "tax": doc.fee_tax,
        "total": doc.fee_total,
        "supplier_invoice_no": doc.supplier_invoice_no,
        "supplier_invoice_date": (
            doc.supplier_invoice_date.isoformat() if doc.supplier_invoice_date else None
        ),
        "reversal": False,
    }


def emit_fee(ctx: CommandContext, doc: FgReceiptRow, wo: WorkOrderRow) -> int | None:
    """已過帳、有加工費的委外完工入庫單：寫一筆 `purchasing.subcontract_fee_posted`；
    加工費 0 元不寫事件，回傳 None。"""
    if not doc.fee_net:
        return None
    return events.emit(
        ctx, FEE_EVENT, dl.doc_ref(doc), fee_payload(ctx, doc, wo), occurred_on=doc.doc_date
    )


def reverse_fee(ctx: CommandContext, doc: FgReceiptRow) -> int | None:
    """作廢：已寫過加工費事件的，寫一筆金額取負的反向事件；沒有原事件回傳 None。"""

    def negate(payload: dict[str, Any]) -> None:
        for key in ("net", "tax", "total"):
            payload[key] = -payload[key]

    return reversal.emit_reversal(ctx, doc, FEE_EVENT, negate)


# --- 成本結算用 -------------------------------------------------------------------------


def _subcontract_receipts(company_id: uuid.UUID | str, yyyymm: str) -> Any:
    start, end = docs.month_range(yyyymm)
    return (
        select(FgReceiptRow, WorkOrderRow.doc_no)
        .join(
            WorkOrderRow,
            and_(
                WorkOrderRow.workspace_id == FgReceiptRow.workspace_id,
                WorkOrderRow.id == FgReceiptRow.work_order_id,
            ),
        )
        .where(FgReceiptRow.workspace_id == company_id, FgReceiptRow.status == docs.POSTED)
        .where(WorkOrderRow.subcontract.is_(True))  # type: ignore[attr-defined]
        .where(FgReceiptRow.doc_date >= start, FgReceiptRow.doc_date < end)
        .order_by(FgReceiptRow.doc_date, FgReceiptRow.doc_no)
    )


def fees_by_receipt(db: Session, company_id: uuid.UUID | str, yyyymm: str) -> dict[uuid.UUID, int]:
    """這個月已過帳（未作廢）的委外完工入庫單 → 加工費未稅（分）；還沒填加工費的不列。"""
    rows = db.execute(_subcontract_receipts(company_id, yyyymm)).all()
    return {doc.id: doc.fee_net * 100 for doc, _no in rows if doc.fee_net is not None}


def missing_fees(db: Session, company_id: uuid.UUID | str, yyyymm: str) -> list[dict[str, Any]]:
    """這個月已過帳、還沒填加工費的委外完工入庫單 `[{fg_receipt_id, doc_no, work_order_no}]`。"""
    rows = db.execute(_subcontract_receipts(company_id, yyyymm)).all()
    return [
        {"fg_receipt_id": str(doc.id), "doc_no": doc.doc_no, "work_order_no": wo_no}
        for doc, wo_no in rows
        if doc.fee_net is None
    ]
