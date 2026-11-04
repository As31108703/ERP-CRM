"""正式版進銷存測試的共用 fixture：雲端版的正式模式 app（可以建立多家公司）。"""

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from tests.erp.helpers import ErpUser
from tests.prod_helpers import CLOUD_MAIL, SITE


@pytest.fixture
def erp_app(make_prod_client: Callable[..., TestClient]) -> TestClient:
    return make_prod_client(deployment="cloud", mail=CLOUD_MAIL, public_url=SITE)


@pytest.fixture
def owner(erp_app: TestClient, prod_engine: Engine) -> ErpUser:
    """已登入、尚未建立公司的 owner；呼叫 `owner.ready()` 建立公司。"""
    return ErpUser(erp_app.app, prod_engine, "owner@example.com")
