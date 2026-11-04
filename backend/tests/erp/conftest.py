"""正式版進銷存測試的共用 fixture：雲端版的正式模式 app（可以建立多家公司）。

每個測試結束、清空資料表之前，執行庫存餘額與異動的一致性檢查（`_ledger_consistent`）。"""

from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlmodel import Session

from src.modules.erp.inventory import consistency
from tests.erp.helpers import ErpUser
from tests.prod_helpers import CLOUD_MAIL, SITE


@pytest.fixture
def erp_app(make_prod_client: Callable[..., TestClient]) -> TestClient:
    return make_prod_client(deployment="cloud", mail=CLOUD_MAIL, public_url=SITE)


@pytest.fixture
def owner(erp_app: TestClient, prod_engine: Engine) -> ErpUser:
    """已登入、尚未建立公司的 owner；呼叫 `owner.ready()` 建立公司。"""
    return ErpUser(erp_app.app, prod_engine, "owner@example.com")


@pytest.fixture(autouse=True)
def _ledger_consistent(prod_engine: Engine) -> Iterator[None]:
    """測試結束時（`prod_engine` 清空資料表之前）`inv_balance` 必須與 `inv_move` 一致。"""
    yield
    with Session(prod_engine) as db:
        assert consistency.check(db) == []
