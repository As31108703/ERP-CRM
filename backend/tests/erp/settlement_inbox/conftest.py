"""撥款報表進件測試的共用 fixture：`pay_owner` 是已登入、尚未建立公司的 owner（`ready_channels()`
建立公司，範本預設模組含 accounting、channels、settlement_inbox）。電子發票的模擬加值中心沿用
通路測試的 autouse fixture（測試一律不連外）。"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from tests.erp.einvoice.conftest import _einvoice_hooks, _simulated_provider  # noqa: F401
from tests.erp.settlement_inbox.helpers import PayUser


@pytest.fixture
def pay_owner(erp_app: TestClient, prod_engine: Engine) -> PayUser:
    return PayUser(erp_app.app, prod_engine, "owner@example.com")
