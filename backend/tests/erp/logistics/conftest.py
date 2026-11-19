"""物流測試的共用 fixture。

- `owner`：已登入、尚未建立公司的 owner；`shop`：已建立公司（含通路、物流模組與電子發票）、
  一個蝦皮通路帳號，商品 A001、A002 各有 20 件庫存。
- `stub`：綠界物流替身（對外連線的傳輸層）；`web`：官網（開放 API）的 owner（Task 15）。
- 電子發票的模擬加值中心與處理器（沿用 `tests/erp/einvoice/conftest.py` 的 autouse fixture）：
  出貨後會經過電子發票，測試一律不連外。
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from src.modules.logistics.providers.ecpay.stub import EcpayLogisticsStub
from tests.erp.developer.open_helpers import OpenUser
from tests.erp.einvoice.conftest import _einvoice_hooks, _simulated_provider  # noqa: F401
from tests.erp.logistics.ecpay_helpers import ecpay_stub, web_shop
from tests.erp.logistics.helpers import LogUser


@pytest.fixture
def owner(erp_app: TestClient, prod_engine: Engine) -> LogUser:
    return LogUser(erp_app.app, prod_engine, "owner@example.com")


@pytest.fixture
def shop(owner: LogUser) -> LogUser:
    owner.ready_channels()
    owner.item("A001", qty_on_hand=20)
    owner.item("A002", qty_on_hand=20)
    owner.channel_account("shopee", "蝦皮旗艦店")
    return owner


@pytest.fixture
def stub() -> EcpayLogisticsStub:
    """綠界替身（Task 15 的流程測試；`test_ecpay_adapter.py` 有自己的同名 fixture）。"""
    return ecpay_stub()


@pytest.fixture
def web(erp_app: TestClient, prod_engine: Engine) -> OpenUser:
    """官網（開放 API）的 owner，商品 A001 有 100 件庫存。"""
    return web_shop(erp_app.app, prod_engine)
