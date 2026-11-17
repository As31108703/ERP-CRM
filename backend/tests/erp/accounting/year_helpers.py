"""年結、封存包與定期傳票測試（Task 21）共用：固定時間、2025 年度的帳與年結操作。"""

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine

from src.core import clock
from tests.erp.accounting.closing_helpers import drop_module, lock, setup_books
from tests.erp.accounting.helpers import ACC, AccUser

YEARS = f"{ACC}/years"
ARCHIVES = f"{ACC}/archives"
RECURRING = f"{ACC}/recurring"
# 2026-02-10（台北）：2025 年的月份都已經結束，2026 年 1 月還沒結束
NOW = datetime(2026, 2, 10, 4, 0, tzinfo=UTC)
MONTHS_2025 = [f"2025{m:02d}" for m in range(1, 13)]
# 折舊：借折舊（系統角色）、貸累計折舊—辦公設備
DEPRECIATION = [("depreciation", 12000, 0), ("1432", 0, 12000)]


def pin(monkeypatch: pytest.MonkeyPatch, when: datetime = NOW) -> None:
    monkeypatch.setattr(clock, "utcnow", lambda: when)


def books_2025(owner: AccUser, engine: Engine, *, opening: str = "2025-01-01") -> str:
    """開帳日 `opening`、沒有期初餘額、沒有庫存模組（不用成本結算）；記一筆 1 月的營收 100,000
    與 6 月的租金 3,000。"""
    company = setup_books(owner, opening=opening)
    drop_module(engine, company, "inventory")
    owner.post_voucher(
        "2025-01-15", [("cash", 100000, 0), ("sales_revenue", 0, 100000)], "一月營收"
    )
    owner.post_voucher("2025-06-10", [("6112", 3000, 0), ("cash", 0, 3000)], "六月租金")
    return company


def lock_months(owner: AccUser, months: list[str]) -> None:
    for p in months:
        res = lock(owner, p)
        assert res.status_code == 200, (p, res.text)


def post_depreciation(owner: AccUser, date: str = "2025-12-31") -> str:
    return owner.post_voucher(date, DEPRECIATION, "年底提列折舊", period="202513")


def ready_2025(owner: AccUser, engine: Engine) -> str:
    """2025 年度：12 個月都結帳、決算調整期記折舊 12,000，本期淨利 85,000。"""
    company = books_2025(owner, engine)
    lock_months(owner, MONTHS_2025)
    post_depreciation(owner)
    return company


def year(owner: AccUser, fy: int | str) -> dict[str, Any]:
    return owner.ok(owner.get(f"{YEARS}/{fy}"))


def close_year(owner: AccUser, fy: int | str) -> httpx.Response:
    return owner.post(f"{YEARS}/{fy}/close", {})


def reopen_year(owner: AccUser, fy: int | str, reason: str = "補記漏掉的折舊") -> httpx.Response:
    return owner.post(f"{YEARS}/{fy}/reopen", {"reason": reason})


def step(data: dict[str, Any], key: str) -> dict[str, Any]:
    [found] = [s for s in data["steps"] if s["key"] == key]
    return found
