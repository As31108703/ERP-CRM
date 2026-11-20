"""正式版模組的登錄（子專案 2 §5.1）：inventory、purchasing、sales、retail、manufacturing、
accounting。

- 模組鍵與模擬版相同（purchasing、retail 只在正式模式提供），以 `registry.register_production`
  登錄，正式模式以這裡的登錄取代模擬版；模擬模式完全不受影響。
- 正式模式沒有快照與還原（不提供備份匯入匯出），`restore` 一律拋出 RuntimeError。
- `invariants=()`：一致性改由各命令自己檢查本次異動，不在每個命令全表掃描。
- manufacturing 在第二段加入（BOM、工單等都在 `erp.manufacturing`）。
- accounting 在子專案 3 加入（傳票、應收應付、營業稅等都在 `erp.accounting`）。
- einvoice 在子專案 4 加入：程式在 `src.modules.einvoice`（細部設計 §5.2 指定的路徑），
  ModuleSpec 在它自己的 `module` 登錄，這裡匯入它，讓只載入 `erp` 的入口也有登錄。
- channels、logistics、developer、settlement_inbox 在子專案 5 加入：程式在 `src.modules.<模組>`，
  與 einvoice 相同，由各自的 `module` 登錄、這裡匯入。
"""

from typing import Any

from sqlmodel import Session

from src.modules.channels import module as _channels  # noqa: F401  (登錄 channels)
from src.modules.developer import module as _developer  # noqa: F401  (登錄 developer)
from src.modules.einvoice import module as _einvoice  # noqa: F401  (登錄 einvoice)
from src.modules.logistics import module as _logistics  # noqa: F401  (登錄 logistics)
from src.modules.settlement_inbox import module as _settlement_inbox  # noqa: F401
from src.platform import registry
from src.platform.registry import ModuleSpec

NAMES = ("inventory", "purchasing", "sales", "retail", "manufacturing", "accounting")
# 各模組的白話名稱（`ModuleSpec.label`，方案檢查的訊息用）
LABELS = {
    "inventory": "庫存",
    "purchasing": "採購",
    "sales": "銷售",
    "retail": "零售",
    "manufacturing": "製造",
    "accounting": "會計",
}
# 各模組的一句說明（`ModuleSpec.description`，公司資料「啟用模組」顯示）
DESCRIPTIONS = {
    "inventory": "商品、倉庫、庫存數量與期初開帳。",
    "purchasing": "供應商、採購單、進貨與進貨退出。",
    "sales": "報價、訂單、出貨、銷貨退回與訂金。",
    "retail": "門市銷售、收銀機檔案匯入與會員。",
    "manufacturing": "BOM、工單、領料完工、MRP 與成本結算。",
    "accounting": "單據自動產生傳票、應收應付、銀行對帳、月結、營業稅與財務報表。",
}


def _snapshot(_db: Session, _workspace_id: str) -> dict[str, Any]:
    return {}


def _restore(_db: Session, _workspace_id: str, _data: dict[str, Any]) -> None:
    raise RuntimeError("正式版模組不提供快照還原")


for _name in NAMES:
    registry.register_production(
        ModuleSpec(
            _name,
            _snapshot,
            _restore,
            invariants=(),
            production_ready=True,
            label=LABELS[_name],
            description=DESCRIPTIONS[_name],
        )
    )
