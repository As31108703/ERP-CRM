"""搬遷範本（細部設計 §5.3.3、計畫裁定 2、3）：`build_template(ctx, kind) -> bytes`。

工作表依序：
1. 「資料」：第 1 列是欄位的顯示名稱，必填欄位加「＊」並以底色 `FFF2CC` 標示，第 2 列起空白；
   文字欄的欄格式是文字（`@`），統編、手機、編號前面的 0 不會被 Excel 去掉；
   列舉欄位設 Excel 資料驗證下拉（選項是 `enum_labels`；不在選項裡時只提醒、不擋）。
   期初庫存的「倉庫代號」下拉是公司目前未封存的倉庫代號
   （清單放在 `_fields` 第 4 列起，代號含逗號也不會被拆開）。
2. 「說明」：每個欄位一列：欄位、說明、是否必填、格式、例子、允許值。
3. 「範例」：三列範例資料（放在另一頁，不會被當成資料匯入）。
4. `_fields`（隱藏）：第 1 列是各欄的欄位鍵，A2 是範本種類（`fields.template_id`），框架以它
   直接對應欄位並檢查種類。

全部由欄位定義表產生，不另寫欄位名稱。以 openpyxl 一般模式（非 write_only）產生，才能加資料驗證。
"""

import io
import uuid

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter, quote_sheetname
from openpyxl.worksheet.datavalidation import DataValidation
from sqlalchemy import select
from sqlmodel import Session, col

from src.core import xlsx_text
from src.modules.erp.inventory.entity import WarehouseRow
from src.modules.migration import fields
from src.platform.context import CommandContext
from src.platform.fileimport.reader import INFO_SHEETS, TEMPLATE_SHEET

DATA_SHEET = "資料"
HELP_SHEET, SAMPLE_SHEET = INFO_SHEETS
REQUIRED_MARK = "＊"
REQUIRED_FILL = "FFF2CC"
HELP_HEADER = ("欄位", "說明", "是否必填", "格式", "例子", "允許值")
# `_fields` 裡下拉清單的起始列（第 1 列欄位鍵、第 2 列範本種類、第 3 列空白）
LIST_FIRST_ROW = 4
# 期初庫存的倉庫代號下拉
WAREHOUSE_FIELD = ("migration.opening_stock", "warehouse_code")
# 下拉選單的提醒（使用者仍可繼續輸入）
VALIDATION_TITLE = "不在選項裡"
VALIDATION_ERROR = "這個值不在下拉選單裡。建議從清單選一個；其他寫法上傳後會請你設定對應的選項"
# 文字欄的儲存格格式：Excel 不會把 04595257、0912345678、00017 當成數字而去掉前面的 0
TEXT_FORMAT = "@"
XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def warehouse_codes(db: Session, company_id: uuid.UUID) -> list[str]:
    """公司目前未封存的倉庫代號（依代號排序）。"""
    rows = db.execute(
        select(WarehouseRow.code)
        .where(
            col(WarehouseRow.workspace_id) == company_id,
            col(WarehouseRow.archived_at).is_(None),
        )
        .order_by(col(WarehouseRow.code_key))
    )
    return list(rows.scalars())


def _list_validation(formula: str, data_range: str) -> DataValidation:
    # 只提醒、不擋：框架也接受內部值，其他值由預檢列為問題
    dv = DataValidation(
        type="list",
        formula1=formula,
        allow_blank=True,
        showErrorMessage=True,
        errorStyle="warning",
    )
    dv.error = VALIDATION_ERROR
    dv.errorTitle = VALIDATION_TITLE
    dv.add(data_range)
    return dv


def _data_sheet(wb: Workbook, kdef: fields.KindDef, lists: dict[str, list[str]]) -> None:
    ws = wb.create_sheet(DATA_SHEET)
    fill = PatternFill(fill_type="solid", start_color=REQUIRED_FILL, end_color=REQUIRED_FILL)
    last_row = kdef.max_rows + 1
    for index, f in enumerate(kdef.fields, start=1):
        cell = ws.cell(row=1, column=index, value=f.label + (REQUIRED_MARK if f.required else ""))
        cell.font = Font(bold=True)
        if f.required:
            cell.fill = fill
        letter = get_column_letter(index)
        ws.column_dimensions[letter].width = max(12, len(f.label) * 2 + 4)
        if f.field.type == "text":
            ws.column_dimensions[letter].number_format = TEXT_FORMAT
        data_range = f"{letter}2:{letter}{last_row}"
        if f.field.type == "enum":
            ws.add_data_validation(_list_validation(f'"{",".join(f.shown())}"', data_range))
        elif f.key in lists:
            column = get_column_letter(list(lists).index(f.key) + 1)
            end = LIST_FIRST_ROW + max(len(lists[f.key]), 1) - 1
            formula = (
                f"{quote_sheetname(TEMPLATE_SHEET)}!${column}${LIST_FIRST_ROW}:${column}${end}"
            )
            ws.add_data_validation(_list_validation(formula, data_range))
    ws.freeze_panes = "A2"


def _help_sheet(wb: Workbook, kdef: fields.KindDef) -> None:
    ws = wb.create_sheet(HELP_SHEET)
    ws.append(list(HELP_HEADER))
    for f in kdef.fields:
        ws.append(
            [
                f.label,
                f.help,
                "必填" if f.required else "選填",
                f.format_text(),
                f.example,
                f.allowed_text(),
            ]
        )
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for letter, width in zip("ABCDEF", (16, 40, 10, 24, 20, 30), strict=True):
        ws.column_dimensions[letter].width = width


def _sample_sheet(wb: Workbook, kdef: fields.KindDef) -> None:
    ws = wb.create_sheet(SAMPLE_SHEET)
    ws.append([f.label + (REQUIRED_MARK if f.required else "") for f in kdef.fields])
    for sample in kdef.samples:
        ws.append([sample.get(f.key, "") for f in kdef.fields])


def _fields_sheet(wb: Workbook, kdef: fields.KindDef, lists: dict[str, list[str]]) -> None:
    ws = wb.create_sheet(TEMPLATE_SHEET)
    ws.append([f.key for f in kdef.fields])
    ws.append([fields.template_id(kdef.kind)])
    for column, values in enumerate(lists.values(), start=1):
        for offset, value in enumerate(values):
            # 倉庫代號是使用者資料：以 = + - @ 開頭時存成純文字
            xlsx_text.guard(ws.cell(row=LIST_FIRST_ROW + offset, column=column, value=value))
    ws.sheet_state = "hidden"


def _lists(ctx: CommandContext, kdef: fields.KindDef) -> dict[str, list[str]]:
    """依公司資料產生的下拉清單（欄位鍵 → 選項）。"""
    if (kdef.kind, "warehouse_code") == WAREHOUSE_FIELD:
        return {"warehouse_code": warehouse_codes(ctx.db, ctx.require_workspace().id)}
    return {}


def build_template(ctx: CommandContext, kind: str) -> bytes:
    """種類的 Excel 範本（工作表見模組說明）。`kind` 必須在 `fields.KINDS` 裡。"""
    kdef = fields.KINDS[kind]
    lists = _lists(ctx, kdef)
    wb = Workbook()
    first = wb.active
    if first is not None:
        wb.remove(first)
    _data_sheet(wb, kdef, lists)
    _help_sheet(wb, kdef)
    _sample_sheet(wb, kdef)
    _fields_sheet(wb, kdef, lists)
    wb.active = 0
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def file_name(kind: str) -> str:
    """下載的檔名：「商品範本.xlsx」。"""
    return f"{fields.KINDS[kind].label}範本.xlsx"
