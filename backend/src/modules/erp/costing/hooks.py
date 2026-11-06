"""成本結算給較晚子專案的掛鉤（藍圖 #25）。

- `set_period_locked(fn)`：子專案 3 登記「總帳期間是否已鎖定」；鎖定的月份不能重新開啟成本
  （409 `period_locked`）。`fn(db, company_id, yyyymm) -> bool`；傳 None 恢復預設（一律 False）。
- `period_locked(db, company_id, yyyymm)`：目前登記的判斷，預設 False。
"""

import uuid
from collections.abc import Callable

from sqlmodel import Session

PeriodLocked = Callable[[Session, uuid.UUID, str], bool]


def _never(_db: Session, _company_id: uuid.UUID, _yyyymm: str) -> bool:
    return False


_period_locked: PeriodLocked = _never


def set_period_locked(fn: PeriodLocked | None) -> None:
    global _period_locked
    _period_locked = fn if fn is not None else _never


def period_locked(db: Session, company_id: uuid.UUID, yyyymm: str) -> bool:
    return bool(_period_locked(db, company_id, yyyymm))
