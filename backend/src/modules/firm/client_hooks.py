"""記帳士客戶清單的掛鉤：其他模組（例如會計）在客戶公司的列上加入自己的摘要與排序方式。

事務所模組不 import 那些模組，由它們在匯入時登記（與建立公司的掛鉤相同）：

- `register(name, fn)`：`fn(db, company_id) -> dict | None`，結果放在客戶列的 `name` 鍵
  （公司沒有那個模組時回傳 None，前端不顯示那一段）；同名重複登記時取代原本的設定；
- `extras(db, company_id) -> dict`：一家公司所有登記的摘要（`{name: 結果}`）；
- `register_sort(value, label, key)`：客戶清單的排序方式。`key(row)` 由客戶列（含 `extras` 的
  結果）算出排序值，越小越前面；回傳 None 的列排在最後，同值依公司名稱。排序方式依登記的
  順序接在內建的「依名稱」之後；
- `sorts()`：可選的排序方式 `[{value, label}]`（第一個是內建的 `name`）；
- `sort_key(value)`：排序方式的 `key`；不認得的值為 None。
"""

import uuid
from collections.abc import Callable
from typing import Any

from sqlmodel import Session

ClientHook = Callable[[Session, uuid.UUID], dict[str, Any] | None]
SortKey = Callable[[dict[str, Any]], Any]

NAME_SORT = "name"
NAME_SORT_LABEL = "依名稱"

_HOOKS: dict[str, ClientHook] = {}
_SORTS: dict[str, tuple[str, SortKey]] = {}


def register(name: str, fn: ClientHook) -> None:
    _HOOKS[name] = fn


def extras(db: Session, company_id: uuid.UUID) -> dict[str, Any]:
    return {name: fn(db, company_id) for name, fn in _HOOKS.items()}


def register_sort(value: str, label: str, key: SortKey) -> None:
    if value == NAME_SORT:
        raise ValueError("依名稱是內建的排序方式")
    _SORTS[value] = (label, key)


def sorts() -> list[dict[str, str]]:
    return [{"value": NAME_SORT, "label": NAME_SORT_LABEL}] + [
        {"value": value, "label": label} for value, (label, _key) in _SORTS.items()
    ]


def sort_key(value: str) -> SortKey | None:
    found = _SORTS.get(value)
    return found[1] if found is not None else None
