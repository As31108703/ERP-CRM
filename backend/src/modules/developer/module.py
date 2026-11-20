"""模組 `developer`（開發者：API 金鑰、webhook、開放 API）匯入時的登記（子專案 5 Task 3）。

只登錄正式版的 ModuleSpec（`production_ready=True`，相依 channels 見
`registry.PRODUCTION_MODULE_DEPENDENCIES`）：沒有快照與還原（`snapshot` 回 `{}`、`restore` 拋
RuntimeError）、`invariants=()`。由 `erp.modules` 匯入；不 import 其他業務模組。
"""

from typing import Any

from sqlmodel import Session

from src.platform import registry
from src.platform.registry import ModuleSpec

MODULE = "developer"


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
        label="開放 API",
        description="API 金鑰與 webhook，讓其他系統讀寫訂單。",
    )
)
