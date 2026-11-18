"""電子發票測試的共用 fixture。

- `_simulated_provider`（autouse）：每個測試清空模擬加值中心的狀態，並讓正式模式的
  `factory.get_provider` 一律回 `SimulatedProvider`（測試不連外）。
- `_einvoice_hooks`（autouse）：明確登記電子發票的處理器、門市發票登錄處理器、401 銷項資料來源與
  記帳士待辦的「發票異常」計數
  （裁定 R-16；別的測試清掉登記處後由上層 `_hook_registries` 還原，這裡再保險一次）。
- `einv_owner`：已登入、尚未建立公司的 owner；呼叫 `einv_owner.ready_einvoice()` 建立公司。

上層 `tests/erp/conftest.py` 的 `erp_app`、`owner` 與庫存一致性檢查照常套用。
"""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from src.modules.einvoice import attention
from src.modules.einvoice.handler import EInvoiceRequestHandler
from src.modules.einvoice.module import ATTENTION_KEY, ATTENTION_LABEL
from src.modules.einvoice.providers import factory, simulated
from src.modules.einvoice.providers.simulated import SimulatedProvider
from src.modules.einvoice.store_handler import EInvoiceStoreHandler
from src.modules.einvoice.vat_source import EInvoiceVatSource
from src.modules.erp import invoice_hooks, store_invoice_hooks
from src.modules.erp.accounting.vat import output_sources
from src.modules.erp.accounting.workspace import pending_summary
from tests.erp.einvoice.helpers import EinvUser


@pytest.fixture(autouse=True)
def _simulated_provider() -> Iterator[None]:
    simulated.reset_for_tests()
    with factory.override(lambda cid, _env: SimulatedProvider(cid)):
        yield
    simulated.reset_for_tests()


@pytest.fixture(autouse=True)
def _einvoice_hooks() -> None:
    invoice_hooks.register(EInvoiceRequestHandler())
    store_invoice_hooks.register(EInvoiceStoreHandler())
    output_sources.register(EInvoiceVatSource())
    pending_summary.register(ATTENTION_KEY, ATTENTION_LABEL, attention.count)


@pytest.fixture
def einv_owner(erp_app: TestClient, prod_engine: Engine) -> EinvUser:
    return EinvUser(erp_app.app, prod_engine, "owner@example.com")
