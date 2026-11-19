"""產生檔案匯入框架測試用的 `.xls`（Excel 97-2003）檔：`tests/fixtures/fileimport/sample.xls`。

專案只以 xlrd 讀 `.xls`，沒有寫 `.xls` 的套件；這支腳本只在要重新產生測試檔時執行一次
（xlwt 不是專案的相依套件）：

    cd backend && uv run --with xlwt python scripts/make_xls_fixture.py

內容與 `tests/launch/test_fileimport_launch.py` 的 `XLS_ROWS` 相同：
- 「說明」：範本的說明頁（有 `_fields` 時允許並略過）
- 「資料」：表頭與三列資料（文字、數字、日期儲存格）
- `_fields`（隱藏）：第一列是欄位鍵，A2 是範本種類 `test_bg@1`
"""

from datetime import date
from pathlib import Path

import xlwt  # type: ignore[import-not-found]

OUT = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "fileimport" / "sample.xls"


def main() -> None:
    wb = xlwt.Workbook(encoding="utf-8")
    help_sheet = wb.add_sheet("說明")
    help_sheet.write(0, 0, "每列一筆，數量填數字")
    data = wb.add_sheet("資料")
    date_style = xlwt.easyxf(num_format_str="YYYY-MM-DD")
    rows: list[list[object]] = [
        ["商品編號", "數量", "到貨日"],
        ["A1", 3, date(2026, 11, 4)],
        ["A2", 1.5, date(2026, 1, 31)],
        ["B3", 1200, None],
    ]
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            if value is None:
                continue
            if isinstance(value, date):
                data.write(r, c, value, date_style)
            else:
                data.write(r, c, value)
    fields = wb.add_sheet("_fields")
    for c, key in enumerate(["code", "qty", "due"]):
        fields.write(0, c, key)
    fields.write(1, 0, "test_bg@1")
    fields.visibility = 1
    OUT.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(OUT))


if __name__ == "__main__":
    main()
