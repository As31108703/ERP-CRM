"""模組 `logistics`（物流：物流帳號、託運單、貨態）匯入時的登記（子專案 5 Task 3）。

只登錄正式版的 ModuleSpec（`production_ready=True`，相依 sales 與 channels 見
`registry.PRODUCTION_MODULE_DEPENDENCIES`）：沒有快照與還原（`snapshot` 回 `{}`、`restore` 拋
RuntimeError）、`invariants=()`。由 `erp.modules` 匯入；不 import 其他業務模組。
"""

from typing import Any

from sqlmodel import Session

from src.modules.logistics import adapters as _adapters  # noqa: F401  (登記轉接器)
from src.modules.logistics.providers import ecpay as _ecpay  # noqa: F401  (登記綠界物流)
from src.platform import registry
from src.platform.registry import ModuleSpec

MODULE = "logistics"


def _snapshot(_db: Session, _workspace_id: str) -> dict[str, Any]:
    return {}


def _restore(_db: Session, _workspace_id: str, _data: dict[str, Any]) -> None:
    raise RuntimeError("正式版模組不提供快照還原")


registry.register_production(
    ModuleSpec(
        MODULE,
        _snapshot,
        _restore,
        invariants=(),
        production_ready=True,
        label="物流",
        description="物流帳號、託運單與寄送狀態。",
    )
)
