"""條款與同意紀錄的資料列（migration `20261104000514_legal_incident_handoff.sql`）。

`legal_document` 發布後不能修改或刪除（資料庫 trigger 拒絕），只能發新版。
"""

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Column, DateTime
from sqlmodel import Field, SQLModel

TERMS = "terms"
PRIVACY = "privacy"
DPA = "dpa"
KINDS = (TERMS, PRIVACY, DPA)
# 文件的白話名稱（畫面與訊息照登，前端不另外維護對照表）
KIND_LABELS = {TERMS: "服務條款", PRIVACY: "隱私權政策", DPA: "個資委託處理條款"}
# 註冊時帳號要同意的文件；建立公司時老闆代表公司同意的文件
ACCOUNT_KINDS = (TERMS, PRIVACY)
COMPANY_KINDS = (DPA,)


def _tz(nullable: bool = False) -> Column:  # type: ignore[type-arg]
    return Column(DateTime(timezone=True), nullable=nullable)


class LegalDocumentRow(SQLModel, table=True):
    __tablename__ = "legal_document"

    id: int | None = Field(default=None, sa_column=Column(BigInteger, primary_key=True))
    kind: str
    version: int
    effective_at: datetime = Field(sa_column=_tz())
    content_md: str
    material_change: bool = False
    # 重大變更給使用者看的差異摘要（`material_change` 時必填）
    summary: str | None = None
    published_by: uuid.UUID | None = None
    published_at: datetime = Field(sa_column=_tz())


class LegalAcceptanceRow(SQLModel, table=True):
    __tablename__ = "legal_acceptance"

    id: int | None = Field(default=None, sa_column=Column(BigInteger, primary_key=True))
    account_id: uuid.UUID | None = None
    company_id: uuid.UUID | None = None
    document_kind: str
    version: int
    accepted_at: datetime = Field(sa_column=_tz())
    ip: str | None = None
