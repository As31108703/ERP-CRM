"""模組登錄：各業務模組在自己的 Task 註冊快照、還原與一致性檢查。

同一個模組鍵（例如 inventory、sales）在兩種模式有不同的實作（細部設計 §5.1）：
模擬版以 `register` 登錄，正式版以 `register_production` 登錄。正式模式查詢時先找正式版，
沒有再找共用的登錄（例如 crm 兩種模式共用同一個 ModuleSpec）；模擬模式只看 `register`。"""

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from sqlmodel import Session

# (db, workspace_id)：不成立時拋出 Problem，命令整筆回滾
Check = Callable[[Session, str], None]

MODULES = (
    "inventory",
    "sales",
    "wallets",
    "services",
    "crm",
    "projects",
    "manufacturing",
    "administration",
)
MODULE_DEPENDENCIES: dict[str, list[str]] = {
    "sales": ["inventory", "wallets"],
    "services": ["crm", "wallets"],
    "manufacturing": ["inventory", "wallets"],
}

# 正式模式的模組與順序（細部設計 §5.1）；purchasing、retail、accounting、einvoice 與子專案 5 的
# channels、logistics、developer、settlement_inbox 只在正式模式是工作區模組
PRODUCTION_MODULES = (
    "inventory",
    "purchasing",
    "sales",
    "retail",
    "manufacturing",
    "crm",
    "accounting",
    "einvoice",
    "channels",
    "logistics",
    "developer",
    "settlement_inbox",
)
PRODUCTION_MODULE_DEPENDENCIES: dict[str, list[str]] = {
    "purchasing": ["inventory", "crm"],
    "sales": ["inventory", "crm"],
    "retail": ["inventory", "sales"],
    "manufacturing": ["inventory", "purchasing"],
    # 會計的往來對象（客戶、供應商）是 crm 的紀錄
    "accounting": ["crm"],
    # 電子發票接手 sales 的發票請求（子專案 4）
    "einvoice": ["sales"],
    # 子專案 5 §5.19：通路訂單轉成 sales 的訂單；物流寄送通路與銷售的出貨；開放 API 的訂單走
    # channels 的進件；撥款報表寫入 accounting 的撥款資料
    "channels": ["sales"],
    "logistics": ["sales", "channels"],
    "developer": ["channels"],
    "settlement_inbox": ["accounting", "channels"],
}


@dataclass(frozen=True)
class ModuleSpec:
    name: str
    # (db, workspace_id) -> {集合鍵: 資料}，供 view 與 export 使用
    snapshot: Callable[[Session, str], dict[str, Any]]
    # (db, workspace_id, {集合鍵: 資料})：匯入時插入資料
    restore: Callable[[Session, str, dict[str, Any]], None]
    # 依 SPEC_ORDER 執行的模組自身檢查
    invariants: tuple[Check, ...] = ()
    # 快照中以 id 識別的資料列位置，以點分隔（例如 "orders.lines"）；匯入時由 record_ids
    # 收集所有模組的 id，在同一個集合中檢查是否重複（B§2 id_collision）
    id_paths: tuple[str, ...] = ()
    # 正式模式是否開放；未標記的模組，路由在正式模式一律回 404 not_available_in_production
    production_ready: bool = False
    # 正式模式開放的集合（路徑 `/api/v1/<模組>/<集合>`）；空的表示整個模組都開放
    production_collections: tuple[str, ...] = ()
    # 模組的白話名稱（例如「製造」），給方案檢查的訊息（「製造模組包含在進階方案」）；
    # 由模組自己宣告，不另外維護對照表
    label: str = ""
    # 模組做什麼的一句白話說明（公司資料「啟用模組」的說明文字）；由模組自己宣告
    description: str = ""


# 快照、一致性檢查與還原的固定執行順序，與模組匯入或登錄的先後無關：
# 被參照的模組在前（錢包、商品先於訂單，案件先於服務）；inventory 在 wallets 之前，
# 讓採購金額（purchase_invalid）先於流水語意（ledger_invalid）檢查，與參考系統的錯誤優先序一致
SPEC_ORDER = (
    "inventory",
    "wallets",
    "sales",
    "crm",
    "services",
    "manufacturing",
    "projects",
    "administration",
)

# 同名模組重複註冊時取代原本的設定（模組被重新匯入也不會重複）
_SPECS: dict[str, ModuleSpec] = {}
# 正式版實作（`erp` 套件）；同一個模組鍵在正式模式以這裡的登錄為準
_PRODUCTION_SPECS: dict[str, ModuleSpec] = {}

PRODUCTION = "production"


def register(spec: ModuleSpec) -> None:
    _SPECS[spec.name] = spec


def register_production(spec: ModuleSpec) -> None:
    """登錄模組的正式版實作。同名重複登錄時取代原本的設定。"""
    _PRODUCTION_SPECS[spec.name] = spec


def has_production_impl(name: str) -> bool:
    return name in _PRODUCTION_SPECS


def get_spec(name: str, mode: str = "simulation") -> ModuleSpec | None:
    """模組的登錄。正式模式先找正式版實作，沒有再找共用登錄（例如 crm）。"""
    if mode == PRODUCTION and name in _PRODUCTION_SPECS:
        return _PRODUCTION_SPECS[name]
    return _SPECS.get(name)


def production_ready_modules() -> list[str]:
    """正式模式開放的模組，依 PRODUCTION_MODULES 的順序。"""
    return [
        m
        for m in PRODUCTION_MODULES
        if (spec := get_spec(m, PRODUCTION)) is not None and spec.production_ready
    ]


def all_specs(mode: str = "simulation") -> list[ModuleSpec]:
    """依 SPEC_ORDER 排序；不在清單中的模組排在最後，彼此維持登錄順序。

    正式模式以正式版實作取代同名的模擬版登錄。"""
    specs = dict(_SPECS)
    if mode == PRODUCTION:
        specs.update(_PRODUCTION_SPECS)
    rank = {name: i for i, name in enumerate(SPEC_ORDER)}
    return sorted(specs.values(), key=lambda s: rank.get(s.name, len(SPEC_ORDER)))


# 所有模組的 invariants 都通過之後才執行的整體檢查，依 FINAL_ORDER 執行（與登錄先後無關）：
# 預留量是跨模組加總（訂單、工單），要等各模組先確認自己的資料成立，竄改工單 BOM 複本才會回
# production_invalid 而不是 reservation_invalid；工作區大小（workspace_limit）在最後，
# 與參考系統 validateWorld 的錯誤優先序一致
FINAL_ORDER = ("reservations", "workspace_limit")

_FINALS: dict[str, Check] = {}


def register_final(name: str, check: Check) -> None:
    """登錄最終檢查；同名重複登錄時取代原本的設定。"""
    _FINALS[name] = check


def final_invariants(exclude: tuple[str, ...] = ()) -> list[Check]:
    """依 FINAL_ORDER 排序；不在清單中的檢查排在最後，彼此維持登錄順序。`exclude` 的檢查略過。"""
    rank = {name: i for i, name in enumerate(FINAL_ORDER)}
    names = sorted(
        (n for n in _FINALS if n not in exclude), key=lambda n: rank.get(n, len(FINAL_ORDER))
    )
    return [_FINALS[n] for n in names]


def _children(nodes: Iterable[Any], key: str) -> Iterator[Any]:
    for node in nodes:
        child = node.get(key) if isinstance(node, dict) else None
        if isinstance(child, list):
            yield from child
        elif isinstance(child, dict):
            yield child


def ids_at(collections: dict[str, Any], path: str) -> Iterator[Any]:
    """`path` 指到的每一筆資料列的 id；鍵不存在或型別不符時略過（結構錯誤由各模組檢查）。"""
    nodes: list[Any] = [collections]
    for key in path.split("."):
        nodes = list(_children(nodes, key))
    for node in nodes:
        if isinstance(node, dict) and "id" in node:
            yield node["id"]


def record_ids(collections: dict[str, Any]) -> Iterator[Any]:
    """依 SPEC_ORDER 收集所有模組宣告（ModuleSpec.id_paths）的資料列 id。"""
    for spec in all_specs():
        for path in spec.id_paths:
            yield from ids_at(collections, path)
