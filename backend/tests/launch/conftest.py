"""上市準備（子專案 6）測試的共用 fixture。

沿用正式版進銷存的 fixture（雲端版 app、登記處還原、庫存一致性檢查），另外：
- `_limits_source`（autouse）：登記測試用的限制來源（`helpers.test_source`，兩種部署都登記），
  拿掉模組登記的方案查詢與說明，測試後還原原本的來源、方案查詢與說明，並清掉所有覆寫；
- `owner`：已登入、尚未建立公司的 `LaunchUser`。
"""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from src.platform import limits
from src.platform.integrations import apikeys
from tests.erp.conftest import _hook_registries, _ledger_consistent, erp_app  # noqa: F401
from tests.launch.helpers import LaunchUser, clear_limits, test_source


@pytest.fixture(autouse=True)
def _limits_source() -> Iterator[None]:
    saved = (
        dict(limits._SOURCES),
        dict(limits._PLAN_LOOKUP),
        list(apikeys._LIMITS),
        dict(limits._DESCRIBERS),
    )
    limits.register_source("cloud", test_source)
    limits.register_source("self_hosted", test_source)
    # 模組匯入時登記的方案查詢與說明（`billing`）也先拿掉：測試以自己的設定登記
    limits.unregister_plan_lookup()
    limits._DESCRIBERS.clear()
    yield
    clear_limits()
    limits._SOURCES.clear()
    limits._SOURCES.update(saved[0])
    limits._PLAN_LOOKUP.clear()
    limits._PLAN_LOOKUP.update(saved[1])
    apikeys._LIMITS[:] = saved[2]
    limits._DESCRIBERS.clear()
    limits._DESCRIBERS.update(saved[3])


@pytest.fixture
def owner(erp_app: TestClient, prod_engine: Engine) -> LaunchUser:  # noqa: F811
    """已登入、尚未建立公司的 owner；呼叫 `owner.ready()` 建立公司。"""
    return LaunchUser(erp_app.app, prod_engine, "owner@example.com")
