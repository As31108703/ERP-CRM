"""沒有 API 的物流服務（第一版保底，細部設計 §5.10「黑貓、新竹」）：只有 `file_tracking`。

- `manual`：自行輸入的託運單號（任何物流業者）；
- `tcat`、`hct`：使用者在物流商自己的系統建單、印單，託運單號以檔案、刷單號或手動帶回。
  取得規格書後，轉接器加上 `create`、`status_poll` 能力即可，資料模型不用改；
- `platform`：平台物流（蝦皮、momo 等），單號與狀態隨平台訂單同步（`platform_sync`）。
`manual` 與 `platform` 不建立物流帳號（`account_creatable = False`）。
"""

from typing import ClassVar

from src.modules.logistics.adapters.base import BaseLogisticsAdapter

FILE_ONLY = frozenset({"file_tracking"})


class ManualAdapter(BaseLogisticsAdapter):
    provider: ClassVar[str] = "manual"
    capabilities: ClassVar[frozenset[str]] = FILE_ONLY
    account_creatable: ClassVar[bool] = False


class TcatAdapter(BaseLogisticsAdapter):
    provider: ClassVar[str] = "tcat"
    capabilities: ClassVar[frozenset[str]] = FILE_ONLY
    services: ClassVar[tuple[str, ...]] = ("home",)


class HctAdapter(BaseLogisticsAdapter):
    provider: ClassVar[str] = "hct"
    capabilities: ClassVar[frozenset[str]] = FILE_ONLY
    services: ClassVar[tuple[str, ...]] = ("home",)


class PlatformAdapter(BaseLogisticsAdapter):
    provider: ClassVar[str] = "platform"
    capabilities: ClassVar[frozenset[str]] = FILE_ONLY
    account_creatable: ClassVar[bool] = False
