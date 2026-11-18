"""開放 API 讀取端點共用的查詢參數：`limit`、時間與游標。不合法一律 422 `query_invalid`
（訊息不帶送來的值）。"""

import re
from datetime import UTC, datetime, timedelta

from src.core import clock
from src.core.problem import Problem

DEFAULT_LIMIT = 50
MAX_LIMIT = 100
_LIMIT_RE = re.compile(r"[0-9]{1,3}", re.ASCII)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICRO = timedelta(microseconds=1)
# 「時間（微秒）_ UUID」的游標
_TIME_ID_RE = re.compile(r"([0-9]{1,20})_([0-9a-f-]{36})", re.ASCII)


def query_invalid() -> Problem:
    return Problem(422, "query_invalid", "查詢參數不正確")


def parse_limit(value: str | None) -> int:
    if value is None or value == "":
        return DEFAULT_LIMIT
    if _LIMIT_RE.fullmatch(value) is None or not 1 <= int(value) <= MAX_LIMIT:
        raise query_invalid()
    return int(value)


def parse_time(value: str | None) -> datetime | None:
    """帶時區的 ISO 時間（例如 `2026-11-18T00:00:00+08:00`）；沒給時 None。"""
    if value is None or value == "":
        return None
    try:
        return clock.parse_instant(value)
    except Problem:
        raise query_invalid() from None


def encode_time_cursor(at: datetime, row_id: object) -> str:
    return f"{(at - _EPOCH) // _MICRO}_{row_id}"


def decode_time_cursor(value: str) -> tuple[datetime, str]:
    m = _TIME_ID_RE.fullmatch(value)
    if m is None:
        raise query_invalid()
    try:
        return _EPOCH + int(m.group(1)) * _MICRO, m.group(2)
    except OverflowError:
        raise query_invalid() from None
