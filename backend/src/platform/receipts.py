"""冪等收據：Idempotency-Key 綁定請求摘要，重送時回傳原結果。

- 模擬模式：範圍 `(session, key)`，摘要綁定 `{path, body, expected}`，每個 session 最多 500 張；
- 正式模式：範圍 `(auth_session, company, key)`，摘要綁定 `{path, body}`，沒有張數上限，
  保留 24 小時後由保留排程清除（`purge_production`）。`expected_version`／`version` 是命令
  執行前後的公司序號 `workspace.seq`。正式模式的收據不經過 ORM（`session_id` 為 NULL），
  一律以 Core 查詢讀寫。
- 系統身分（`pipeline.run_system`）：範圍 `(system, company, key)`（`system_scope = true`），
  摘要綁定 `{action, payload}`，同樣保留 24 小時；不屬於任何工作階段，帳號登出不影響。
- API 金鑰身分（`pipeline.run_api_key`）：範圍 `(api_key, key)`，`company_id` 是金鑰所屬的公司
  （模擬模式是沙盒工作區），摘要綁定 `{method, path, body}`，保留 24 小時；另存回應的狀態碼與
  本文（`status_code`、`response_body`），回放時原樣回傳。回應本文不放密鑰與收件人個資。
"""

import uuid
from datetime import datetime, timedelta
from typing import Any, TypedDict

from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    FetchedValue,
    delete,
    func,
    insert,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, Session, SQLModel

from src.core import clock

RECEIPT_CAP = 500
PRUNE_KEEP = 100


PRODUCTION_TTL = timedelta(hours=24)


class ReceiptRow(SQLModel, table=True):
    """模擬模式的收據（ORM 以 `(session_id, key)` 識別；資料庫的主鍵是 seq）。"""

    __tablename__ = "receipt"

    session_id: uuid.UUID = Field(primary_key=True)
    key: str = Field(primary_key=True)
    hash: str
    expected_version: int
    version: int
    action: str
    result: str | None = None
    created_at: datetime = Field(
        default_factory=lambda: clock.utcnow(),
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )
    # 由資料庫的 bigserial 產生，保留寫入順序；寫入時不帶這個欄位（見 record）
    seq: int | None = Field(
        default=None,
        sa_column=Column(BigInteger, server_default=FetchedValue(), nullable=False),
    )
    # 正式模式的範圍（模擬模式為 None）
    auth_session_id: uuid.UUID | None = None
    company_id: uuid.UUID | None = None
    # 系統身分的收據（正式模式）
    system_scope: bool = False
    # API 金鑰的收據（兩種模式）：金鑰、回應的狀態碼與本文
    api_key_id: uuid.UUID | None = None
    status_code: int | None = None
    # none_as_null：其他收據寫入 None 時存 SQL NULL，不是 JSON 的 null
    response_body: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSONB(none_as_null=True), nullable=True)
    )


class ReceiptOut(TypedDict):
    id: str
    hash: str
    expected_version: int
    version: int
    action: str
    result: str | None
    created_at: str
    # 模擬模式為 True，正式模式為 False
    simulation: bool


def to_out(row: ReceiptRow) -> ReceiptOut:
    return {
        "id": row.key,
        "hash": row.hash,
        "expected_version": row.expected_version,
        "version": row.version,
        "action": row.action,
        "result": row.result,
        "created_at": clock.iso(row.created_at),
        "simulation": True,
    }


def find(db: Session, session_id: uuid.UUID, key: str) -> ReceiptRow | None:
    return db.get(ReceiptRow, (session_id, key))


def record(db: Session, row: ReceiptRow) -> None:
    """寫入收據；seq 交給資料庫產生。"""
    values = row.model_dump(exclude={"seq"})
    db.execute(insert(ReceiptRow.__table__).values(**values))


def count(db: Session, session_id: uuid.UUID) -> int:
    stmt = select(func.count()).select_from(ReceiptRow).where(ReceiptRow.session_id == session_id)
    return db.execute(stmt).scalar_one()


def prune(db: Session, session_id: uuid.UUID, keep: int = PRUNE_KEEP) -> None:
    """只保留最近 `keep` 筆收據（依寫入順序）。"""
    seq = ReceiptRow.__table__.c.seq
    recent = select(seq).where(ReceiptRow.session_id == session_id).order_by(seq.desc()).limit(keep)
    db.execute(
        delete(ReceiptRow)
        .where(ReceiptRow.session_id == session_id)
        .where(seq.not_in(recent))
        .execution_options(synchronize_session=False)
    )


# --- 正式模式 ------------------------------------------------------------------------

_TABLE = ReceiptRow.__table__


def find_production(
    db: Session, auth_session_id: uuid.UUID, company_id: uuid.UUID, key: str
) -> dict[str, Any] | None:
    """`(工作階段, 公司, key)` 的收據；超過 24 小時尚未清除的也視為不存在。"""
    c = _TABLE.c
    row = (
        db.execute(
            select(_TABLE).where(
                c.auth_session_id == auth_session_id,
                c.company_id == company_id,
                c.key == key,
                c.created_at > clock.utcnow() - PRODUCTION_TTL,
            )
        )
        .mappings()
        .first()
    )
    return dict(row) if row is not None else None


def record_production(
    db: Session,
    *,
    auth_session_id: uuid.UUID,
    company_id: uuid.UUID,
    key: str,
    hash: str,
    expected_version: int,
    version: int,
    action: str,
    result: str | None,
    created_at: datetime,
) -> dict[str, Any]:
    values = {
        "session_id": None,
        "auth_session_id": auth_session_id,
        "company_id": company_id,
        "key": key,
        "hash": hash,
        "expected_version": expected_version,
        "version": version,
        "action": action,
        "result": result,
        "created_at": created_at,
    }
    # 過期但尚未清除的同一把 key 先刪除，再寫入新的
    c = _TABLE.c
    db.execute(
        delete(_TABLE).where(
            c.auth_session_id == auth_session_id, c.company_id == company_id, c.key == key
        )
    )
    db.execute(insert(_TABLE).values(**values))
    return values


def production_out(row: dict[str, Any]) -> ReceiptOut:
    return {
        "id": row["key"],
        "hash": row["hash"],
        "expected_version": row["expected_version"],
        "version": row["version"],
        "action": row["action"],
        "result": row["result"],
        "created_at": clock.iso(row["created_at"]),
        "simulation": False,
    }


def find_system(db: Session, company_id: uuid.UUID, key: str) -> dict[str, Any] | None:
    """系統身分 `(system, 公司, key)` 的收據；超過 24 小時尚未清除的也視為不存在。"""
    c = _TABLE.c
    row = (
        db.execute(
            select(_TABLE).where(
                c.system_scope.is_(True),
                c.company_id == company_id,
                c.key == key,
                c.created_at > clock.utcnow() - PRODUCTION_TTL,
            )
        )
        .mappings()
        .first()
    )
    return dict(row) if row is not None else None


def record_system(
    db: Session,
    *,
    company_id: uuid.UUID,
    key: str,
    hash: str,
    expected_version: int,
    version: int,
    action: str,
    result: str | None,
    created_at: datetime,
) -> dict[str, Any]:
    values = {
        "session_id": None,
        "auth_session_id": None,
        "system_scope": True,
        "company_id": company_id,
        "key": key,
        "hash": hash,
        "expected_version": expected_version,
        "version": version,
        "action": action,
        "result": result,
        "created_at": created_at,
    }
    c = _TABLE.c
    db.execute(
        delete(_TABLE).where(c.system_scope.is_(True), c.company_id == company_id, c.key == key)
    )
    db.execute(insert(_TABLE).values(**values))
    return values


def find_api_key(db: Session, api_key_id: uuid.UUID, key: str) -> dict[str, Any] | None:
    """API 金鑰 `(api_key, key)` 的收據；超過 24 小時尚未清除的也視為不存在。"""
    c = _TABLE.c
    row = (
        db.execute(
            select(_TABLE).where(
                c.api_key_id == api_key_id,
                c.key == key,
                c.created_at > clock.utcnow() - PRODUCTION_TTL,
            )
        )
        .mappings()
        .first()
    )
    return dict(row) if row is not None else None


def record_api_key(
    db: Session,
    *,
    api_key_id: uuid.UUID,
    company_id: uuid.UUID,
    key: str,
    request_hash: str,
    status_code: int,
    body: dict[str, Any],
    now: datetime,
    action: str,
    expected_version: int = 0,
    version: int = 0,
) -> None:
    """寫入金鑰收據。`expected_version`／`version` 是正式模式命令前後的公司序號（模擬模式為 0）。"""
    c = _TABLE.c
    # 過期但尚未清除的同一把 key 先刪除，再寫入新的
    db.execute(delete(_TABLE).where(c.api_key_id == api_key_id, c.key == key))
    db.execute(
        insert(_TABLE).values(
            session_id=None,
            auth_session_id=None,
            system_scope=False,
            api_key_id=api_key_id,
            company_id=company_id,
            key=key,
            hash=request_hash,
            expected_version=expected_version,
            version=version,
            action=action,
            result=None,
            status_code=status_code,
            response_body=body,
            created_at=now,
        )
    )


def purge_api_key(db: Session, now: datetime) -> int:
    """刪除超過 24 小時的 API 金鑰收據，回傳筆數（模擬模式的沙盒收據由子專案 5 的每日清除
    呼叫；正式模式包含在 `purge_production`）。呼叫端負責提交。"""
    c = _TABLE.c
    result = db.execute(
        delete(_TABLE).where(c.api_key_id.is_not(None), c.created_at <= now - PRODUCTION_TTL)
    )
    return result.rowcount


def purge_production(db: Session, now: datetime) -> int:
    """刪除超過 24 小時的正式模式收據（帳號、系統與 API 金鑰身分），回傳筆數。呼叫端負責提交。"""
    c = _TABLE.c
    result = db.execute(
        delete(_TABLE).where(
            or_(
                c.auth_session_id.is_not(None),
                c.system_scope.is_(True),
                c.api_key_id.is_not(None),
            ),
            c.created_at <= now - PRODUCTION_TTL,
        )
    )
    return result.rowcount
