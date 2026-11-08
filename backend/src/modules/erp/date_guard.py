"""單據日期檢查（子專案 2 §5.2，藍圖 #26）：每個會寫入庫存或會計的命令（建立、過帳、作廢）
都呼叫 `check(ctx, doc_date, doc_kind)`。

檢查依下列固定順序執行（與登記的先後無關：模組依套件名稱匯入，會計比成本結算先登記），
第一個不通過的原因以 `Problem` 拋出。每條檢查有固定的名稱：
1. `opening_date`（`OPENING_DATE`）：單據日期早於開帳日，409 `before_opening`；
2. `gl_locked`（`GL_LOCKED`）：總帳期間已鎖定，409 `period_locked`（子專案 3 登記）；
3. `period_closed`（`PERIOD_CLOSED`）：成本已結算，409 `period_closed`（由成本結算的 Task 登記）。
總帳鎖定排在成本結算之前（子專案 3 Task 13）：月結要求成本先結算，所以鎖定的月份成本一定也已
結算；這時要先請記帳士或老闆重新開啟總帳月份（成本在總帳鎖定時不能重開），訊息要說這件事。
較晚的子專案以 `register(name, fn)` 加入，這裡不知道它們的存在。

`check(..., only=frozenset({...}))` 只執行指定名稱的檢查（例如會計單據只檢查開帳日與總帳鎖定，
不檢查成本結算，月底的成本傳票才不會被擋）；已知但尚未登記的名稱（例如子專案 3 未啟用時的
`gl_locked`）不執行；既不是已知名稱、也沒有登記的名稱（打錯字）拋出 ValueError，
避免檢查被悄悄略過。`only=None` 時執行全部。
"""

from collections.abc import Callable
from datetime import date

from src.core.problem import Problem
from src.modules.erp.common.settings import opening_date
from src.platform.context import CommandContext

Check = Callable[[CommandContext, date, str], Problem | None]

# 檢查的固定名稱（給 `register` 與 `check(only=...)` 用）
OPENING_DATE = "opening_date"
PERIOD_CLOSED = "period_closed"
GL_LOCKED = "gl_locked"
KNOWN = frozenset({OPENING_DATE, PERIOD_CLOSED, GL_LOCKED})
# 執行順序；其他名稱排在後面，依登記順序
ORDER = (OPENING_DATE, GL_LOCKED, PERIOD_CLOSED)

# 名稱 → 檢查；同名重複登記時取代原本的設定
_CHECKS: dict[str, Check] = {}


def register(name: str, fn: Check) -> None:
    _CHECKS[name] = fn


def _ordered() -> list[tuple[str, Check]]:
    rank = {name: n for n, name in enumerate(ORDER)}
    names = sorted(_CHECKS, key=lambda name: rank.get(name, len(ORDER)))
    return [(name, _CHECKS[name]) for name in names]


def check(
    ctx: CommandContext, doc_date: date, doc_kind: str, *, only: frozenset[str] | None = None
) -> None:
    if only is not None:
        unknown = sorted(only - KNOWN - _CHECKS.keys())
        if unknown:
            raise ValueError(f"不認得的單據日期檢查：{'、'.join(unknown)}")
    for name, fn in _ordered():
        if only is not None and name not in only:
            continue
        problem = fn(ctx, doc_date, doc_kind)
        if problem is not None:
            raise problem


def slash_date(d: date) -> str:
    """白話日期：`2027/1/1`（月與日不補 0）。"""
    return f"{d.year}/{d.month}/{d.day}"


def _before_opening(ctx: CommandContext, doc_date: date, _doc_kind: str) -> Problem | None:
    opening = opening_date(ctx.db, ctx.workspace_id)
    if doc_date >= opening:
        return None
    return Problem(
        409,
        "before_opening",
        f"開帳日是 {slash_date(opening)}，這張單據的日期 {slash_date(doc_date)} 在開帳日之前。"
        "開帳前的交易請留在舊系統",
        detail={"opening_date": opening.isoformat()},
    )


register(OPENING_DATE, _before_opening)
