"""成本結算給較晚子專案的掛鉤（藍圖 #25、#27）。

- `set_period_locked(fn)`：子專案 3 登記「總帳期間是否已鎖定」；鎖定的月份不能重新開啟成本
  （409 `period_locked`）。`fn(db, company_id, yyyymm) -> bool`；傳 None 恢復預設（一律 False）。
- `period_locked(db, company_id, yyyymm)`：目前登記的判斷，預設 False。
- `set_locked_contact(fn)`：子專案 3 登記「誰能重新開啟這個已鎖定的月份」（例如「記帳士」），
  `fn(db, company_id, yyyymm) -> str | None`；傳 None 恢復預設（一律 None）。
- `locked_contact(db, company_id, yyyymm)`：目前登記的結果，預設 None。
- `set_conversion_costs(fn)`：子專案 3 以 `accounting.conversion_costs` 登記「總帳記錄的本月直接
  人工與製造費用」，`fn(db, company_id, yyyymm) -> {labor_minor, overhead_minor} | None`（分）；
  傳 None 恢復預設（一律 None）。
- `conversion_costs(db, company_id, yyyymm)`：結算第 2 步「輸入工費」的預設值，沒有時 None。
"""

import uuid
from collections.abc import Callable

from sqlmodel import Session

PeriodLocked = Callable[[Session, uuid.UUID, str], bool]
LockedContact = Callable[[Session, uuid.UUID, str], str | None]
ConversionCosts = Callable[[Session, uuid.UUID, str], dict[str, int] | None]


def _never(_db: Session, _company_id: uuid.UUID, _yyyymm: str) -> bool:
    return False


def _none(_db: Session, _company_id: uuid.UUID, _yyyymm: str) -> dict[str, int] | None:
    return None


def _nobody(_db: Session, _company_id: uuid.UUID, _yyyymm: str) -> str | None:
    return None


_period_locked: PeriodLocked = _never
_locked_contact: LockedContact = _nobody
_conversion_costs: ConversionCosts = _none


def set_period_locked(fn: PeriodLocked | None) -> None:
    global _period_locked
    _period_locked = fn if fn is not None else _never


def period_locked(db: Session, company_id: uuid.UUID, yyyymm: str) -> bool:
    return bool(_period_locked(db, company_id, yyyymm))


def set_locked_contact(fn: LockedContact | None) -> None:
    global _locked_contact
    _locked_contact = fn if fn is not None else _nobody


def locked_contact(db: Session, company_id: uuid.UUID, yyyymm: str) -> str | None:
    return _locked_contact(db, company_id, yyyymm)


def set_conversion_costs(fn: ConversionCosts | None) -> None:
    global _conversion_costs
    _conversion_costs = fn if fn is not None else _none


def conversion_costs(db: Session, company_id: uuid.UUID, yyyymm: str) -> dict[str, int] | None:
    got = _conversion_costs(db, company_id, yyyymm)
    if got is None:
        return None
    return {"labor_minor": int(got["labor_minor"]), "overhead_minor": int(got["overhead_minor"])}
