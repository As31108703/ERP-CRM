"""BOM 結構的圖演算法（純函式，不碰資料庫）：循環檢查與低階碼。

圖以「主件 → 元件」的鄰接表表示（`{主件: [元件, …]}`）。兩個函式都用迭代 DFS，不遞迴，
多階結構再深也不會超過 Python 的遞迴上限。
"""

from collections.abc import Hashable, Iterable, Iterator, Mapping

_IN_PROGRESS = 1
_DONE = 2
_END = object()


def find_cycle[K: Hashable](edges: Mapping[K, Iterable[K]]) -> list[K] | None:
    """有循環時回傳循環路徑，首尾是同一個節點（例如 `[A, B, C, A]`）；沒有時 None。

    依 `edges` 的鍵順序當起點，所以呼叫端把要檢查的節點放在第一個鍵，路徑就從它開始。"""
    state: dict[K, int] = {}
    for start in edges:
        if start in state:
            continue
        state[start] = _IN_PROGRESS
        path: list[K] = [start]
        stack: list[Iterator[K]] = [iter(edges.get(start, ()))]
        while stack:
            child = next(stack[-1], _END)
            if child is _END:
                state[path.pop()] = _DONE
                stack.pop()
                continue
            seen = state.get(child)
            if seen == _IN_PROGRESS:
                return [*path[path.index(child) :], child]
            if seen is None:
                state[child] = _IN_PROGRESS
                path.append(child)
                stack.append(iter(edges.get(child, ())))
    return None


def levels[K: Hashable](edges: Mapping[K, Iterable[K]]) -> dict[K, int]:
    """低階碼：沒有子節點為 0，其餘為 `1 + max(子節點)`（原料最低、成品最高）。

    只出現在子節點的鍵也有值。有循環時 ValueError。"""
    if find_cycle(edges) is not None:
        raise ValueError("BOM 形成循環，無法計算低階碼")
    children: dict[K, list[K]] = {}
    for parent, kids in edges.items():
        children.setdefault(parent, []).extend(kids)
        for kid in children[parent]:
            children.setdefault(kid, [])
    out: dict[K, int] = {}
    for root in children:
        if root in out:
            continue
        # (節點, 子節點都已計算) — 沒有循環，所以第二次取出時子節點一定都有值
        stack: list[tuple[K, bool]] = [(root, False)]
        while stack:
            node, ready = stack.pop()
            if node in out:
                continue
            kids = children[node]
            if ready:
                out[node] = 1 + max((out[k] for k in kids), default=-1)
                continue
            stack.append((node, True))
            stack.extend((k, False) for k in kids if k not in out)
    return out
