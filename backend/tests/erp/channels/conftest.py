"""通路測試的共用 fixture。

- `fake_platform`（**不是** autouse，裁定 R-16）：暫時以假的轉接器登記 `shopee`（只有
  `file_orders`），結束時恢復原本的登記。需要真正蝦皮轉接器的測試（Task 7 起）不要用它。
- `chn_owner`：已登入、尚未建立公司的 owner；呼叫 `chn_owner.ready_channels()` 建立公司。
- 電子發票的模擬加值中心與處理器（沿用 `tests/erp/einvoice/conftest.py` 的 autouse fixture）：
  通路訂單出貨後會經過電子發票，測試一律不連外。
"""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from tests.erp.channels.helpers import ChnUser, FakeAdapter, registered
from tests.erp.einvoice.conftest import _einvoice_hooks, _simulated_provider  # noqa: F401


@pytest.fixture
def fake_platform() -> Iterator[FakeAdapter]:
    with registered(FakeAdapter("shopee", ("file_orders",))) as adapter:
        yield adapter  # type: ignore[misc]


@pytest.fixture
def chn_owner(erp_app: TestClient, prod_engine: Engine) -> ChnUser:
    return ChnUser(erp_app.app, prod_engine, "owner@example.com")
