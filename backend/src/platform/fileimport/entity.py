"""匯入框架的資料表：`imp_format`（公司已存的匯入格式）、`imp_batch`（一次上傳的預檢暫存）、
`imp_row`（批次的每一列）。

這些資料表不登記稽核欄位（`audit.register_table`）：列的內容可能含個資，稽核紀錄只記事件
與批次 id。
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Column, DateTime, LargeBinary
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel


def _tz(nullable: bool = False) -> Any:
    return Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=nullable))


def _json() -> Any:
    return Field(sa_column=Column(JSONB, nullable=False))


class ImpFormatRow(SQLModel, table=True):
    __tablename__ = "imp_format"

    company_id: uuid.UUID = Field(primary_key=True)
    kind: str = Field(primary_key=True)
    header_hash: str = Field(primary_key=True)
    header_row: int
    # 欄位鍵 → 欄序（從 0 起算）
    mapping: dict[str, int] = _json()
    # 欄位鍵 → {正規化後的原值: 列舉值}
    enum_values: dict[str, dict[str, str]] = _json()
    updated_by: uuid.UUID | None = None
    updated_at: datetime = _tz()


class ImpBatchRow(SQLModel, table=True):
    __tablename__ = "imp_batch"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    company_id: uuid.UUID
    kind: str
    # needs_mapping → checked → committed；背景種類 checked → committing → committed | failed
    # （failed 重新檢查後回到 checked）
    status: str
    file_name: str
    file_sha256: str
    # 原檔（問題清單下載用）；確認匯入後清除
    file_data: bytes | None = Field(default=None, sa_column=Column(LargeBinary, nullable=True))
    # utf-8 / cp950 / xlsx / xls
    encoding: str
    header_row: int
    headers: list[str] = _json()
    mapping: dict[str, int] = _json()
    enum_values: dict[str, dict[str, str]] = _json()
    # 種類的 `params` 檢查後的上傳參數（例如門市）
    params: dict[str, Any] = _json()
    created_by: uuid.UUID | None = None
    created_at: datetime = _tz()
    updated_at: datetime = _tz()
    committed_by: uuid.UUID | None = None
    committed_at: datetime | None = _tz(nullable=True)
    commit_result: str | None = None
    # 確認後種類的結構化結果（`CommitResult.data`）；沒有時為 null
    result: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONB, nullable=True))
    # 背景寫入失敗的原因 `{code, message, row_no, params}`；沒有時為 null
    commit_error: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSONB, nullable=True)
    )
    # 範本隱藏頁 `_fields` A2 的範本種類；不是範本時為 null
    template_id: str | None = None


class ImpRowRow(SQLModel, table=True):
    __tablename__ = "imp_row"

    batch_id: uuid.UUID = Field(primary_key=True)
    # 檔案中的列號（從 1 起算，與試算表的列號相同）
    row_no: int = Field(primary_key=True)
    raw: list[str] = _json()
    # XLSX 數字儲存格的欄序（Excel 日期序號只認這些欄）
    numeric_cols: list[int] = _json()
    # 欄位鍵 → 正規化後的值（JSON：數字為字串、日期為 YYYY-MM-DD）；見 `kinds.typed_values`
    values: dict[str, Any] = Field(sa_column=Column("values", JSONB, nullable=False))
    level: str | None = None
    code: str | None = None
    params: dict[str, Any] = _json()
    skipped: bool = False
    # 確認後這一列寫出的資料 id（`kinds.set_created_ref`）；沒有時為 null
    created_ref: uuid.UUID | None = None
