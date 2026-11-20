"""搬遷種類共用的預檢與寫入規則（主檔 `master`、期初庫存 `opening_stock`、期初應收應付
`open_items` 共用）。

- `Checks`：每列只留一個結果，等級高的（error > existing > warning）取代等級低的，同等級先到先贏。
- `dups(rows, key)`：檔案內同一個鍵出現兩次以上的列 → 另一列的列號（兩列互相指出）。
- `num(value)`：數字參數的顯示（不用科學記號）。
- `field_params(kdef, key)`：問題參數的 `field`（問題清單標紅的格子）與 `field_label`。
- `too_long(...)`：文字欄超過長度上限的 `text_too_long`。
- `total_row_problem()`：使用者取消略過的合計列在寫入時的問題（以 `RowCommitError` 拋出）。
- `row_call(row_no, call)`：呼叫服務層函式，`Problem` 轉成 `RowCommitError(row_no, problem)`。
- `finish(ctx, batch, kind, changes)`：寫入完成時的一筆批次稽核紀錄（目標是匯入批次）並把開帳
  狀態改為 `in_progress`。
"""

from collections.abc import Callable, Hashable, Iterable
from decimal import Decimal
from typing import Any

from src.core.problem import Problem
from src.modules.migration import fields, state
from src.platform import audit
from src.platform.context import CommandContext
from src.platform.fileimport import kinds as fileimport
from src.platform.fileimport.entity import ImpBatchRow
from src.platform.fileimport.kinds import Level, NormalizedRow, RowCommitError, RowResult

_RANK: dict[str, int] = {"warning": 0, "existing": 1, "error": 2}


class Checks:
    """每列只留一個結果：等級高的（error > existing > warning）取代等級低的，同等級先到先贏。"""

    def __init__(self) -> None:
        self.results: dict[int, RowResult] = {}

    def add(self, row_no: int, level: Level, code: str, **params: Any) -> None:
        current = self.results.get(row_no)
        if current is None or _RANK[level] > _RANK[current.level]:
            self.results[row_no] = RowResult(row_no, level, code, params)

    def error(self, row_no: int, code: str, **params: Any) -> None:
        self.add(row_no, "error", code, **params)

    def warning(self, row_no: int, code: str, **params: Any) -> None:
        self.add(row_no, "warning", code, **params)

    def failed(self, row_no: int) -> bool:
        current = self.results.get(row_no)
        return current is not None and current.level == "error"

    def out(self) -> list[RowResult]:
        return [self.results[n] for n in sorted(self.results)]


def dups(rows: Iterable[NormalizedRow], key: Callable[[NormalizedRow], Hashable]) -> dict[int, int]:
    """檔案內權威鍵重複的列 → 同一個鍵的另一列（第一個不是自己的）列號；空的鍵不算。"""
    groups: dict[Hashable, list[int]] = {}
    for row in rows:
        k = key(row)
        if k:
            groups.setdefault(k, []).append(row.row_no)
    out: dict[int, int] = {}
    for nos in groups.values():
        if len(nos) > 1:
            for n in nos:
                out[n] = next(o for o in nos if o != n)
    return out


def num(value: Decimal) -> str:
    """數字參數的顯示（不用科學記號）：`45.123`、`-3`。"""
    return format(value.normalize(), "f") if value == value else str(value)


def field_params(kdef: fields.KindDef, key: str) -> dict[str, str]:
    """問題參數的欄位：`field`（問題清單標紅的格子）與 `field_label`（句子裡的欄位名稱）。"""
    return {"field": key, "field_label": kdef.field(key).label}


def too_long(
    checks: Checks, row: NormalizedRow, kdef: fields.KindDef, limits: dict[str, int]
) -> None:
    for key, max_len in limits.items():
        value = row.values.get(key)
        if isinstance(value, str) and len(value) > max_len:
            checks.error(row.row_no, "text_too_long", **field_params(kdef, key), max=max_len)


def total_row_problem() -> Problem:
    return Problem(
        422, "total_row", "這一列是合計列，不能匯入；請在預檢結果把它略過，或從檔案刪掉這一列"
    )


def row_call[T](row_no: int, call: Callable[[], T]) -> T:
    """呼叫服務層函式；`Problem` 轉成 `RowCommitError`（整批回滾，批次記下列號）。"""
    try:
        return call()
    except Problem as exc:
        raise RowCommitError(row_no, exc) from None


def finish(ctx: CommandContext, batch: ImpBatchRow, kind: str, changes: dict[str, Any]) -> None:
    """寫入完成：一筆批次稽核紀錄（`kind` 與 `changes` 的數字）、開帳狀態改為 `in_progress`。"""
    audit.note(
        ctx,
        target_kind=fileimport.TARGET_KIND,
        target_id=str(batch.id),
        changes={"kind": {"to": kind}, **{k: {"to": v} for k, v in changes.items()}},
    )
    state.mark_in_progress(ctx)
