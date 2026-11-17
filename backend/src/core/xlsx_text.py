"""Excel 匯出的文字安全（T12 review I1、I3），帳簿報表、庫存報表與匯入問題清單共用。

- `guard(cell)`：文字以 `=`、`+`、`-`、`@`、Tab 或 CR 開頭時，強制存成純文字（`data_type = "s"`），
  Excel 不會當成公式執行（例如客戶名稱或傳票摘要寫成 `=HYPERLINK(…)`）。文字內容原樣保留；
- `sheet_title(title)`：工作表名稱不能含 `\\ / ? * [ ] :`、最長 31 字。這些字元一律換成「_」再截斷，
  名稱來自使用者資料（科目、往來對象名稱）時也不會失敗。規則是機械式的，不維護對照表。
"""

import re
from typing import Any

FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_SHEET_FORBIDDEN = re.compile(r"[\\/?*\[\]:]")
SHEET_TITLE_MAX = 31


def risky(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(FORMULA_PREFIXES)


def guard(cell: Any) -> Any:
    """`cell` 是 openpyxl 的儲存格（一般或 write-only）；回傳同一個儲存格。"""
    if risky(cell.value):
        cell.data_type = "s"
    return cell


def sheet_title(title: str | None, default: str = "報表") -> str:
    cleaned = _SHEET_FORBIDDEN.sub("_", title or "").strip()
    return (cleaned or default)[:SHEET_TITLE_MAX]
