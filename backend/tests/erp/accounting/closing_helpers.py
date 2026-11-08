"""月結測試的共用操作（Task 13）。"""

from datetime import datetime
from typing import Any

import httpx
from sqlalchemy import Engine, text

from src.platform.events import TAIPEI
from tests.erp.accounting.helpers import ACC, OPENING, AccUser

CLOSING = f"{ACC}/closing"
NOV, DEC = "202611", "202612"


def setup_books(owner: AccUser, *, opening: str = "2026-11-01", industry: str = "retail") -> str:
    """建立公司、開帳日設在 `opening`，期初餘額選「沒有期初餘額」。"""
    company = owner.books(opening, industry)
    assert owner.post(f"{OPENING}/skip", {}).status_code == 200
    return company


def drop_module(engine: Engine, company: str, module: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE workspace SET modules = array_remove(modules, :m) WHERE id = :c"),
            {"m": module, "c": company},
        )


def rename(engine: Engine, user: AccUser, name: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE account SET display_name = :n WHERE id = :a"),
            {"n": name, "a": user.account_id},
        )


def month(user: AccUser, period: str) -> dict[str, Any]:
    return user.ok(user.get(f"{CLOSING}/{period}"))


def step(data: dict[str, Any], key: str) -> dict[str, Any]:
    [found] = [s for s in data["steps"] if s["key"] == key]
    return found


def lock(user: AccUser, period: str, *, drafts: bool = False) -> httpx.Response:
    return user.post(f"{CLOSING}/{period}/lock", {"acknowledge_drafts": drafts})


def reopen(
    user: AccUser, period: str, reason: str = "補記漏掉的單據", *, ack: bool = False
) -> httpx.Response:
    return user.post(f"{CLOSING}/{period}/reopen", {"reason": reason, "acknowledge": ack})


def listing(user: AccUser) -> list[dict[str, Any]]:
    return user.ok(user.get(CLOSING))


def locked_day(user: AccUser, period: str) -> str:
    """清單上這個月份的鎖定日（台北時間 `MM/DD`）。"""
    [row] = [r for r in listing(user) if r["period"] == period]
    at = datetime.fromisoformat(row["locked_at"].replace("Z", "+00:00"))
    return at.astimezone(TAIPEI).strftime("%m/%d")
