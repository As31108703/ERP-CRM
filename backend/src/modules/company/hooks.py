"""建立公司時的掛鉤：其他模組在匯入時登記，`create_company` 在同一個交易的最後執行。

公司模組不知道有哪些模組登記（例如正式版進銷存的開帳日設定、總倉），所以不 import 它們，
避免反向相依。掛鉤依登記名稱排序執行，與匯入先後無關。

- `register(name, fn, *, applies=None)`：`applies(settings)` 為 False 時這次不執行（例如只在
  雲端版開始試用的 `billing.trial`，preflight R-7）；沒有給時一律執行。
- `register_enable(module, EnableSpec(...))`：建立公司之後才啟用模組時（`company.module_enable`）
  模組自己的處理，見 `EnableSpec`。
- `register_precheck(name, fn)`：建立公司**之前**（寫入公司列之前）的檢查
  `fn(db, settings, account_id)`，拋出 Problem 時不建立（例如每個帳號同時試用中的公司上限）。
- `register_paying(fn)`／`paying(db, company_id)`：公司是不是付費中（雲端版的訂閱 `active`，由
  `billing` 登記；沒有登記時一律 False）。付費中的公司寄邀請信不受收件人的全域額度限制
  （子專案 6 計畫裁定 19），公司模組不必匯入 billing。
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlmodel import Session

from src.config.settings import Settings
from src.platform.context import WorkspaceRow

Hook = Callable[[Session, WorkspaceRow, datetime], None]
Applies = Callable[[Settings], bool]
Precheck = Callable[[Session, Settings, UUID], None]

# 名稱 → (掛鉤, 是否適用)；同名重複登記時取代原本的設定
_HOOKS: dict[str, tuple[Hook, Applies | None]] = {}
_PRECHECKS: dict[str, Precheck] = {}
Paying = Callable[[Session, UUID], bool]
_PAYING: list[Paying] = []


def register(name: str, fn: Hook, *, applies: Applies | None = None) -> None:
    _HOOKS[name] = (fn, applies)


def register_precheck(name: str, fn: Precheck) -> None:
    _PRECHECKS[name] = fn


def run_prechecks(db: Session, settings: Settings, account_id: UUID) -> None:
    """依登記名稱排序執行建立前的檢查。"""
    for name in sorted(_PRECHECKS):
        _PRECHECKS[name](db, settings, account_id)


def run(db: Session, company: WorkspaceRow, now: datetime, *, settings: Settings) -> None:
    """依登記名稱排序執行；任一掛鉤拋出例外時，建立公司整筆回滾。"""
    for name in sorted(_HOOKS):
        fn, applies = _HOOKS[name]
        if applies is None or applies(settings):
            fn(db, company, now)


def register_paying(fn: Paying) -> None:
    """登記「公司是不是付費中」的判斷（再次登記時取代）。"""
    _PAYING[:] = [fn]


def paying(db: Session, company_id: UUID) -> bool:
    return any(fn(db, company_id) for fn in _PAYING)


# --- 建立公司之後啟用模組（SP6 使用者決定 (c)） ------------------------------------------


@dataclass(frozen=True)
class EnableSpec:
    """模組在既有公司啟用時要做的事，由模組自己登記（公司模組不 import 它們）。

    - `apply(db, company, now)`：在啟用命令的交易內、`company.modules` 已加入模組之後執行，
      補上建立公司時才會寫的資料（例如會計設定與科目表、電子發票設定），也可以排入背景工作；
    - `notice(db, company_id)`：啟用前要讓老闆知道的事（白話，例如會計從哪一天開始記帳）；
    - `setup(db, company_id)`：啟用後還沒完成的下一步 `{label, to, explanation}`（例如期初餘額），
      完成後回 None。
    """

    apply: Hook | None = None
    notice: Callable[[Session, UUID], str | None] | None = None
    setup: Callable[[Session, UUID], dict[str, str] | None] | None = None


_ENABLE: dict[str, EnableSpec] = {}


def register_enable(module: str, spec: EnableSpec) -> None:
    """登記模組在既有公司啟用時的處理；同一個模組重複登記時取代。"""
    _ENABLE[module] = spec


def enable_spec(module: str) -> EnableSpec | None:
    return _ENABLE.get(module)
