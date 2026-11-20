"""宣告式命令表：每個模組在載入時宣告自己的命令（action、權限、類型、是否只在模擬模式提供）。

- 啟動時 `validate_all` 檢查：每個命令都要宣告權限；正式模式不能有 `delete` 類型的命令
  （只在模擬模式提供的除外），符合 `limits.READ_ONLY_REQUIRED` 的命令必須
  `allowed_when_read_only=True`。不通過就拒絕啟動。
- 正式模式下，命令管線在 Origin、CSRF 與身分檢查之前呼叫 `require_available`：
  模擬專用的命令、未標記 `production_ready` 的模組、未開放的集合一律回 404
  `not_available_in_production`，不透露功能是否存在或需要什麼權限。
- 讀取路由以 `available(...)` 依賴做同樣的檢查。
- 模擬模式只做宣告，不檢查可用性與權限，行為與加入命令表之前完全相同。
- 正式版實作（`erp` 套件）以 `register_production` 宣告命令。模組有正式版實作時
  （`registry.has_production_impl`），正式模式只開放以 `register_production` 宣告的命令，
  同模組的模擬版命令一律 404（例如模擬版的 `order.create`、`product.create`）。
  以 `register_production` 宣告的命令必須有 `label`，否則拒絕啟動。

權限名稱：`<module>:read|write`、權限表中的名稱（`permissions.known_permissions()`，例如
`sales:ship`、`cost:close`），平台另有 `PLATFORM_PERMISSIONS`。
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from fastapi import Request
from loguru import logger

from src.config.settings import Settings
from src.core.problem import Problem
from src.platform import permissions, registry

# `pii_erase`：停止利用並遮蔽當事人的個資（子專案 6 Task 20，`privacy.erase_subject`）
Kind = Literal["create", "update", "transition", "delete", "preference", "system", "pii_erase"]

PLATFORM_PERMISSIONS = frozenset(
    {
        "company:read",
        "company:manage",
        "company:manage_members",
        "company:manage_engagements",
        "audit:read",
        "guide:write",
    }
)
_MODULE_PERMISSION_RE = re.compile(r"[a-z_]+:(read|write)", re.ASCII)
_API_PREFIX = "/api/v1/"
# 開放 API（子專案 5，API 金鑰身分）：自己的子應用，路徑不屬於任何模組的集合
OPEN_API_PREFIX = "/api/open/v1/"


@dataclass(frozen=True)
class Command:
    action: str
    permission: str
    kind: Kind
    simulation_only: bool = False
    # 只在雲端部署提供（例如記帳事務所）；自架版一律 404 not_available_in_production
    cloud_only: bool = False
    # 命令的白話動作名稱（例如「封存客戶」），給稽核紀錄的「動作」篩選與句子使用；
    # 由命令自己宣告，不另外維護對照表
    label: str | None = None
    # 背景工作能否以系統身分執行（`pipeline.run_system`）；未宣告的命令系統一律 403
    allow_system: bool = False
    # 公司唯讀（例如訂閱到期）時仍可執行的命令（例如作廢已開出的發票、匯出資料）；
    # 唯讀檢查見 `limits.check_command`，必須放行的命令見 `limits.READ_ONLY_REQUIRED`
    allowed_when_read_only: bool = False
    # 保存期限的義務（例如個資遮蔽）：模組關閉時也要執行，`pipeline.run_system` 不檢查模組閘
    # （其餘步驟照舊：公司列鎖、收據、history、一致性檢查、稽核）。只能用在 `allow_system` 的
    # `system` 命令（HTTP 與 API 金鑰的路徑照樣有模組閘）
    module_exempt: bool = False


# action → (宣告的模組, 命令)；同一模組重新載入時取代原本的宣告
_COMMANDS: dict[str, tuple[str, Command]] = {}
# 以 register_production 宣告的 action（正式版實作的命令）
_PRODUCTION_ACTIONS: set[str] = set()


def _declare(module: str, cmds: tuple[Command, ...]) -> None:
    for cmd in cmds:
        if cmd.module_exempt and not (cmd.allow_system and cmd.kind == "system"):
            raise ValueError(f"命令 {cmd.action} 不是系統命令，不能略過模組閘")
        prior = _COMMANDS.get(cmd.action)
        if prior is not None and prior[0] != module:
            raise ValueError(f"命令 {cmd.action} 已由 {prior[0]} 宣告，不能再由 {module} 宣告")
        _COMMANDS[cmd.action] = (module, cmd)


def register(module: str, *cmds: Command) -> None:
    """宣告模組的命令。同一個 action 不能屬於兩個模組，也不能與正式版命令同名
    （否則會取代正式版的宣告）。"""
    for cmd in cmds:
        if cmd.action in _PRODUCTION_ACTIONS:
            raise ValueError(f"命令 {cmd.action} 已是正式版的命令，模擬版請用另一個名稱")
    _declare(module, cmds)


def register_production(module: str, *cmds: Command) -> None:
    """宣告模組正式版實作的命令（規則同 `register`）。模組有正式版實作時，正式模式只開放
    以這個函式宣告的命令。action 不能與模擬版的命令同名（否則會取代模擬版的宣告）。"""
    for cmd in cmds:
        if cmd.action in _COMMANDS and cmd.action not in _PRODUCTION_ACTIONS:
            raise ValueError(f"命令 {cmd.action} 已是模擬版的命令，正式版請用另一個名稱")
    _declare(module, cmds)
    _PRODUCTION_ACTIONS.update(cmd.action for cmd in cmds)


def is_production_command(action: str) -> bool:
    return action in _PRODUCTION_ACTIONS


def get(action: str) -> Command:
    """取得命令宣告；未宣告時拋出 KeyError。"""
    return _COMMANDS[action][1]


def module_of(action: str) -> str:
    """宣告命令的模組；未宣告時拋出 KeyError。"""
    return _COMMANDS[action][0]


def all_commands() -> list[tuple[str, Command]]:
    """所有已宣告的 `(模組, 命令)`，依 action 排序。"""
    return [_COMMANDS[action] for action in sorted(_COMMANDS)]


def _permission_ok(permission: str) -> bool:
    return (
        permission in PLATFORM_PERMISSIONS
        or permission in permissions.known_permissions()
        or _MODULE_PERMISSION_RE.fullmatch(permission) is not None
    )


def validate_all(settings: Settings) -> None:
    """啟動檢查；不通過時拋出 ValueError，訊息列出所有不合規的命令。"""
    production = settings.app.mode == "production"
    errors: list[str] = []
    for module, cmd in all_commands():
        if not cmd.permission:
            errors.append(f"{module} 的命令 {cmd.action} 沒有宣告權限")
        elif not _permission_ok(cmd.permission):
            errors.append(f"{module} 的命令 {cmd.action} 權限名稱不符：{cmd.permission}")
        if production and cmd.kind == "delete" and not cmd.simulation_only:
            errors.append(f"{module} 的命令 {cmd.action} 是刪除類型，正式模式不提供刪除")
        if cmd.action in _PRODUCTION_ACTIONS and not cmd.label:
            errors.append(f"{module} 的命令 {cmd.action} 是正式版命令，沒有宣告 label")
    if production:
        # 唯讀時必須放行的命令（子專案 6，`limits.READ_ONLY_REQUIRED`）
        from src.platform import limits

        errors.extend(limits.validate_read_only(all_commands()))
        # 還沒有命令符合的樣式只記下（之後的子專案才登記），不擋啟動
        unmatched = limits.unmatched_patterns(all_commands())
        if unmatched:
            logger.info("唯讀放行清單中尚未有命令符合的樣式：{}", "、".join(unmatched))
    if errors:
        raise ValueError("命令表檢查失敗：" + "；".join(errors))


def _not_available() -> Problem:
    return Problem(404, "not_available_in_production", "正式版不提供這項功能")


def not_available() -> Problem:
    """404 not_available_in_production（給需要自行判斷集合的讀取路由）。"""
    return _not_available()


def production_only(request: Request) -> None:
    """正式模式專用路由的 FastAPI 依賴：模擬模式回 404 not_found，與路由不存在相同。
    掛在路由的 `dependencies`，在身分檢查之前執行，模擬模式不會因此建立 session。"""
    settings: Settings = request.app.state.settings
    if settings.app.mode != "production":
        raise Problem(404, "not_found", "找不到指定的 API")


def route_path(request: Request) -> str | None:
    """請求比對到的路由樣板（例如 `/api/v1/crm/contacts/{record_id}`），不是原始 URL；
    以樣板判斷集合，不受編碼、重複斜線等 URL 寫法影響。尚未比對到路由時為 None。
    掛載的子應用（例如開放 API `/api/open/v1`）的樣板只有子應用內的路徑，前面補上掛載點
    （`root_path` 去掉伺服器層級的 `app_root_path`），得到完整的樣板。"""
    path = getattr(request.scope.get("route"), "path", None)
    if path is None:
        return None
    if "app_root_path" not in request.scope:  # 沒有經過掛載點（最上層的應用）
        return path
    root = str(request.scope.get("root_path", ""))
    top = str(request.scope["app_root_path"])
    return f"{root.removeprefix(top)}{path}"


def _platform_features() -> set[str]:
    """平台功能：在命令表宣告過命令、但沒有 ModuleSpec 的模組（workspace、backup、guide、
    learning…）。由各模組自己的宣告推得，不另外維護清單。"""
    return {m for m, _ in _COMMANDS.values() if registry.get_spec(m, registry.PRODUCTION) is None}


def _collection(module: str, path: str | None) -> str | None:
    """路由樣板 `/api/v1/<module>/<collection>/...` 的集合；路徑不屬於這個模組時為 None。"""
    prefix = f"{_API_PREFIX}{module}/"
    if path is None or not path.startswith(prefix):
        return None
    return path[len(prefix) :].split("/", 1)[0] or None


def _module_available(module: str, path: str | None, *, check_collection: bool) -> bool:
    """模組是否開放。平台功能（見 `_platform_features`）由命令或依賴本身的 simulation_only
    決定；既不是業務模組也不是平台功能的名稱一律關閉。"""
    spec = registry.get_spec(module, mode=registry.PRODUCTION)
    if spec is None:
        return module in _platform_features()
    if not spec.production_ready:
        return False
    if check_collection and spec.production_collections:
        # 開放 API 不是模組的集合路由：模組開放（production_ready）就可用，由路由自己的
        # 權限範圍（scope）決定能做什麼
        if path is not None and path.startswith(OPEN_API_PREFIX):
            return True
        return _collection(module, path) in spec.production_collections
    return True


def require_available(
    settings: Settings, action: str, module: str | None, *, path: str | None = None
) -> None:
    """正式模式下，命令不可用時拋出 404 not_available_in_production；模擬模式不檢查。

    `module` 是管線的模組閘（可能是 None，例如 `office.enable`）；命令宣告的模組也一併檢查。
    `path` 是請求比對到的路由樣板（`route_path(request)`），用來判斷 crm 這類只開放部分集合
    的模組；路徑不屬於該模組時視為未開放。
    未宣告的命令在正式模式一律不可用。"""
    if settings.app.mode != "production":
        return
    entry = _COMMANDS.get(action)
    if entry is None:
        raise _not_available()
    owner, cmd = entry
    if cmd.simulation_only:
        raise _not_available()
    if cmd.cloud_only and settings.app.deployment != "cloud":
        raise _not_available()
    # 模組有正式版實作時，同模組的模擬版命令不開放
    if registry.has_production_impl(owner) and action not in _PRODUCTION_ACTIONS:
        raise _not_available()
    if not _module_available(owner, path, check_collection=True):
        raise _not_available()
    if (
        module is not None
        and module != owner
        and not _module_available(module, path, check_collection=True)
    ):
        raise _not_available()


def available(module: str | None, *, simulation_only: bool = False) -> Callable[[Request], None]:
    """讀取路由用的 FastAPI 依賴：正式模式下，模擬專用或模組未開放時回 404。

    掛在路由或 router 的 `dependencies`，會在 `touch_session`（建立 session、計入速率）之前執行。"""

    def check(request: Request) -> None:
        settings: Settings = request.app.state.settings
        if settings.app.mode != "production":
            return
        if simulation_only:
            raise _not_available()
        if module is not None and not _module_available(
            module, route_path(request), check_collection=False
        ):
            raise _not_available()

    return check
