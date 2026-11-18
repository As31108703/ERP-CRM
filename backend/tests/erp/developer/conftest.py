"""開發者測試的共用 fixture。

- `_public_dns`（autouse）：webhook 主機一律解析到公開位址（不做真正的 DNS 查詢）。
- `frozen`：可以前進的時鐘（`clock.utcnow`）；要凍結時間的測試把它放在使用者 fixture 前面。
- `dev`：已建立公司（零售範本，含 developer 模組）的 owner。
- `sim`：模擬模式（沙盒）的 API 用戶端，已設定 `APP__SECRET_KEY` 並建立工作區。
"""

from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine

from src.core import clock
from src.modules.developer import delivery
from src.platform.integrations import apikeys
from tests.conftest import TEST_SECRET_KEY
from tests.erp.developer.helpers import PUBLIC_IP, DevUser, FrozenClock
from tests.helpers import ApiClient
from tests.integrations.test_ssrf import fake_resolver


@pytest.fixture(autouse=True)
def _public_dns() -> Iterator[None]:
    delivery.set_resolver_for_tests(fake_resolver(PUBLIC_IP))
    saved = list(apikeys._LIMITS)
    yield
    delivery.set_resolver_for_tests(None)
    apikeys._LIMITS[:] = saved


@pytest.fixture
def frozen(monkeypatch: pytest.MonkeyPatch) -> FrozenClock:
    now = clock.utcnow().replace(microsecond=0)
    fake = FrozenClock(now)
    monkeypatch.setattr(clock, "utcnow", fake)
    return fake


@pytest.fixture
def dev(erp_app: TestClient, prod_engine: Engine) -> DevUser:
    user = DevUser(erp_app.app, prod_engine, "owner@example.com")
    user.ready()
    return user


@pytest.fixture
def sim(make_client: Callable[..., TestClient]) -> ApiClient:
    api = ApiClient(make_client(secret_key=SecretStr(TEST_SECRET_KEY)))
    api.setup()
    return api
