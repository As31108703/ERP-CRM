"""模組登記的唯一入口：匯入 `src.modules` 底下的每一個模組，讓它們在匯入時登記自己。

各模組在匯入時登記：
- 模組登錄（`registry.register`／`register_production`）；
- 命令表（`commands.register`／`register_production`）；
- 稽核欄位與目標名詞；
- 建立公司的掛鉤（`company.hooks`）；
- 單據日期檢查（`erp.date_guard`）；
- 背景工作的種類與排程（`jobs.register_kind`／`schedule`）；
- 事件讀取方（`events.register_consumer`）。

只匯入其中幾個模組的入口會少掉這些登記。例如命令列的 create-owner 若沒有匯入正式版模組，
公司就沒有開帳日，啟用的模組也是空的；背景工作程序沒匯入就不認得任何工作種類。所以所有入口
都先呼叫 `load()`：API（`src.app`）、命令列（`src.cli`）與背景工作程序（`src.worker`）。

要匯入的模組由套件結構自動找出（`pkgutil.walk_packages`），不維護清單：新模組放進
`src.modules` 就會被載入。登記的先後不影響執行順序（快照、一致性檢查依 registry.SPEC_ORDER，
掛鉤依名稱排序，單據日期檢查的內建項目由 date_guard 自己先登記）。
"""

import importlib
import pkgutil

import src.modules


def load() -> None:
    """匯入 `src.modules` 底下的所有模組（已匯入的不會重新執行，重複呼叫沒有副作用）。

    平台層登記背景工作種類的元件不在 `src.modules` 底下，也在這裡匯入：進站通知的處理工作
    （`integrations.process_inbound`）。"""
    importlib.import_module("src.platform.integrations.inbound")
    for info in pkgutil.walk_packages(src.modules.__path__, f"{src.modules.__name__}."):
        importlib.import_module(info.name)
