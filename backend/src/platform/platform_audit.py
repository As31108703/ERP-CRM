"""平台層的稽核紀錄（`platform_audit_log`，子專案 6 §5.5.2、§5.5.7）。

記錄不屬於任何公司操作的事件：營運人員在平台管理後台的操作（`platform_operator`）與系統排程
（`system`，例如每日的訂閱狀態轉換 `billing.status_changed`）。只能新增（trigger 拒絕 UPDATE、
DELETE 與 TRUNCATE），公司刪除後照樣保留。

`detail` 只放 id、代碼與計數（例如 `{"from": "trialing", "to": "read_only"}`），**不放個資**
（姓名、email、電話、地址、統一編號以外的公司資料）。寫入與呼叫端的交易相同，回滾就不留紀錄。
"""

import json
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Column, DateTime, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, Session, SQLModel

from src.core import clock

PLATFORM_OPERATOR = "platform_operator"
SYSTEM = "system"


class PlatformAuditRow(SQLModel, table=True):
    __tablename__ = "platform_audit_log"

    id: int | None = Field(default=None, sa_column=Column(BigInteger, primary_key=True))
    at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    actor_kind: str
    operator_id: uuid.UUID | None = None
    action: str
    company_id: uuid.UUID | None = None
    detail: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONB, nullable=True))


_INSERT = text(
    "INSERT INTO platform_audit_log (at, actor_kind, operator_id, action, company_id, detail) "
    "VALUES (:at, :kind, :operator, :action, :company, CAST(:detail AS jsonb))"
)


def record(
    db: Session,
    *,
    action: str,
    operator_id: uuid.UUID | None = None,
    company_id: uuid.UUID | None = None,
    detail: dict[str, Any] | None = None,
    at: datetime | None = None,
) -> None:
    """寫入一筆平台稽核紀錄（與 `db` 目前的交易一起提交）。有 `operator_id` 時是營運人員的操作，
    否則是系統。"""
    db.execute(
        _INSERT,
        {
            "at": at or clock.utcnow(),
            "kind": PLATFORM_OPERATOR if operator_id is not None else SYSTEM,
            "operator": operator_id,
            "action": action,
            "company": company_id,
            "detail": json.dumps(detail, ensure_ascii=False) if detail is not None else None,
        },
    )


_EXISTS = text(
    "SELECT 1 FROM platform_audit_log WHERE action = :action AND company_id = :company "
    "AND detail @> CAST(:detail AS jsonb) LIMIT 1"
)


def exists(db: Session, *, action: str, company_id: uuid.UUID, detail: dict[str, Any]) -> bool:
    """已有同一動作、同一家公司、`detail` 包含這些鍵值的紀錄（例如每期只記一次的失敗）。"""
    found = db.execute(
        _EXISTS,
        {"action": action, "company": company_id, "detail": json.dumps(detail, ensure_ascii=False)},
    ).first()
    return found is not None
