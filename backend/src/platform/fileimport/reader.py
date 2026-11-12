"""讀檔與編碼判斷（細部設計 §5.18 第 4 項、§8）。

- CSV：先以嚴格 UTF-8（可有 BOM）解碼，失敗再以 CP950（Big5）解碼，兩者都失敗 422
  `file_encoding`，請使用者另存為「CSV UTF-8」。含 NUL 字元的內容視為二進位檔，同樣 422。
- XLSX：openpyxl 唯讀模式（`read_only=True, data_only=True`，公式取上次計算的值）。
  第一個不叫 `_fields` 的工作表是資料；有名為 `_fields` 的工作表（範本的隱藏頁）時，
  它的第一列是各欄的欄位鍵。除了這兩個以外不能有其他工作表（422 `file_structure`），
  解壓後的總大小超過 `MAX_UNCOMPRESSED_BYTES` 也是 422 `file_structure`（壓縮炸彈），
  都在 openpyxl 解析之前檢查。數字儲存格的欄序記在 `Table.numeric`（Excel 日期序號只認這些）。
- TXT（只有種類宣告 `.txt` 時接受）：與 CSV 相同的解碼；內容有定位字元時以定位字元分欄，
  否則以逗號分欄（網銀匯出的文字檔）。
- CSV／TXT 的格子以 `'` 開頭、後面像公式時去掉 `'`（問題清單 CSV 的防公式注入加的，
  見 `csv_guard`），改好再上傳的值與原檔相同。
- 其他副檔名（或種類沒有宣告的副檔名）422 `file_encoding`。

每個儲存格一律轉成字串（空白儲存格為 `""`），每列去掉結尾的空白儲存格；檔案結尾的空白列
去掉，中間的空白列保留（列號與原檔一致）。不記錄任何檔案內容。
"""

import csv
import io
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Literal

from src.core import xlsx_text
from src.core.problem import Problem
from src.platform.fileimport.values import parse_number

MAX_FILE_BYTES = 20 * 1024 * 1024
# 每列最多讀幾欄；超過時 422（避免格式異常的檔案撐爆記憶體）
MAX_COLUMNS = 256
# XLSX（zip）解壓後的總大小上限
MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
TEMPLATE_SHEET = "_fields"

Encoding = Literal["utf-8", "cp950", "xlsx"]
# 支援的副檔名與白話名稱（匯入精靈的說明文字）
EXTENSIONS: dict[str, str] = {".csv": "CSV", ".xlsx": "Excel（.xlsx）", ".txt": "文字檔（.txt）"}
DEFAULT_EXTENSIONS = (".csv", ".xlsx")


@dataclass(frozen=True)
class Table:
    rows: list[list[str]]
    encoding: Encoding
    # 範本隱藏頁 `_fields` 的第一列（各欄的欄位鍵）；沒有隱藏頁時為 None
    field_keys: list[str] | None = None
    # 與 rows 對齊：每列中 XLSX 數字儲存格的欄序；CSV 沒有（空串列）
    numeric: list[tuple[int, ...]] = field(default_factory=list)

    def numeric_cols(self, index: int) -> tuple[int, ...]:
        return self.numeric[index] if index < len(self.numeric) else ()


def _encoding_problem() -> Problem:
    return Problem(
        422,
        "file_encoding",
        "無法讀取這個檔案。請在 Excel 以「另存新檔」選擇「CSV UTF-8（逗號分隔）」或 XLSX 後再上傳",
    )


def _structure_problem(message: str) -> Problem:
    return Problem(422, "file_structure", message)


def _check_zip(data: bytes) -> None:
    """解析前先看 zip 目錄：解壓後的總大小。"""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            total = sum(info.file_size for info in archive.infolist())
    except (zipfile.BadZipFile, OSError, ValueError):
        raise _encoding_problem() from None
    if total > MAX_UNCOMPRESSED_BYTES:
        raise _structure_problem("這個 XLSX 解壓後太大，請只保留要匯入的資料後另存新檔再上傳")


def _too_many(limit: int) -> Problem:
    return Problem(422, "payload_invalid", f"檔案超過上限（最多 {limit} 列、{MAX_COLUMNS} 欄）")


def _trim(cells: list[str]) -> list[str]:
    end = len(cells)
    while end and cells[end - 1] == "":
        end -= 1
    return cells[:end]


def _finish(rows: list[list[str]]) -> list[list[str]]:
    while rows and not rows[-1]:
        rows.pop()
    return rows


def _check_row(cells: list[str], count: int, max_rows: int | None) -> None:
    if len(cells) > MAX_COLUMNS:
        raise _too_many(max_rows or 0)
    if max_rows is not None and count > max_rows:
        raise _too_many(max_rows)


def _decode(data: bytes) -> tuple[str, Encoding]:
    for codec, name in (("utf-8-sig", "utf-8"), ("cp950", "cp950")):
        try:
            text = data.decode(codec)
        except UnicodeDecodeError:
            continue
        if "\x00" in text:
            break
        return text, name  # type: ignore[return-value]
    raise _encoding_problem()


def _formula_like(text: str) -> bool:
    return xlsx_text.risky(text) and parse_number(text) is None


def csv_guard(text: str) -> str:
    """問題清單 CSV 防公式注入：以 `= + - @`、Tab、CR 開頭又不是數字（例如 `-500`）的格子
    前面加 `'`。改好再上傳時 `csv_unguard` 去掉，值與原檔相同。"""
    return f"'{text}" if _formula_like(text) else text


def csv_unguard(text: str) -> str:
    """`csv_guard` 的反向：`'` 後面是像公式的文字時去掉 `'`（其他以 `'` 開頭的值不動）。"""
    if text.startswith("'") and _formula_like(text[1:]):
        return text[1:].strip()
    return text


def _read_csv(data: bytes, max_rows: int | None, *, text_file: bool = False) -> Table:
    text, encoding = _decode(data)
    rows: list[list[str]] = []
    count = 0
    delimiter = "\t" if text_file and "\t" in text else ","
    try:
        for record in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter):
            cells = _trim([csv_unguard(c.strip()) for c in record])
            if cells:
                count += 1
            _check_row(cells, count, max_rows)
            rows.append(cells)
    except csv.Error:
        raise _encoding_problem() from None
    return Table(_finish(rows), encoding)


def cell_text(value: Any) -> str:
    """XLSX 儲存格的值轉成字串：整數值的數字不帶小數點，日期為 `YYYY-MM-DD`
    （有時間時加上 `HH:MM:SS`），布林值為 `TRUE`／`FALSE`。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return format(Decimal(repr(value)).normalize(), "f")
    if isinstance(value, datetime):
        if value.time() == time(0, 0):
            return value.date().isoformat()
        return value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, date | time):
        return value.isoformat()
    return str(value).strip()


def _xlsx_rows(data: bytes, max_rows: int | None) -> Table:
    from openpyxl import load_workbook

    _check_zip(data)
    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        sheets = wb.worksheets
        data_sheets = [ws for ws in sheets if ws.title != TEMPLATE_SHEET]
        if not data_sheets:
            raise _encoding_problem()
        if len(data_sheets) > 1:
            raise _structure_problem(
                "檔案只能有一個工作表（範本的隱藏頁除外），請刪除其他工作表後再上傳"
            )
        field_keys: list[str] | None = None
        template = next((ws for ws in sheets if ws.title == TEMPLATE_SHEET), None)
        if template is not None:
            first = next(template.iter_rows(max_row=1, values_only=True), ())
            field_keys = _trim([cell_text(v) for v in first[:MAX_COLUMNS]])
        rows: list[list[str]] = []
        numeric: list[tuple[int, ...]] = []
        count = 0
        for values in data_sheets[0].iter_rows(values_only=True):
            cells = _trim([cell_text(v) for v in values])
            if cells:
                count += 1
            _check_row(cells, count, max_rows)
            rows.append(cells)
            numeric.append(
                tuple(
                    i
                    for i, v in enumerate(values[: len(cells)])
                    if isinstance(v, int | float) and not isinstance(v, bool)
                )
            )
    finally:
        wb.close()
    rows = _finish(rows)
    return Table(rows, "xlsx", field_keys, numeric[: len(rows)])


def _read_xlsx(data: bytes, max_rows: int | None) -> Table:
    try:
        return _xlsx_rows(data, max_rows)
    except Problem:
        raise
    except Exception:  # 壞掉或不是 XLSX 的檔案：openpyxl 依損壞的位置拋出各種例外
        raise _encoding_problem() from None


def suffix_of(file_name: str) -> str:
    """小寫、含點的副檔名（沒有時為空字串）。"""
    return "." + file_name.rsplit(".", 1)[-1].casefold() if "." in file_name else ""


def formats_label(extensions: tuple[str, ...]) -> str:
    """接受格式的白話（例如「CSV、Excel（.xlsx） 或 文字檔（.txt）」），匯入精靈與錯誤訊息共用。"""
    names = [EXTENSIONS[e] for e in extensions]
    return names[0] if len(names) == 1 else "、".join(names[:-1]) + " 或 " + names[-1]


def _unsupported(extensions: tuple[str, ...]) -> Problem:
    return Problem(
        422,
        "file_encoding",
        f"只接受 {formats_label(extensions)}。請在 Excel 以「另存新檔」選擇「CSV UTF-8」或 XLSX",
    )


def read_table(
    data: bytes,
    file_name: str,
    *,
    max_rows: int | None = None,
    extensions: tuple[str, ...] = DEFAULT_EXTENSIONS,
) -> Table:
    """讀出檔案的所有列。`max_rows` 是非空白列數的上限（含表頭前的說明列），超過時 422
    `payload_invalid`；`extensions` 是接受的副檔名（匯入種類宣告的）。"""
    if len(data) > MAX_FILE_BYTES:
        raise Problem(413, "file_too_large", "檔案太大，單一檔案最多 20 MB")
    suffix = suffix_of(file_name)
    if suffix not in extensions or suffix not in EXTENSIONS:
        raise _unsupported(extensions)
    if suffix == ".xlsx":
        return _read_xlsx(data, max_rows)
    return _read_csv(data, max_rows, text_file=suffix == ".txt")
