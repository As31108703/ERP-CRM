"""發票期別與期限（細部設計 §5.5、§5.6；法規規則，不是設定）。

- 發票期別一律是雙月期，以「民國年＋該期最後一個月（雙數月）」表示，例如 115 年 11–12 月是
  `"11512"`（MIG 以雙數月表示，§10 F6）。格式與子專案 3 營業稅的雙月期別相同；這裡不 import
  會計模組（電子發票只相依 sales），所以自己換算。
- 開立日、期別與期限一律以臺灣日期（Asia/Taipei）計算。
- 存證期限：開立日（臺灣日期）的翌日起算，B2C 2 日、B2B 7 日，到期日的 23:59:59（臺灣時間），
  **遇假日不順延**（§10 F1）。
- 作廢期限：發票所屬期別最後一天的 23:59:59（臺灣時間）。
"""

import re
from datetime import date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo("Asia/Taipei")
ROC_OFFSET = 1911
# 開立日翌日起算的存證天數
STORE_DAYS: dict[str, int] = {"b2c": 2, "b2b": 7}

_PERIOD_RE = re.compile(r"([0-9]{3})(0[2468]|1[02])", re.ASCII)
_END_OF_DAY = time(23, 59, 59)


def taipei_date(dt: datetime) -> date:
    """時間點的臺灣日期；不帶時區的 datetime 是程式錯誤。"""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("taipei_date() 需要帶時區的 datetime")
    return dt.astimezone(TAIPEI).date()


def as_taipei(dt: datetime) -> datetime:
    """不帶時區的時間視為臺灣時間；帶時區的原樣回傳（通路責任的 `at`、生效時間共用）。"""
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=TAIPEI)
    return dt


def invoice_period(d: date) -> str:
    """日期所屬的發票期別（民國年＋雙數月）。"""
    return f"{d.year - ROC_OFFSET:03d}{d.month + d.month % 2:02d}"


def _split(period: str) -> tuple[int, int]:
    m = _PERIOD_RE.fullmatch(period)
    if m is None:
        raise ValueError(f"發票期別格式不正確：{period}")
    return int(m.group(1)) + ROC_OFFSET, int(m.group(2))


def is_period(value: object) -> bool:
    """是不是發票期別（民國年三碼＋雙數月）。"""
    return isinstance(value, str) and _PERIOD_RE.fullmatch(value) is not None


def next_period(period: str) -> str:
    """下一期。"""
    return invoice_period(period_range(period)[1] + timedelta(days=1))


def period_label(period: str) -> str:
    """畫面用的期別，例如 `"11512"` → 「115 年 11–12 月」。"""
    year, month = _split(period)
    return f"{year - ROC_OFFSET} 年 {month - 1}–{month} 月"


def period_range(period: str) -> tuple[date, date]:
    """期別的第一天與最後一天。"""
    year, month = _split(period)
    end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return date(year, month - 1, 1), end - timedelta(days=1)


def _end_of(d: date) -> datetime:
    return datetime.combine(d, _END_OF_DAY, tzinfo=TAIPEI)


def store_deadline(base: datetime, kind: Literal["b2c", "b2b"]) -> datetime:
    """存證期限：開立日（臺灣日期）加 2 日（B2C）或 7 日（B2B）的 23:59:59，遇假日不順延。"""
    return _end_of(taipei_date(base) + timedelta(days=STORE_DAYS[kind]))


def void_deadline(period: str) -> datetime:
    """作廢期限：期別最後一天的 23:59:59（臺灣時間）。"""
    return _end_of(period_range(period)[1])
