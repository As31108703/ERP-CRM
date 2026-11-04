"""建立公司時的掛鉤：其他模組在匯入時登記，`create_company` 在同一個交易的最後執行。

公司模組不知道有哪些模組登記（例如正式版進銷存的開帳日設定、總倉），所以不 import 它們，
避免反向相依。掛鉤依登記名稱排序執行，與匯入先後無關。
"""

from collections.abc import Callable
from datetime import datetime

from sqlmodel import Session

from src.platform.context import WorkspaceRow

Hook = Callable[[Session, WorkspaceRow, datetime], None]

# 名稱 → 掛鉤；同名重複登記時取代原本的設定
_HOOKS: dict[str, Hook] = {}


def register(name: str, fn: Hook) -> None:
    _HOOKS[name] = fn


def run(db: Session, company: WorkspaceRow, now: datetime) -> None:
    """依登記名稱排序執行；任一掛鉤拋出例外時，建立公司整筆回滾。"""
    for name in sorted(_HOOKS):
        _HOOKS[name](db, company, now)
