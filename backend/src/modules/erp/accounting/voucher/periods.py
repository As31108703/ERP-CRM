"""總帳期間（細部設計 §5.9）：期間是台北時區的日曆月 `yyyymm`，另有決算調整期 `yyyy13`。

- `period_of(d)`：日期所在的期間；
- `ensure(db, company_id, period)`：期間列（沒有時建立為 open）；
- `is_locked(db, company_id, period)`：期間是否已鎖定（沒有資料列視為未鎖定）；
- `guard(ctx, d, *, period=None)`：傳票要記的期間已鎖定時 409 `period_locked`。先確保期間列存在
  再以 `FOR SHARE` 讀取，與鎖定期間的命令（`FOR UPDATE`）互斥：鎖定與過帳同時發生時，
  後到的一方會看到先完成的結果；
- `first_open_period(db, company_id)`：開帳月起第一個未鎖定的月份；
- `adjustment_period(fiscal_year)`：會計年度的決算調整期 `yyyy13`（年度以最後一個月所在的西元年
  表示）。年度最後一個月鎖定後它仍開放（由年結鎖定），隔年 1、2 月可以同時記帳；記在這裡的傳票
  日期固定是會計年度最後一天（`service`）。

鎖定與重新開啟期間由月結的 Task 實作；這裡只讀。
"""

import re
import uuid
from datetime import date

from sqlalchemy import select, text
from sqlmodel import Session

from src.core.problem import Problem
from src.modules.erp.accounting import settings as acc_settings
from src.modules.erp.accounting.voucher import messages
from src.modules.erp.accounting.voucher.entity import AccPeriodRow
from src.modules.erp.common.settings import opening_date
from src.platform.context import CommandContext

OPEN = "open"
LOCKED = "locked"
PERIOD_RE = re.compile(r"[0-9]{4}(0[1-9]|1[0-3])", re.ASCII)

_ENSURE = text(
    "INSERT INTO acc_period (company_id, period, status, updated_at) "
    "VALUES (:c, :p, 'open', now()) ON CONFLICT (company_id, period) DO NOTHING"
)


def adjustment_period(fiscal_year: int) -> str:
    return f"{fiscal_year:04d}13"


def is_adjustment(period: str) -> bool:
    return period.endswith("13")


def period_of(d: date) -> str:
    return f"{d.year:04d}{d.month:02d}"


def next_period(period: str) -> str:
    """下一個日曆月。只給日曆月用：`yyyy13` 之後的月份要看會計年度（`month_after`）。"""
    year, month = int(period[:4]), int(period[4:])
    if month >= 12:
        return f"{year + 1:04d}01"
    return f"{year:04d}{month + 1:02d}"


def _key(company_id: uuid.UUID | str) -> uuid.UUID:
    return company_id if isinstance(company_id, uuid.UUID) else uuid.UUID(str(company_id))


def ensure(db: Session, company_id: uuid.UUID | str, period: str) -> AccPeriodRow:
    """期間列；沒有時建立為 open（並行建立時以 `ON CONFLICT DO NOTHING` 收斂）。"""
    if PERIOD_RE.fullmatch(period) is None:
        raise ValueError(f"期間格式不正確：{period}")
    cid = _key(company_id)
    db.execute(_ENSURE, {"c": cid, "p": period})
    row = db.get(AccPeriodRow, {"company_id": cid, "period": period})
    assert row is not None
    return row


def _row(db: Session, company_id: uuid.UUID, period: str, *, share: bool) -> AccPeriodRow | None:
    stmt = select(AccPeriodRow).where(
        AccPeriodRow.company_id == company_id, AccPeriodRow.period == period
    )
    if share:
        stmt = stmt.with_for_update(read=True)
    return db.execute(stmt.execution_options(populate_existing=True)).scalars().first()


def is_locked(db: Session, company_id: uuid.UUID | str, period: str) -> bool:
    row = _row(db, _key(company_id), period, share=False)
    return row is not None and row.status == LOCKED


def locked_row(db: Session, company_id: uuid.UUID | str, period: str) -> AccPeriodRow | None:
    """命令內的檢查：期間列存在（沒有時建立）並加共享鎖；已鎖定時回傳期間列，否則 None。"""
    cid = _key(company_id)
    db.execute(_ENSURE, {"c": cid, "p": period})
    row = _row(db, cid, period, share=True)
    return row if row is not None and row.status == LOCKED else None


def guard(ctx: CommandContext, d: date, *, period: str | None = None) -> None:
    """傳票要記的期間（`period`，沒有時是 `d` 所在的月份）已鎖定時 409 `period_locked`。"""
    company_id = ctx.require_workspace().id
    target = period or period_of(d)
    row = locked_row(ctx.db, company_id, target)
    if row is None:
        return
    suggest = first_open_period(ctx.db, company_id, after=target)
    raise Problem(
        409,
        "period_locked",
        messages.voucher_locked(row, suggest),
        detail={"period": target, "first_open_period": suggest},
    )


def _locked_periods(db: Session, company_id: uuid.UUID) -> set[str]:
    stmt = select(AccPeriodRow.period).where(
        AccPeriodRow.company_id == company_id, AccPeriodRow.status == LOCKED
    )
    return set(db.execute(stmt).scalars())


def month_after(db: Session, company_id: uuid.UUID | str, period: str) -> str:
    """`period` 之後的第一個日曆月。決算調整期 `yyyy13` 之後是該會計年度最後一個月的下一個月
    （7 月制的 `202613` 之後是 `202607`，不是 `202701`）。"""
    if is_adjustment(period):
        end = acc_settings.year_range(db, company_id, int(period[:4]))[1]
        return next_period(period_of(end))
    return next_period(period)


def first_open_period(db: Session, company_id: uuid.UUID | str, *, after: str | None = None) -> str:
    """開帳月起（`after` 有值時從它的下一個月起，見 `month_after`）第一個未鎖定的日曆月。"""
    cid = _key(company_id)
    locked = _locked_periods(db, cid)
    current = period_of(opening_date(db, cid))
    if after is not None:
        current = max(current, month_after(db, cid, after))
    while current in locked:
        current = next_period(current)
    return current


def first_day(period: str) -> date:
    return date(int(period[:4]), int(period[4:6]), 1)
