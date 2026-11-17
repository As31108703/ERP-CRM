"""會計測試的共用 fixture。

`_accounting_consistent`：每個測試結束時（`prod_engine` 清空資料表之前）執行會計不變式
（`accounting.consistency.check(db) == []`：傳票借貸平衡、餘額表與明細一致、未沖項目與沖帳
配對一致、試算平衡、資產＝負債＋權益）。
上層 `tests/erp/conftest.py` 的 `erp_app`、`owner` 與庫存一致性檢查照常套用。"""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlmodel import Session

from src.modules.erp.accounting import consistency
from tests.erp.accounting.helpers import AccUser


@pytest.fixture
def acc_owner(erp_app: TestClient, prod_engine: Engine) -> AccUser:
    """已登入、尚未建立公司的 owner；呼叫 `acc_owner.ready_books()` 建立公司。"""
    return AccUser(erp_app.app, prod_engine, "owner@example.com")


@pytest.fixture(autouse=True)
def _accounting_consistent(prod_engine: Engine) -> Iterator[None]:
    yield
    with Session(prod_engine) as db:
        assert consistency.check(db) == []
