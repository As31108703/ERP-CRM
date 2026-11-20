"""模組 `settlement_inbox`：撥款報表進件匯入時的登記（子專案 5 Task 3）。

只登錄正式版的 ModuleSpec（`production_ready=True`，相依 accounting 與 channels 見
`registry.PRODUCTION_MODULE_DEPENDENCIES`）：沒有快照與還原（`snapshot` 回 `{}`、`restore` 拋
RuntimeError）、`invariants=()`。由 `erp.modules` 匯入；不 import 其他業務模組。
"""

from typing import Any

from sqlmodel import Session

from src.platform import registry
from src.platform.registry import ModuleSpec

MODULE = "settlement_inbox"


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
        label="撥款報表",
        description="上傳或接收平台撥款報表，自動比對入帳。",
    )
)
