"""營業稅申報期別的換算（法規規則：營業稅法第 35 條，每兩個月為一期，次期開始 15 日內申報；
零稅率營業人可申請每月為一期）。

期別以「民國年＋該期最後一個月」表示，例如 115 年 11–12 月是 `"11512"`、按月申報的 115 年
11 月是 `"11511"`。`cycle` 是會計設定的 `vat_cycle`（`bimonthly`／`monthly`）。

- `period_of(d, cycle)`：日期所屬的期別（雙月期取該月或下一個雙數月）；
- `months_of(period, cycle)`：期別包含的月份 `["YYYYMM", …]`；
- `due_date(period, cycle)`：申報期限（次期開始的 15 日）；
- `next_period(period, cycle)`、`parse(value, cycle)`、`label(period, cycle)`；
- `is_filed(db, company_id, period)`：期別是否已申報（`acc_vat_period.status = 'filed'`）；
- `first_period(db, company_id, cycle)`：公司的第一個營業稅期（開帳日所屬的期別）；
- `default_period(db, company_id, d, cycle)`：憑證預設的所屬期別：日期所屬期別已申報時順延到
  第一個還沒申報的期別（營業稅法施行細則第 29 條：當期未申報的進項憑證可延到以後期別扣抵）；
  早於公司第一個營業稅期的日期（開帳前的發票）放在第一期。
"""

import re
import uuid
from datetime import date

from sqlalchemy import text
from sqlmodel import Session

from src.core.problem import Problem
from src.modules.erp.accounting.settings import BIMONTHLY, MONTHLY
from src.modules.erp.common.settings import opening_date

ROC_OFFSET = 1911
CYCLES = (BIMONTHLY, MONTHLY)
_PERIOD_RE = re.compile(r"([0-9]{3})(0[1-9]|1[0-2])", re.ASCII)
DUE_DAY = 15


def _split(period: str) -> tuple[int, int]:
    m = _PERIOD_RE.fullmatch(period)
    if m is None:
        raise ValueError(f"期別格式不正確：{period}")
    return int(m.group(1)) + ROC_OFFSET, int(m.group(2))


def _fmt(year: int, month: int) -> str:
    return f"{year - ROC_OFFSET:03d}{month:02d}"


def period_of(d: date, cycle: str) -> str:
    if cycle == MONTHLY:
        return _fmt(d.year, d.month)
    return _fmt(d.year, d.month + d.month % 2)


def months_of(period: str, cycle: str) -> list[str]:
    year, month = _split(period)
    if cycle == MONTHLY:
        return [f"{year:04d}{month:02d}"]
    return [f"{year:04d}{month - 1:02d}", f"{year:04d}{month:02d}"]


def next_period(period: str, cycle: str) -> str:
    year, month = _split(period)
    step = 1 if cycle == MONTHLY else 2
    month += step
    if month > 12:
        year, month = year + 1, month - 12
    return _fmt(year, month)


def due_date(period: str, cycle: str) -> date:
    year, month = _split(period)
    if month == 12:
        return date(year + 1, 1, DUE_DAY)
    return date(year, month + 1, DUE_DAY)


def parse(value: object, cycle: str) -> str | None:
    """`"11512"` 這樣的期別；格式不對（或雙月期不是雙數月）時 None。"""
    if not isinstance(value, str) or _PERIOD_RE.fullmatch(value) is None:
        return None
    _year, month = _split(value)
    if cycle == BIMONTHLY and month % 2:
        return None
    return value


def label(period: str, cycle: str) -> str:
    """「115 年 11–12 月」或「115 年 11 月」。"""
    year, month = _split(period)
    roc = year - ROC_OFFSET
    if cycle == MONTHLY:
        return f"{roc} 年 {month} 月"
    return f"{roc} 年 {month - 1}–{month} 月"


def previous_period(period: str, cycle: str) -> str:
    year, month = _split(period)
    month -= 1 if cycle == MONTHLY else 2
    if month < 1:
        year, month = year - 1, month + 12
    return _fmt(year, month)


def short_label(period: str, cycle: str) -> str:
    """「11–12 月」或「11 月」。"""
    _year, month = _split(period)
    if cycle == MONTHLY:
        return f"{month} 月"
    return f"{month - 1}–{month} 月"


def first_period(db: Session, company_id: uuid.UUID, cycle: str) -> str:
    """公司的第一個營業稅期：開帳日所屬的期別。"""
    return period_of(opening_date(db, company_id), cycle)


# --- 已申報的期別（acc_vat_period） ----------------------------------------------------------


def is_filed(db: Session, company_id: uuid.UUID, period: str) -> bool:
    return bool(
        db.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM acc_vat_period"
                " WHERE company_id = :c AND period = :p AND status = 'filed')"
            ),
            {"c": company_id, "p": period},
        ).scalar_one()
    )


def filed_problem(period: str, cycle: str) -> Problem:
    return Problem(
        409,
        "vat_period_filed",
        f"{label(period, cycle)}的營業稅已經申報，這一期的進項憑證不能再改；"
        "要改請先由記帳士重新開啟這一期",
        detail={"vat_period": period},
    )


def default_period(db: Session, company_id: uuid.UUID, d: date, cycle: str) -> str:
    period = max(period_of(d, cycle), first_period(db, company_id, cycle))
    # 已申報的期別不再放進新的憑證；最多順延 10 年（施行細則第 29 條的扣抵年限）
    for _ in range(12 * 10):
        if not is_filed(db, company_id, period):
            return period
        period = next_period(period, cycle)
    return period
