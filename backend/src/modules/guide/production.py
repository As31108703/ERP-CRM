"""正式模式的新手引導判定：直接查詢資料表，不建整份快照（細部設計 §9 第 4 點）。

- history 只取引導步驟用到的 action，且 `seq > started_version`（正式模式的版本就是 seq）；
- result 所指的紀錄：公司本身、這家公司的邀請、這家公司的 crm 紀錄，以 id 查詢。
"""

import uuid
from typing import Any

from sqlmodel import Session, col, select

from src.modules.company.entity import MODULE as COMPANY_MODULE
from src.modules.company.entity import InvitationRow
from src.modules.crm.entity import CrmRecordRow
from src.modules.guide.entity import GuideStateRow
from src.modules.guide.evaluate import evaluate_production
from src.modules.guide.flows import PRODUCTION_SETUP_STEPS
from src.platform.context import HistoryRow, WorkspaceRow

_ACTIONS = tuple({s.action for s in PRODUCTION_SETUP_STEPS})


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
    return records


def view(db: Session, workspace: WorkspaceRow) -> dict[str, Any]:
    """公司目前的引導內容（與模擬模式的 `GET /api/v1/guide` 格式相同）。"""
    state = db.get(GuideStateRow, workspace.id)
    since = state.started_version if state is not None else 0
    history = _history(db, workspace, since)
    return evaluate_production(
        list(workspace.modules),
        state,
        _records(db, workspace, history),
        history,
        (COMPANY_MODULE,),
    )
