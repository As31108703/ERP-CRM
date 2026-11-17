"""帳簿與報表的 Excel 匯出（openpyxl）。

`render(title, header, columns, rows) -> bytes`（多個工作表用 `render_sheets(header, sheets)`）：
- `header`：`{company, tax_id, period, printed_at, printed_by}`（白話文字）；
- `columns`：`[{key, label, numeric}]`；
- `rows`：`[{cells: {欄位鍵: 值}, level?, kind?}]`；`level` 是第一欄的縮排，`kind` 為
  `subtotal`／`total`／`section` 時整列粗體。

第一列是公司名稱與統一編號，接著報表名稱、期間、列印時間與列印者，空一列後是欄名與資料。
金額欄是數字（千分位格式），不是文字。工作表名稱與以 `= + - @`、Tab、CR 開頭的文字經
`core.xlsx_text` 處理（名稱中的禁用字元換掉；文字一律存成純文字，不會被當成公式）。
"""

import io
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font

from src.core import xlsx_text

MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_BOLD_KINDS = frozenset({"section", "subtotal", "total"})


def company_line(header: dict[str, Any]) -> str:
    company = header.get("company") or ""
    tax_id = header.get("tax_id")
    return f"{company}（統一編號 {tax_id}）" if tax_id else company


def printed_line(header: dict[str, Any]) -> str:
    return f"列印時間：{header.get('printed_at', '')}　列印者：{header.get('printed_by', '')}"


def _write(
    sheet: Any,
    title: str,
    header: dict[str, Any],
    columns: list[dict[str, Any]],
    rows: list[dict[str, Any]],
) -> None:
    sheet.title = xlsx_text.sheet_title(title)
    sheet.append([company_line(header)])
    sheet.append([title])
    sheet.append([f"期間：{header.get('period', '')}"])
    sheet.append([printed_line(header)])
    sheet.append([])
    for r in range(1, 5):
        xlsx_text.guard(sheet.cell(row=r, column=1))
    sheet.cell(row=1, column=1).font = Font(bold=True)
    sheet.cell(row=2, column=1).font = Font(bold=True, size=14)
    sheet.append([c["label"] for c in columns])
    for i in range(1, len(columns) + 1):
        xlsx_text.guard(sheet.cell(row=sheet.max_row, column=i))
    for i in range(1, len(columns) + 1):
        sheet.cell(row=sheet.max_row, column=i).font = Font(bold=True)
    for row in rows:
        cells = row.get("cells", {})
        sheet.append([cells.get(c["key"]) for c in columns])
        r = sheet.max_row
        bold = row.get("kind") in _BOLD_KINDS
        for i, c in enumerate(columns, start=1):
            cell = xlsx_text.guard(sheet.cell(row=r, column=i))
            if c.get("numeric"):
                cell.number_format = "#,##0"
            if bold:
                cell.font = Font(bold=True)
        level = int(row.get("level") or 0)
        if level:
            sheet.cell(row=r, column=1).alignment = Alignment(indent=level)
    for i, c in enumerate(columns, start=1):
        letter = sheet.cell(row=6, column=i).column_letter
        sheet.column_dimensions[letter].width = 16 if c.get("numeric") else 24


def render(
    title: str, header: dict[str, Any], columns: list[dict[str, Any]], rows: list[dict[str, Any]]
) -> bytes:
    return render_sheets(header, [(title, columns, rows)])


def render_sheets(
    header: dict[str, Any],
    sheets: list[tuple[str, list[dict[str, Any]], list[dict[str, Any]]]],
) -> bytes:
    """多個工作表（每個 `(名稱, columns, rows)`，版面與 `render` 相同）。"""
    book = Workbook()
    for i, (title, columns, rows) in enumerate(sheets):
        sheet = book.active if i == 0 else book.create_sheet()
        _write(sheet, title, header, columns, rows)
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()
