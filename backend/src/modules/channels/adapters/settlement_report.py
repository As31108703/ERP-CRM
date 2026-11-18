"""平台撥款報表的格式（Task 14）：轉接器以 `SettlementReport` 宣告自己的撥款報表，與訂單報表的
`flat_report.FlatReport` 同一個作法——這裡只有機制，沒有任何平台的欄名；欄名與費用欄的
`fee_kind` 全部寫在各平台的轉接器（外部格式的翻譯，細部設計 §5.16「這是轉接器規格，不是比對
文字」）。解析在 `settlement_inbox.parsers`（撥款報表進件的模組）。

- `columns`：欄位鍵 → 報表欄名（非費用欄：撥款編號、撥款日、訂單編號、金額等）。
- `required`：辨識報表時必須全部出現的欄位鍵（表頭正規化後完全相等）；`required_fees` 是也必須
  出現的費用欄名。
- `dates`：日期欄的欄位鍵（由檔案匯入框架解析，`FieldDef.type="date"`）；`mandatory` 是框架檢查
  必填的欄位鍵。
- `fee_columns`：費用欄名 → 子專案 3 的 `fee_kind`（十個列舉值之一）。
- `credit_columns`：正數代表「平台補給商家」的費用欄名（例如運費補助），解析時取負數，讓
  `FeeIn.amount` 一律是「正數＝平台扣商家、負數＝平台補給商家」。
- `known_columns`：上面全部的欄名（正規化後）；檔案裡不在這裡的數字欄有非 0 值時歸到 `other`。
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from src.modules.channels.adapters.base import FileKind
from src.platform.fileimport.header import normalize_header
from src.platform.fileimport.kinds import FieldDef

FEE_KEY_PREFIX = "fee:"


@dataclass(frozen=True)
class SettlementReport:
    file_kind: FileKind
    columns: Mapping[str, str]
    required: tuple[str, ...]
    fee_columns: Mapping[str, str]
    dates: tuple[str, ...] = ()
    mandatory: tuple[str, ...] = ()
    credit_columns: frozenset[str] = field(default_factory=frozenset)
    # 辨識時也必須出現的費用欄名（報表的金額只有費用欄時，例如 mo店+ H102）
    required_fees: tuple[str, ...] = ()

    @property
    def known_columns(self) -> frozenset[str]:
        names = [*self.columns.values(), *self.fee_columns]
        return frozenset(normalize_header(n) for n in names)

    def detect(self, header: Sequence[str]) -> bool:
        present = {normalize_header(h) for h in header}
        needed = [self.columns[k] for k in self.required] + list(self.required_fees)
        return {normalize_header(n) for n in needed} <= present

    def fields(self) -> tuple[FieldDef, ...]:
        """給檔案匯入框架的欄位定義：非費用欄的鍵照 `columns`，費用欄的鍵是 `fee:<欄名>`。"""
        out = [
            FieldDef(key, label, key in self.mandatory, "date" if key in self.dates else "text")
            for key, label in self.columns.items()
        ]
        out += [FieldDef(fee_key(name), name, False, "text") for name in self.fee_columns]
        return tuple(out)


def fee_key(column: str) -> str:
    return f"{FEE_KEY_PREFIX}{column}"
