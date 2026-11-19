"""轉接器介面與登記處（子專案 5 Task 3，細部設計 §5.4）。"""

import pytest

from src.modules.channels.adapters.base import (
    CAPABILITIES,
    all_adapters,
    find_adapter,
    get_adapter,
    register_adapter,
    require_capability,
)
from src.modules.erp.sales.channels import KINDS
from tests.erp.channels.helpers import FakeAdapter, registered


def test_capability_gate(fake_platform: FakeAdapter):
    require_capability(fake_platform, "file_orders")
    with pytest.raises(RuntimeError):
        require_capability(fake_platform, "api_orders")
    with pytest.raises(RuntimeError):
        fake_platform.fetch_orders(None, None, None)  # type: ignore[arg-type]
    assert get_adapter("shopee") is fake_platform

    website = get_adapter("website")
    assert website.capabilities == {"open_api"}
    assert website.credential_kind is None
    assert not hasattr(website, "label")
    assert all(a.kind in KINDS for a in all_adapters())
    assert all(a.capabilities <= CAPABILITIES for a in all_adapters())


def test_registry_rules():
    with pytest.raises(ValueError):
        register_adapter(FakeAdapter("lazada"))
    with pytest.raises(ValueError):
        register_adapter(FakeAdapter("momo_store", ("teleport",)))
    before = find_adapter("pchome_24h")
    with registered(FakeAdapter("pchome_24h", ("file_orders", "api_orders"))) as fake:
        assert get_adapter("pchome_24h") is fake
    assert find_adapter("pchome_24h") is before
