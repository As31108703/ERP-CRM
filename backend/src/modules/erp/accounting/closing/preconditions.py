"""月結前置條件掛鉤（藍圖 #66，細部設計 §5.9）。

其他模組（例如子專案 6 的「開帳月必須已完成開帳」）以 `register(name, fn)` 登記檢查；
`fn(db, company_id, yyyymm)` 回傳不通過的原因（空清單表示通過）。月結第 1 步「單據與入帳」
列出全部原因，任何一條都會擋下結帳。本模組不知道誰會登記。

- `register(name, fn)`：同名重複登記時取代原本的設定；
- `unregister(name)`：取消登記（測試用）；
- `run(db, company_id, yyyymm) -> list[str]`：依名稱排序執行，回傳全部不通過的原因。
"""

import uuid
from collections.abc import Callable

from sqlmodel import Session

Precondition = Callable[[Session, uuid.UUID, str], list[str]]

_CHECKS: dict[str, Precondition] = {}


def register(name: str, fn: Precondition) -> None:
    _CHECKS[name] = fn


def unregister(name: str) -> None:
    _CHECKS.pop(name, None)


def run(db: Session, company_id: uuid.UUID, yyyymm: str) -> list[str]:
    out: list[str] = []
    for name in sorted(_CHECKS):
        out.extend(_CHECKS[name](db, company_id, yyyymm))
    return out
