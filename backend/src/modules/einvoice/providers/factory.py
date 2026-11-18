"""加值中心轉接器的工廠（細部設計 §5.12；Review Focus 4）。

- **模擬模式一律回 `SimulatedProvider`**，不看公司設定、也不看測試 override：模擬模式在任何
  情況下都不會連到綠界或財政部。
- 正式模式先看測試 override（`override(fn)`，測試用），否則依公司的
  `einvoice_setting.provider` 建立（`ecpay` → `EcpayProvider.from_db`）。
"""

import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Literal

from sqlmodel import Session

from src.config.settings import Settings
from src.modules.einvoice.entity import PROVIDER_ECPAY, EinvoiceSettingRow
from src.modules.einvoice.providers.base import EInvoiceProvider, ProviderUnavailable
from src.modules.einvoice.providers.ecpay.provider import EcpayProvider
from src.modules.einvoice.providers.simulated import SimulatedProvider

Environment = Literal["test", "live"]
Override = Callable[[uuid.UUID, str], EInvoiceProvider]

_OVERRIDE: Override | None = None


@contextmanager
def override(fn: Override | None) -> Iterator[None]:
    """測試用：區塊內正式模式的 `get_provider` 改由 `fn(company_id, environment)` 建立。
    離開區塊時恢復原本的設定（可巢狀）。"""
    global _OVERRIDE
    previous = _OVERRIDE
    _OVERRIDE = fn
    try:
        yield
    finally:
        _OVERRIDE = previous


def get_provider(
    settings: Settings,
    db: Session,
    company_id: uuid.UUID,
    *,
    environment: Environment,
) -> EInvoiceProvider:
    if settings.app.mode != "production":
        return SimulatedProvider(company_id)
    if _OVERRIDE is not None:
        return _OVERRIDE(company_id, environment)
    row = db.get(EinvoiceSettingRow, company_id)
    if row is None:
        raise ProviderUnavailable("公司沒有電子發票設定（einvoice_setting）")
    if row.provider == PROVIDER_ECPAY:
        return EcpayProvider.from_db(settings, db, company_id, environment)
    raise RuntimeError(f"不認得的加值中心：{row.provider}")
