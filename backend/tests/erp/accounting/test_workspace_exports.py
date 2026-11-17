"""記帳士的匯出檔：傳票明細 CSV、科目餘額表 Excel（Task 20）。"""

import csv
import io
from urllib.parse import unquote

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import Engine

from tests.erp.accounting.closing_helpers import setup_books
from tests.erp.accounting.helpers import ACC, VOUCHERS, AccUser
from tests.erp.helpers import add_member
from tests.prod_helpers import TAX_IDS, error

CSV = f"{ACC}/exports/vouchers.csv"
XLSX = f"{ACC}/exports/account-balances.xlsx"
HEADER = [
    "傳票日期",
    "傳票號碼",
    "傳票類別",
    "序號",
    "科目代碼",
    "科目名稱",
    "摘要",
    "借方金額",
    "貸方金額",
    "往來對象統一編號",
    "往來對象名稱",
    "發票號碼",
]


def _books(owner: AccUser) -> str:
    """一張賒購傳票（供應商有統一編號、明細有發票號碼，摘要像公式且有 cp950 沒有的字）。"""
    setup_books(owner)
    supplier = owner.supplier("𠀋好供應商", tax_id=TAX_IDS[2])
    body = owner.voucher_body(
        "2026-11-05",
        [("cash", 12345, 0), ("ap", 0, 12345, supplier)],
        summary='=HYPERLINK("x") 進貨',
    )
    body["lines"][1]["invoice_no"] = "AB12345678"
    voucher_id = owner.create_doc(VOUCHERS, body)
    assert owner.post(f"{VOUCHERS}/{voucher_id}/post", {}).status_code == 200
    return supplier


def _rows(content: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(content)))


def test_voucher_csv_columns_and_encodings(acc_owner: AccUser):
    _books(acc_owner)
    res = acc_owner.get(f"{CSV}?from=2026-11-01&to=2026-11-30")
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith("text/csv")
    assert "attachment" in res.headers["content-disposition"]
    assert res.content.startswith(b"\xef\xbb\xbf")
    rows = _rows(res.content.decode("utf-8-sig"))
    assert rows[0] == HEADER and len(rows[0]) == 12
    [debit, credit] = rows[1:]
    assert debit[0] == "2026-11-05" and debit[1].startswith("JV-202611-")
    assert debit[3] == "1" and (debit[7], debit[8]) == ("12345", "0")
    assert (credit[7], credit[8]) == ("0", "12345")
    # 文字格防公式注入；金額沒有千分位
    assert debit[6].startswith("'=HYPERLINK")
    assert credit[9:] == [TAX_IDS[2], "𠀋好供應商", "AB12345678"]
    assert "12,345" not in res.content.decode("utf-8-sig")

    res = acc_owner.get(f"{CSV}?from=2026-11-01&to=2026-11-30&encoding=cp950")
    assert res.status_code == 200, res.text
    content = res.content.decode("cp950")
    rows = _rows(content)
    assert rows[0] == HEADER
    assert rows[2][10] == "？好供應商"
    assert res.headers["x-encoding-replaced"] == "1"
    # 畫面照登的說明（百分比編碼的 UTF-8）
    assert unquote(res.headers["x-encoding-notice"]) == (
        "有 1 個字 Big5 沒有，檔案裡已換成「？」；需要完整文字請下載 UTF-8 版（傳票明細 CSV）。"
    )
    # UTF-8 版、或 Big5 沒有換字時都沒有說明
    assert "x-encoding-notice" not in acc_owner.get(f"{CSV}?from=2026-11-01&to=2026-11-30").headers
    clean = acc_owner.get(f"{CSV}?from=2026-12-01&to=2026-12-31&encoding=cp950")
    assert clean.headers["x-encoding-replaced"] == "0"
    assert "x-encoding-notice" not in clean.headers
    # 期間外沒有資料；查詢條件不對 422
    empty = acc_owner.get(f"{CSV}?from=2026-12-01&to=2026-12-31")
    assert _rows(empty.content.decode("utf-8-sig")) == [HEADER]
    for query in (
        "from=2026-11-30&to=2026-11-01",
        "from=2026-11-01",
        "from=2026-11-01&to=2026-11-30&encoding=big5",
    ):
        assert error(acc_owner.get(f"{CSV}?{query}")) == (422, "query_invalid")


def test_account_balances_xlsx(acc_owner: AccUser, erp_app: TestClient, prod_engine: Engine):
    company = setup_books(acc_owner)
    acc_owner.post_voucher("2026-11-05", [("cash", 1000, 0), ("sales_revenue", 0, 1000)])
    acc_owner.post_voucher("2026-12-05", [("cash", 300, 0), ("sales_revenue", 0, 300)])
    res = acc_owner.get(f"{XLSX}?period_from=202612&period_to=202612")
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    sheet = load_workbook(io.BytesIO(res.content)).active
    assert sheet is not None
    values = [list(r) for r in sheet.iter_rows(values_only=True)]
    header_at = next(
        i for i, r in enumerate(values) if r[:5] == ["科目", "期初", "借方", "貸方", "期末"]
    )
    body = values[header_at + 1 :]
    cash_code = acc_owner.role_account("cash")["code"]
    [cash] = [r for r in body if isinstance(r[0], str) and r[0].startswith(f"{cash_code} ")]
    assert cash[1:5] == [1000, 300, 0, 1300]
    assert body[-1][0] == "合計" and body[-1][2] == body[-1][3] == 300
    assert error(acc_owner.get(f"{XLSX}?period_from=202612&period_to=202611")) == (
        422,
        "query_invalid",
    )
    clerk = AccUser(erp_app.app, prod_engine, "wh@example.com")
    add_member(prod_engine, clerk, company, "warehouse")
    assert error(clerk.get(f"{XLSX}?period_from=202612&period_to=202612")) == (
        403,
        "permission_denied",
    )
    assert error(clerk.get(f"{CSV}?from=2026-11-01&to=2026-11-30")) == (403, "permission_denied")
