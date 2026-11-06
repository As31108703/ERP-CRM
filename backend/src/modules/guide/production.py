"""正式模式的新手引導判定：直接查詢資料表，不建整份快照（細部設計 §9 第 4 點、子專案 2 §5.15）。

- history 只取引導步驟用到的 action，且 `seq > started_version`（正式模式的版本就是 seq）；
- result 所指的紀錄以 id 查詢目前的狀態：公司本身、這家公司的邀請、crm 紀錄（客戶、供應商）、
  商品，以及登記過的單據（`docs.doc_tables()`，帶 `status` 與是否已生效 `active`）；
  出貨單所屬的訂單一併查出（`order_id`），判定「訂單全部出貨」；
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
from src.modules.erp.common import docs
from src.modules.erp.costing import api as costing_api
from src.modules.erp.costing.compute import month_of
from src.modules.erp.inventory.entity import ItemRow
from src.modules.guide.entity import GUIDED, GuideStateRow
from src.modules.guide.evaluate import evaluate_production
from src.modules.guide.flows import PRODUCTION_FLOWS, PRODUCTION_SETUP_STEPS
from src.platform.context import HistoryRow, WorkspaceRow
from src.platform.events import TAIPEI

_ACTIONS = tuple(
    sorted(
        {s.action for s in PRODUCTION_SETUP_STEPS}
        | {s.action for f in PRODUCTION_FLOWS.values() for s in f.steps}
    )
)
# 單據之間的關聯欄位：查出這些欄位所指的單據（例如出貨單 → 訂單）
_LINKS = ("order_id",)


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
        select(ItemRow.id, ItemRow.item_type).where(
            ItemRow.workspace_id == workspace.id, col(ItemRow.id).in_(ids)
        )
    )
    for item_id, item_type in items:
        records[str(item_id)] = {"id": str(item_id), "item_type": item_type}
    found = _docs(db, workspace, ids)
    linked = {
        uuid.UUID(value)
        for record in found.values()
        for name in _LINKS
        if isinstance(value := record.get(name), str) and value not in found
    }
    records.update(_docs(db, workspace, sorted(linked)))
    records.update(found)
    return records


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
    )
    out["cost_close_hint"] = cost_close_hint(db, workspace)
    return out
