"""建立公司時的掛鉤：其他模組在匯入時登記，`create_company` 在同一個交易的最後執行。

公司模組不知道有哪些模組登記（例如正式版進銷存的開帳日設定、總倉），所以不 import 它們，
避免反向相依。掛鉤依登記名稱排序執行，與匯入先後無關。

- `register(name, fn, *, applies=None)`：`applies(settings)` 為 False 時這次不執行（例如只在
  雲端版開始試用的 `billing.trial`，preflight R-7）；沒有給時一律執行。
- `register_precheck(name, fn)`：建立公司**之前**（寫入公司列之前）的檢查
  `fn(db, settings, account_id)`，拋出 Problem 時不建立（例如每個帳號同時試用中的公司上限）。
"""

from collections.abc import Callable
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
