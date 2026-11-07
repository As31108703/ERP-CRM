"""BOM 的圖演算法與用量計算（純函式，不需要資料庫）。"""

from decimal import Decimal

import pytest

from src.modules.erp.manufacturing.boms import need
from src.modules.erp.manufacturing.graph import find_cycle, levels


def test_find_cycle_path():
    path = find_cycle({"A": ["B"], "B": ["C"], "C": ["A"]})
    assert path is not None and len(path) == 4 and path[0] == path[-1]
    assert set(path) == {"A", "B", "C"}
    assert path == ["A", "B", "C", "A"]
    # 起點依鍵的順序
    assert find_cycle({"B": ["C"], "C": ["A"], "A": ["B"]}) == ["B", "C", "A", "B"]
    assert find_cycle({"A": ["B", "C"], "B": ["C"]}) is None
    assert find_cycle({"A": ["A"]}) == ["A", "A"]
    assert find_cycle({}) is None
    # 循環不含起點時，路徑只列循環本身
    assert find_cycle({"R": ["A"], "A": ["B"], "B": ["A"]}) == ["A", "B", "A"]


def test_find_cycle_deep_chain_is_iterative():
    """深度遠超過遞迴上限也不出錯。"""
    n = 5000
    chain = {i: [i + 1] for i in range(n)}
    assert find_cycle(chain) is None
    chain[n] = [0]
    path = find_cycle(chain)
    assert path is not None and path[0] == path[-1] == 0 and len(path) == n + 2
    assert levels({i: [i + 1] for i in range(n)})[0] == n


def test_levels():
    assert levels({"F": ["S", "X"], "S": ["X"]}) == {"X": 0, "S": 1, "F": 2}
    assert levels({"F": []}) == {"F": 0}
    # 鑽石形：同一個元件由兩條路徑到達，取最長的
    assert levels({"F": ["A", "B"], "A": ["X"], "B": ["C"], "C": ["X"]}) == {
        "F": 3,
        "A": 1,
        "B": 2,
        "C": 1,
        "X": 0,
    }
    with pytest.raises(ValueError):
        levels({"A": ["B"], "B": ["A"]})


def test_need_rounding():
    assert need(Decimal(5), Decimal(20), Decimal(10), Decimal(5), True) == Decimal("10.5")
    assert need(Decimal(1), Decimal(1), Decimal(2), Decimal(0), False) == 1
    assert need(Decimal(3), Decimal(1), Decimal(2), Decimal(0), False) == 2
    # 剛好整除時不多進位（2 × 1 ÷ 3 × 1.5 = 1）
    assert need(Decimal(2), Decimal(1), Decimal(3), Decimal(50), False) == 1
    # 允許小數時四捨五入到 4 位
    assert need(Decimal(1), Decimal(1), Decimal(3), Decimal(0), True) == Decimal("0.3333")
    assert need(Decimal(2), Decimal(1), Decimal(3), Decimal(0), True) == Decimal("0.6667")
