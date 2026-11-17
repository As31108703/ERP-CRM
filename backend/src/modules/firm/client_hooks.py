"""記帳士客戶清單的掛鉤：其他模組（例如會計）在客戶公司的列上加入自己的摘要與排序方式。

事務所模組不 import 那些模組，由它們在匯入時登記（與建立公司的掛鉤相同）：

- `register(name, fn)`：`fn(db, company_id) -> dict | None`，結果放在客戶列的 `name` 鍵
  （公司沒有那個模組時回傳 None，前端不顯示那一段）；同名重複登記時取代原本的設定；
- `extras(db, company_id) -> dict`：一家公司所有登記的摘要（`{name: 結果}`）；
- `register_sort(value, label, keys)`：客戶清單的排序方式。`keys(db, company_ids)` 一次算出
  每家公司的排序值 `{company_id: 值}`（要輕量：清單要先排好全部的公司才分頁，摘要只算顯示的
  那一頁），越小越前面；沒有值（None 或不在結果裡）的排在最後，同值依公司名稱。排序方式依
  登記的順序接在內建的「依名稱」之後；
- `sorts()`：可選的排序方式 `[{value, label}]`（第一個是內建的 `name`）；
- `sort_key(value)`：排序方式的 `keys`；不認得的值為 None。
"""

import uuid
from collections.abc import Callable
from typing import Any

from sqlmodel import Session

ClientHook = Callable[[Session, uuid.UUID], dict[str, Any] | None]
SortKeys = Callable[[Session, list[uuid.UUID]], dict[uuid.UUID, Any]]

NAME_SORT = "name"
NAME_SORT_LABEL = "依名稱"

_HOOKS: dict[str, ClientHook] = {}
_SORTS: dict[str, tuple[str, SortKeys]] = {}


def register(name: str, fn: ClientHook) -> None:
    _HOOKS[name] = fn


def extras(db: Session, company_id: uuid.UUID) -> dict[str, Any]:
    return {name: fn(db, company_id) for name, fn in _HOOKS.items()}


def register_sort(value: str, label: str, key: SortKeys) -> None:
    if value == NAME_SORT:
        raise ValueError("依名稱是內建的排序方式")
    _SORTS[value] = (label, key)


def sorts() -> list[dict[str, str]]:
    return [{"value": NAME_SORT, "label": NAME_SORT_LABEL}] + [
        {"value": value, "label": label} for value, (label, _key) in _SORTS.items()
    ]


def sort_key(value: str) -> SortKeys | None:
    found = _SORTS.get(value)
    return found[1] if found is not None else None
