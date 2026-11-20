"""清單匯出（客戶、會員、訂單）的 CSV 回應（子專案 6 Task 20）。

回應標頭 `X-Export-Rows`（筆數）與含個資時的 `X-Export-Personal: 1` 給匯出稽核中介層
（`middleware/export_audit.py`）寫 `data.exported`。內容由各清單依目前的身分產生（業務、倉管看到
遮罩值，停止利用的單據買方欄位為空）。

一次最多 `LIST_EXPORT_MAX` 筆：呼叫端多取一筆（`LIST_EXPORT_MAX + 1`），超過時只寫前
`LIST_EXPORT_MAX` 筆，檔案最後加一列 `TRUNCATED_NOTE`，回應另帶 `X-Export-Truncated: 1`
（畫面可以提示；匯出稽核也記 `truncated`）。
"""

import csv
import io
from typing import Any
from urllib.parse import quote

from fastapi.responses import Response

from src.platform.fileimport.reader import csv_guard

# 清單匯出（客戶、會員、訂單）一次最多的筆數
LIST_EXPORT_MAX = 5000
ROWS_HEADER = "X-Export-Rows"
PERSONAL_HEADER = "X-Export-Personal"
TRUNCATED_HEADER = "X-Export-Truncated"


def truncated_note() -> str:
    return f"只匯出前 {LIST_EXPORT_MAX} 筆，還有資料沒有匯出"


def csv_response(
    filename: str, header: list[str], rows: list[list[Any]], *, personal: bool
) -> Response:
    """清單匯出的 CSV（UTF-8 BOM，防公式注入）；回應標頭告訴匯出稽核中介層筆數與是否含個資。"""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    truncated = len(rows) > LIST_EXPORT_MAX
    rows = rows[:LIST_EXPORT_MAX]
    for row in rows:
        writer.writerow(["" if v is None else csv_guard(str(v)) for v in row])
    if truncated:
        writer.writerow([truncated_note()])
    disposition = f"attachment; filename=\"export.csv\"; filename*=UTF-8''{quote(filename)}"
    headers = {
        "Content-Disposition": disposition,
        "Cache-Control": "no-store",
        ROWS_HEADER: str(len(rows)),
    }
    if personal:
        headers[PERSONAL_HEADER] = "1"
    if truncated:
        headers[TRUNCATED_HEADER] = "1"
    return Response(
        buf.getvalue().encode("utf-8-sig"), media_type="text/csv; charset=utf-8", headers=headers
    )
