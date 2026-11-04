"""正式版每家公司一列的設定（子專案 2 §5.3）：開帳日。

開帳日必須是某月 1 號，預設為建立公司當月 1 號（台北時間），由建立公司的掛鉤
`"erp.settings"` 在同一個交易寫入。它同時是第一個成本月份、子專案 3 的會計開始月份與
子專案 6 搬遷精靈的開帳日，只存這一份。
"""

import uuid
from datetime import date, datetime

from sqlalchemy import Column, DateTime
from sqlmodel import Field, Session, SQLModel

from src.core import clock
from src.modules.company import hooks
from src.platform import audit
from src.platform.context import WorkspaceRow

HOOK_NAME = "erp.settings"


class ErpCompanySettingRow(SQLModel, table=True):
    __tablename__ = "erp_company_setting"

    company_id: uuid.UUID = Field(primary_key=True)
    # 資料庫 CHECK：必須是某月 1 號
    opening_date: date
    row_version: int = 1
    updated_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


# 稽核紀錄記錄開帳日的前後值；目標名詞給「操作紀錄」的句子用
audit.register_table(ErpCompanySettingRow.__tablename__, ("opening_date",))
audit.register_target("erp_setting", "開帳日設定")


def month_start(now: datetime) -> date:
    """`now` 在台北時間的當月 1 號。"""
    return now.astimezone(clock.TAIPEI).date().replace(day=1)


def opening_date(db: Session, company_id: uuid.UUID | str) -> date:
    """公司的開帳日。每家正式模式的公司建立時都有這一列，沒有時是程式錯誤。"""
    key = company_id if isinstance(company_id, uuid.UUID) else uuid.UUID(company_id)
    row = db.get(ErpCompanySettingRow, key)
    if row is None:
        raise RuntimeError("公司沒有正式版設定（erp_company_setting）")
    return row.opening_date


def _create_settings(db: Session, company: WorkspaceRow, now: datetime) -> None:
    db.add(
        ErpCompanySettingRow(
            company_id=company.id, opening_date=month_start(now), row_version=1, updated_at=now
        )
    )


hooks.register(HOOK_NAME, _create_settings)
