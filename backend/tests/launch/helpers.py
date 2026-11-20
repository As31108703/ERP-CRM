"""上市準備（子專案 6）測試的輔助：`LaunchUser` 與測試用的限制來源。

`set_limits(company_id, **overrides)` 以測試來源登記公司的 `Limits`（其餘欄位是
`limits.defaults(settings)`）；`clear_limits()` 移除。測試來源由 `conftest._limits_source`
在每個測試前登記、測試後還原。後續 Task 只新增方法，不改既有方法的行為。
"""

import dataclasses
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.platform import limits
from tests.erp.helpers import ErpUser

# 公司 → `Limits` 的覆寫欄位；沒有登記的公司，測試來源回傳 None（沿用地基設定）
_OVERRIDES: dict[uuid.UUID, dict[str, Any]] = {}


def test_source(
    _db: Session, settings: Settings, company_id: uuid.UUID, _now: datetime
) -> limits.Limits | None:
    overrides = _OVERRIDES.get(company_id)
    if overrides is None:
        return None
    return dataclasses.replace(limits.defaults(settings), **overrides)


test_source.__test__ = False  # type: ignore[attr-defined]  （不是 pytest 的測試函式）


def set_limits(company_id: str | uuid.UUID, **overrides: Any) -> None:
    key = company_id if isinstance(company_id, uuid.UUID) else uuid.UUID(company_id)
    if "modules" in overrides:
        overrides["modules"] = frozenset(overrides["modules"])
    _OVERRIDES[key] = overrides


def clear_limits(company_id: str | uuid.UUID | None = None) -> None:
    if company_id is None:
        _OVERRIDES.clear()
        return
    key = company_id if isinstance(company_id, uuid.UUID) else uuid.UUID(company_id)
    _OVERRIDES.pop(key, None)


BILLING_MIGRATION = (
    Path(__file__).resolve().parents[2] / "migrations" / "20261104000504_billing.sql"
)
_SEED_RE = re.compile(r"-- seed:begin\n(.*?)-- seed:end", re.DOTALL)


def seed_plans(engine: Engine) -> None:
    """重新寫入 migration 的種子方案（preflight R-23：每個測試後清空所有資料表）。直接執行
    migration 裡 `seed:begin`／`seed:end` 之間的 SQL，種子只有一份來源。"""
    match = _SEED_RE.search(BILLING_MIGRATION.read_text(encoding="utf-8"))
    assert match is not None
    with engine.begin() as conn:
        conn.execute(text(match.group(1)))


class LaunchUser(ErpUser):
    """正式模式的使用者，加上方案與授權限制的測試操作。"""

    def set_limits(self, company_id: str | uuid.UUID | None = None, **overrides: Any) -> None:
        """以測試來源登記公司（預設目前的公司）的限制。"""
        target = company_id or self.company_id
        assert target is not None
        set_limits(target, **overrides)

    def clear_limits(self, company_id: str | uuid.UUID | None = None) -> None:
        """移除測試來源的限制（預設全部），之後沿用地基設定。"""
        clear_limits(company_id)

    def seed_plans(self) -> None:
        """重新寫入種子方案（見 `seed_plans`）。"""
        seed_plans(self.engine)
