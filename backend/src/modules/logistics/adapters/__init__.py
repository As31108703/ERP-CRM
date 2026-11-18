"""物流轉接器：匯入時登記沒有 API 的 `manual`、`tcat`、`hct`、`platform`
（綠界由 `providers/ecpay` 登記）。"""

from src.modules.logistics.adapters.base import register_logistics_adapter
from src.modules.logistics.adapters.manual import (
    HctAdapter,
    ManualAdapter,
    PlatformAdapter,
    TcatAdapter,
)

for _adapter in (ManualAdapter(), TcatAdapter(), HctAdapter(), PlatformAdapter()):
    register_logistics_adapter(_adapter)
