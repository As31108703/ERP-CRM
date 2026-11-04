"""模組登記的唯一入口：匯入所有模組，讓它們在匯入時登記自己。

各模組在匯入時登記：
- 模組登錄（`registry.register`／`register_production`）；
- 命令表（`commands.register`／`register_production`）；
- 稽核欄位與目標名詞；
- 建立公司的掛鉤（`company.hooks`）；
- 單據日期檢查（`erp.date_guard`）。

只匯入其中幾個模組的入口會少掉這些登記。例如命令列的 create-owner 若沒有匯入正式版模組，
公司就沒有開帳日，啟用的模組也是空的。所以所有入口都先呼叫 `load()`：API（`src.app`）、
命令列（`src.cli`），以及之後的背景工作程序（`python -m src.worker`，子專案 2 §5.18）。
新模組加在這裡。
"""

import importlib

# 依序匯入；登記的先後不影響執行順序（快照、一致性檢查依 registry.SPEC_ORDER，
# 掛鉤依名稱排序，單據日期檢查的內建項目由 date_guard 自己先登記）
MODULES = (
    "src.modules.catalog.router",
    "src.modules.workspace.router",
    "src.modules.wallets.router",
    "src.modules.inventory.router",
    "src.modules.sales.router",
    "src.modules.crm.personal",
    "src.modules.crm.router",
    "src.modules.services.router",
    "src.modules.manufacturing.router",
    "src.modules.projects.router",
    "src.modules.administration.router",
    "src.modules.reports.router",
    "src.modules.workbench.router",
    "src.modules.backup.router",
    "src.modules.learning.router",
    "src.modules.guide.router",
    "src.modules.auth.router",
    "src.modules.company.router",
    "src.modules.company.audit_router",
    "src.modules.firm.router",
    "src.modules.erp.routers",
)


def load() -> None:
    """匯入所有模組（重複呼叫沒有副作用）。"""
    for name in MODULES:
        importlib.import_module(name)
