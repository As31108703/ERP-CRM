"""正式模式的新手引導判定：直接查詢資料表，不建整份快照（細部設計 §9 第 4 點、子專案 2 §5.15）。

- history 只取引導步驟用到的 action，且 `seq > started_version`（正式模式的版本就是 seq）；
- result 所指的紀錄以 id 查詢目前的狀態：公司本身、這家公司的邀請、crm 紀錄（客戶、供應商）、
  商品（型別與是否封存）、BOM（狀態）、會計的銀行帳戶（是否封存）與傳票（狀態），以及登記過的
  單據（`docs.doc_tables()`，帶 `status` 與是否已生效 `active`）；出貨單所屬的訂單、完工入庫單
  所屬的工單一併查出（`order_id`、`work_order_id`），判定「訂單全部出貨」「工單已完工」；
  進貨單另帶明細的商品型別（`item_types`）；
- 期初餘額看現在的狀態（`facts["acc_opening"]`：已過帳、沒有期初餘額或草稿），沖回後就不算完成；
- `cost_close_hint`：今天所在月份晚於開帳月、而開帳月還沒結算時為 true，只是提示，不列入完成條件。
"""

import uuid
from typing import Any

from sqlalchemy import select as sa_select
from sqlmodel import Session, col, select

from src.core import clock
from src.modules.company.entity import MODULE as COMPANY_MODULE
from src.modules.company.entity import InvitationRow
from src.modules.crm.entity import CrmRecordRow
from src.modules.erp.accounting.coa.entity import AccBankAccountRow
from src.modules.erp.accounting.opening import service as acc_opening
from src.modules.erp.accounting.voucher.entity import VoucherRow
from src.modules.erp.common import docs
from src.modules.erp.costing import api as costing_api
from src.modules.erp.costing.compute import month_of
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.manufacturing.entity import MfgBomRow
from src.modules.erp.purchasing.entity import ReceiptLineRow, ReceiptRow
from src.modules.guide.entity import GUIDED, GuideStateRow
from src.modules.guide.evaluate import evaluate_production
from src.modules.guide.flows import (
    PRODUCTION_FLOWS,
    PRODUCTION_SETUP_STEPS,
    PRODUCTION_SETUP_VARIANTS,
)
from src.platform.context import HistoryRow, WorkspaceRow
from src.platform.events import TAIPEI

_ACTIONS = tuple(
    sorted(
        {a for s in PRODUCTION_SETUP_STEPS for a in s.actions}
        | {a for v in PRODUCTION_SETUP_VARIANTS.values() for s in v.values() for a in s.actions}
        | {a for f in PRODUCTION_FLOWS.values() for s in f.steps for a in s.actions}
    )
)
# 單據之間的關聯欄位：查出這些欄位所指的單據（例如出貨單 → 訂單）
_LINKS = ("order_id", "work_order_id")
_RECEIPT_KIND = ReceiptRow.__tablename__
_BOM_KIND = MfgBomRow.__tablename__


def _history(db: Session, workspace: WorkspaceRow, since: int) -> list[dict[str, Any]]:
    stmt = (
        select(HistoryRow)
        .where(
            HistoryRow.workspace_id == workspace.id,
            col(HistoryRow.seq) > since,
            col(HistoryRow.action).in_(_ACTIONS),
        )
        .order_by(col(HistoryRow.seq))
    )
    return [{"action": h.action, "result": h.result, "version": h.seq or 0} for h in db.exec(stmt)]


def _ids(history: list[dict[str, Any]]) -> list[uuid.UUID]:
    out = []
    for h in history:
        try:
            out.append(uuid.UUID(h["result"]))
        except (TypeError, ValueError):
            continue
    return out


def _docs(db: Session, workspace: WorkspaceRow, ids: list[uuid.UUID]) -> dict[str, dict[str, Any]]:
    """登記過的單據中 id 在 `ids` 的紀錄（id 是 uuid4，在所有單據表之間唯一）。"""
    out: dict[str, dict[str, Any]] = {}
    if not ids:
        return out
    for table in docs.doc_tables():
        model: Any = table.model
        links = [name for name in _LINKS if name in model.model_fields]
        columns = [model.id, model.status, *(getattr(model, name) for name in links)]
        stmt = sa_select(*columns).where(model.workspace_id == workspace.id, model.id.in_(ids))
        for row in db.execute(stmt):
            status = row[1]
            record: dict[str, Any] = {
                "id": str(row[0]),
                "kind": table.kind,
                "status": status,
                "active": status not in table.draft_statuses and status != table.void_status,
            }
            for name, value in zip(links, row[2:], strict=True):
                record[name] = str(value) if value is not None else None
            out[record["id"]] = record
    return out


def _records(
    db: Session, workspace: WorkspaceRow, history: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    ids = _ids(history)
    records: dict[str, dict[str, Any]] = {str(workspace.id): {"id": str(workspace.id)}}
    if not ids:
        return records
    crm = db.exec(
        select(CrmRecordRow.id, CrmRecordRow.collection).where(
            CrmRecordRow.workspace_id == workspace.id, col(CrmRecordRow.id).in_(ids)
        )
    )
    for record_id, collection in crm:
        records[str(record_id)] = {"id": str(record_id), "collection": collection}
    invitations = db.exec(
        select(InvitationRow.id).where(
            InvitationRow.company_id == workspace.id, col(InvitationRow.id).in_(ids)
        )
    )
    for invitation_id in invitations:
        records[str(invitation_id)] = {"id": str(invitation_id)}
    items = db.exec(
        select(ItemRow.id, ItemRow.item_type, ItemRow.archived_at).where(
            ItemRow.workspace_id == workspace.id, col(ItemRow.id).in_(ids)
        )
    )
    for item_id, item_type, archived_at in items:
        records[str(item_id)] = {
            "id": str(item_id),
            "kind": "item",
            "item_type": item_type,
            "archived": archived_at is not None,
        }
    boms = db.exec(
        select(MfgBomRow.id, MfgBomRow.status).where(
            MfgBomRow.workspace_id == workspace.id, col(MfgBomRow.id).in_(ids)
        )
    )
    for bom_id, status in boms:
        records[str(bom_id)] = {"id": str(bom_id), "kind": _BOM_KIND, "status": status}
    _accounting_records(db, workspace, ids, records)
    found = _docs(db, workspace, ids)
    _receipt_item_types(db, workspace, found)
    linked = {
        uuid.UUID(value)
        for record in found.values()
        for name in _LINKS
        if isinstance(value := record.get(name), str) and value not in found
    }
    records.update(_docs(db, workspace, sorted(linked)))
    records.update(found)
    return records


def _accounting_records(
    db: Session, workspace: WorkspaceRow, ids: list[uuid.UUID], records: dict[str, dict[str, Any]]
) -> None:
    """會計的紀錄：銀行帳戶（是否封存）與傳票（狀態，例如開帳傳票）。"""
    if "accounting" not in workspace.modules:
        return
    banks = db.exec(
        select(AccBankAccountRow.id, AccBankAccountRow.archived_at).where(
            AccBankAccountRow.company_id == workspace.id, col(AccBankAccountRow.id).in_(ids)
        )
    )
    for bank_id, archived_at in banks:
        records[str(bank_id)] = {
            "id": str(bank_id),
            "kind": AccBankAccountRow.__tablename__,
            "archived": archived_at is not None,
        }
    vouchers = db.exec(
        select(VoucherRow.id, VoucherRow.status).where(
            VoucherRow.company_id == workspace.id, col(VoucherRow.id).in_(ids)
        )
    )
    for voucher_id, status in vouchers:
        records[str(voucher_id)] = {
            "id": str(voucher_id),
            "kind": VoucherRow.__tablename__,
            "status": status,
        }


def _facts(db: Session, workspace: WorkspaceRow) -> dict[str, Any]:
    """完成條件要看的目前狀態（不是 history 指到的某一筆紀錄）：期初餘額的狀態。"""
    if "accounting" not in workspace.modules:
        return {}
    state, _voucher = acc_opening.state_of(db, workspace.id)
    return {"acc_opening": state}


def _receipt_item_types(
    db: Session, workspace: WorkspaceRow, found: dict[str, dict[str, Any]]
) -> None:
    """進貨單補上明細商品的型別（`item_types`，排序後的清單）。"""
    receipts = [uuid.UUID(r["id"]) for r in found.values() if r["kind"] == _RECEIPT_KIND]
    if not receipts:
        return
    for record in found.values():
        if record["kind"] == _RECEIPT_KIND:
            record["item_types"] = []
    rows = db.execute(
        sa_select(ReceiptLineRow.doc_id, ItemRow.item_type)
        .join(
            ItemRow,
            (ItemRow.workspace_id == ReceiptLineRow.workspace_id)
            & (ItemRow.id == ReceiptLineRow.item_id),
        )
        .where(
            ReceiptLineRow.workspace_id == workspace.id,
            col(ReceiptLineRow.doc_id).in_(receipts),
        )
        .distinct()
    )
    for doc_id, item_type in rows:
        found[str(doc_id)]["item_types"] = sorted({*found[str(doc_id)]["item_types"], item_type})


def cost_close_hint(db: Session, workspace: WorkspaceRow) -> bool:
    """今天（台北）所在月份晚於開帳日所在月份，而開帳月還沒結算。沒有啟用庫存時為 false。"""
    if "inventory" not in workspace.modules:
        return False
    opening = costing_api.opening_month(db, workspace.id)
    today = month_of(clock.utcnow().astimezone(TAIPEI).date())
    return today > opening and not costing_api.is_closed(db, workspace.id, opening)


def view(db: Session, workspace: WorkspaceRow) -> dict[str, Any]:
    """公司目前的引導內容（與模擬模式的 `GET /api/v1/guide` 格式相同，另加 `cost_close_hint`）。"""
    state = db.get(GuideStateRow, workspace.id)
    guided = state is not None and state.mode == GUIDED
    since = state.started_version if state is not None else 0
    history = _history(db, workspace, since) if guided else []
    records = _records(db, workspace, history) if guided else {}
    out = evaluate_production(
        list(workspace.modules),
        state,
        records,
        history,
        (COMPANY_MODULE,),
        _facts(db, workspace) if guided else None,
    )
    out["cost_close_hint"] = cost_close_hint(db, workspace)
    return out
