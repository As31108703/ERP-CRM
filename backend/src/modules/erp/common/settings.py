"""正式版每家公司一列的設定（子專案 2 §5.3）：開帳日。

開帳日必須是某月 1 號，預設為建立公司當月 1 號（台北時間），由建立公司的掛鉤
`"erp.settings"` 在同一個交易寫入。它同時是第一個成本月份、子專案 3 的會計開始月份與
子專案 6 搬遷精靈的開帳日，只存這一份。

`set_opening_date(ctx, opening_date, expect_version)` 是修改開帳日的服務層（`PATCH
/api/v1/erp/settings` 與搬遷精靈的 `migration.set_opening_date` 共用）：不是某月 1 號 422
`opening_date_invalid`；紀錄版本不符 409 `record_stale`；已有過帳單據或傳票 409
`opening_date_locked`。
"""

import uuid
from collections.abc import Callable
from datetime import date, datetime

from sqlalchemy import Column, DateTime
from sqlmodel import Field, Session, SQLModel

from src.core import clock
from src.core.problem import Problem
from src.modules.company import hooks
from src.modules.erp.common import docs
from src.platform import audit
from src.platform.context import CommandContext, WorkspaceRow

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


def opening_date_locked() -> Problem:
    """已有過帳單據或傳票時不能改開帳日（409；搬遷精靈的狀態也以這句說明鎖住的原因）。"""
    return Problem(
        409,
        "opening_date_locked",
        "已經有過帳的單據或傳票，開帳日不能再改，否則已經記的帳會落在開帳日之前。"
        "開帳日之前的交易請以期初餘額表示",
    )


def opening_date_invalid() -> Problem:
    return Problem(422, "opening_date_invalid", "開帳日必須是某個月的 1 號，例如 2027-01-01")


def require_month_start(value: date) -> None:
    """開帳日必須是某月 1 號，否則 422 opening_date_invalid。"""
    if value.day != 1:
        raise opening_date_invalid()


def locked_setting(ctx: CommandContext, version: int) -> ErpCompanySettingRow:
    """加列鎖讀取公司的設定並比對紀錄版本，不符 409 record_stale。"""
    company = ctx.require_workspace()
    row = ctx.db.get(ErpCompanySettingRow, company.id, with_for_update=True, populate_existing=True)
    if row is None:
        raise RuntimeError("公司沒有正式版設定（erp_company_setting）")
    if row.row_version != version:
        raise Problem(
            409,
            "record_stale",
            "這筆資料剛被別人修改，請重新整理後再改",
            detail={"current_version": row.row_version},
        )
    return row


OpeningChanged = Callable[[CommandContext, date], None]
_ON_CHANGED: list[OpeningChanged] = []


def register_opening_changed(fn: OpeningChanged) -> None:
    """開帳日改了之後（同一個交易）要做的事，例如會計把開帳日之前入帳失敗的事件改為不需要入帳；
    進銷存不 import 會計，由會計登記。同一個函式只登記一次。"""
    if fn not in _ON_CHANGED:
        _ON_CHANGED.append(fn)


def set_opening_date(ctx: CommandContext, opening_date: date, expect_version: int) -> None:
    """修改開帳日。依序檢查：某月 1 號（422 opening_date_invalid）→ 紀錄版本（409
    record_stale）→ 已有過帳單據或傳票（`docs.has_posted_docs`，含其他模組登記的檢查；409
    opening_date_locked）。"""
    require_month_start(opening_date)
    company = ctx.require_workspace()
    row = locked_setting(ctx, expect_version)
    if docs.has_posted_docs(ctx.db, company.id):
        raise opening_date_locked()
    row.opening_date = opening_date
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    ctx.db.flush()
    for fn in _ON_CHANGED:
        fn(ctx, opening_date)


def _create_settings(db: Session, company: WorkspaceRow, now: datetime) -> None:
    db.add(
        ErpCompanySettingRow(
            company_id=company.id, opening_date=month_start(now), row_version=1, updated_at=now
        )
    )


hooks.register(HOOK_NAME, _create_settings)
