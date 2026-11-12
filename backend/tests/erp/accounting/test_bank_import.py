"""銀行對帳單匯入（Task 15）：欄位設定沿用、餘額連續與整數、重疊與重複的檔案、帳戶判斷、
文字檔與匯入種類的副檔名。"""

import base64
from typing import Any

import pytest
from sqlalchemy import Engine, text

from tests.erp.accounting.closing_helpers import pin_clock
from tests.erp.accounting.helpers import BANK_STATEMENTS, AccUser
from tests.prod_helpers import error

KIND = "bank_statement"
BANK_HEADER = ["交易日期", "摘要", "支出金額", "存入金額", "餘額", "備註"]


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_clock(monkeypatch)


def _big5(rows: list[list[Any]]) -> bytes:
    """網銀匯出的 Big5 CSV：前兩列是帳號與期間說明，第三列才是表頭。"""
    lines = [
        ["帳號：012-1234-5678-9012"],
        ["查詢期間：2026/11/01~2026/11/30"],
        BANK_HEADER,
        *[[str(c) for c in r] for r in rows],
    ]
    return "\r\n".join(",".join(cells) for cells in lines).encode("cp950")


def _problems(batch: dict[str, Any]) -> dict[int, dict[str, Any]]:
    return {r["row_no"]: r for r in batch["rows"]}


def test_first_upload_mapping_then_reuse(acc_owner: AccUser):
    owner = acc_owner
    owner.books()
    owner.bank_account()
    first = owner.upload_import(
        KIND,
        _big5(
            [
                ["2026/11/02", "存款", "", "5000", "105000", ""],
                ["2026/11/03", "提款", "1000", "", "104000", ""],
            ]
        ),
        {},
        file_name="11月.csv",
    )
    batch = owner.import_batch(first)
    assert batch["status"] == "needs_mapping" and batch["encoding"] == "cp950"
    assert batch["header_row"] == 2 and batch["unmapped_required"] == ["date"]
    columns = {"date": 0, "summary": 1, "withdrawal": 2, "deposit": 3, "balance": 4, "memo": 5}
    res = owner.import_verb(first, "mapping", {"header_row": 2, "columns": columns})
    assert res.status_code == 200, res.text
    batch = owner.import_batch(first)
    assert batch["status"] == "checked"
    assert batch["summary"] == {"ok": 2, "warning": 0, "error": 0, "existing": 0}
    assert "這份對帳單會匯入「台北富邦活存」" in batch["notices"]
    assert owner.import_verb(first, "confirm").status_code == 200
    statement = owner.import_batch(first)["result"]["statement_id"]

    # 同樣表頭的第二份檔案：直接辨識
    second = owner.upload_import(
        KIND, _big5([["2026/11/05", "存款", "", "300", "104300", ""]]), {}, file_name="11月-2.csv"
    )
    batch = owner.import_batch(second)
    assert batch["status"] == "checked" and batch["mapping"] == columns
    assert owner.import_verb(second, "confirm").status_code == 200

    out = owner.statement(statement)
    head = out["statement"]
    assert (head["period_from"], head["period_to"]) == ("2026-11-02", "2026-11-03")
    assert (head["opening_balance"], head["closing_balance"]) == (100000, 104000)
    assert head["line_count"] == 2 and head["unmatched_count"] == 2
    assert head["bank_account_name"] == "台北富邦活存"
    assert [c["key"] for c in out["columns"]] == [
        "txn_date",
        "summary",
        "memo",
        "counterparty_account",
        "deposit",
        "withdrawal",
        "balance",
        "status_label",
    ]
    lines = out["lines"]
    assert [(line["txn_date"], line["amount"], line["balance"]) for line in lines] == [
        ("2026-11-02", 5000, 105000),
        ("2026-11-03", -1000, 104000),
    ]
    assert lines[1]["cells"]["withdrawal"] == 1000 and lines[1]["cells"]["deposit"] is None
    assert lines[0]["status"] == "unmatched" and lines[0]["status_label"] == "還沒對上"
    listed = owner.ok(owner.get(BANK_STATEMENTS))["items"]
    assert [s["id"] for s in listed][1] == statement and len(listed) == 2


def test_balance_continuity_and_integer(acc_owner: AccUser):
    owner = acc_owner
    owner.books()
    owner.bank_account()
    rows = [
        ["2026-11-01", "存入", "", "1000", "101000"],
        ["2026-11-02", "提款", "200", "", "100800"],
        # 少了 11/03 存入 500：這一列的餘額接不上
        ["2026-11-04", "存入", "", "300", "101600"],
        ["2026-11-05", "外幣", "12.5", "", "101587.5"],
    ]
    batch_id = owner.upload_import(KIND, owner.statement_csv(rows), {})
    batch = owner.import_batch(batch_id)
    assert batch["summary"] == {"ok": 2, "warning": 1, "error": 1, "existing": 0}
    found = _problems(batch)
    gap = found[4]
    assert (gap["level"], gap["code"]) == ("warning", "balance_gap")
    assert (gap["params"]["row_no"], gap["params"]["expected"], gap["params"]["actual"]) == (
        4,
        101100,
        101600,
    )
    assert gap["message"] == (
        "餘額接不上前一列（應為 101,100，檔案是 101,600），這裡可能少了交易，請確認匯出期間"
    )
    bad = found[5]
    assert (bad["level"], bad["code"]) == ("error", "amount_not_integer")
    assert bad["message"] == "這份對帳單有小數金額，外幣帳戶第一版不支援"
    assert error(owner.import_verb(batch_id, "confirm")) == (409, "import_unresolved")
    # 略過小數那一列就能匯入（有警告的列照樣匯入）
    assert owner.import_verb(batch_id, "skip", {"rows": [5], "skip": True}).status_code == 200
    assert owner.import_verb(batch_id, "confirm").status_code == 200


def test_amount_columns_required(acc_owner: AccUser):
    owner = acc_owner
    owner.books()
    owner.bank_account()
    data = owner.statement_csv([["2026-11-01", "存入", "1000"]], header=["交易日", "摘要", "收支"])
    batch = owner.import_batch(owner.upload_import(KIND, data, {}))
    [row] = batch["rows"]
    assert row["code"] == "amount_column_missing"
    assert row["message"] == ("沒有指定金額欄：請指定「存入」和「支出」兩欄，或單一的「金額」欄")
    # 單一的「金額」欄：負數是支出
    data = owner.statement_csv(
        [["2026-11-01", "存入", "1000", "1000"], ["2026-11-02", "提款", "-300", "700"]],
        header=["交易日", "摘要", "金額", "餘額"],
    )
    batch_id = owner.upload_import(KIND, data, {})
    assert owner.import_verb(batch_id, "confirm").status_code == 200
    statement = owner.import_batch(batch_id)["result"]["statement_id"]
    lines = owner.statement(statement)["lines"]
    assert [line["amount"] for line in lines] == [1000, -300]


def test_overlap_and_duplicate_file(acc_owner: AccUser):
    owner = acc_owner
    owner.books()
    bank = owner.bank_account()
    first_rows = [
        ["2026-11-01", "存入", "", "1000", "101000"],
        ["2026-11-02", "提款", "200", "", "100800"],
        ["2026-11-03", "存入", "", "500", "101300"],
        # 同日同額的兩筆（餘額不同）都保留
        ["2026-11-04", "轉帳", "100", "", "101200"],
        ["2026-11-04", "轉帳", "100", "", "101100"],
    ]
    first = owner.import_statement(first_rows)
    assert owner.statement(first)["statement"]["line_count"] == 5
    second_rows = [
        *first_rows[2:],
        ["2026-11-06", "存入", "", "900", "102000"],
        ["2026-11-07", "提款", "1000", "", "101000"],
    ]
    batch_id = owner.upload_import(KIND, owner.statement_csv(second_rows), {})
    batch = owner.import_batch(batch_id)
    assert batch["summary"] == {"ok": 2, "warning": 0, "error": 0, "existing": 3}
    assert [r["row_no"] for r in batch["rows"] if r["level"] == "existing"] == [2, 3, 4]
    assert "有 3 筆交易之前已經匯入過，這次不會重複匯入" in batch["notices"]
    assert owner.import_verb(batch_id, "confirm").status_code == 200
    second = owner.import_batch(batch_id)["result"]["statement_id"]
    out = owner.statement(second)
    assert [line["txn_date"] for line in out["lines"]] == ["2026-11-06", "2026-11-07"]
    # 對帳單涵蓋整份檔案（含已匯入過的列）：期初是檔案第一列之前的餘額
    head = out["statement"]
    assert (head["period_from"], head["opening_balance"], head["closing_balance"]) == (
        "2026-11-03",
        100800,
        101000,
    )
    # 同一份檔案再匯入一次：每一列都是 existing，確認時 409
    again = owner.upload_import(KIND, owner.statement_csv(first_rows), {"bank_account_id": bank})
    assert owner.import_batch(again)["summary"]["existing"] == 5
    assert error(owner.import_verb(again, "confirm")) == (409, "statement_duplicate")
    # 下一份檔案接不上上次匯入的最後餘額
    gap_id = owner.upload_import(
        KIND, owner.statement_csv([["2026-11-10", "存入", "", "100", "200000"]]), {}
    )
    [row] = owner.import_batch(gap_id)["rows"]
    assert (row["level"], row["code"]) == ("warning", "balance_not_continuous")
    assert row["message"] == (
        "第一筆的餘額接不上上次匯入的最後餘額（上次是 101,000，這次推算是 199,900），"
        "中間可能漏了一段，請確認匯出期間"
    )


def test_bank_account_detection(acc_owner: AccUser, prod_engine: Engine):
    owner = acc_owner
    owner.books()
    first = owner.bank_account()
    second = owner.bank_account("808", "9876-543-210", display_name="玉山活存")
    header = ["交易日", "摘要", "支出", "存入", "餘額", "帳號"]
    rows = [["2026-11-01", "存入", "", "1000", "1000", "808-9876543210"]]
    # 兩個帳戶、沒選也沒有帳號欄：看不出來
    unknown = owner.upload_import(KIND, owner.statement_csv([r[:5] for r in rows]), {})
    [row] = owner.import_batch(unknown)["rows"]
    assert row["code"] == "bank_account_unknown"
    assert row["message"].startswith("看不出這份對帳單是哪個帳戶的")
    # 帳號欄只留數字後完全相等：第二個帳戶（帳號前面的銀行代碼不算，所以這裡不相等）
    data = owner.statement_csv(rows, header=header)
    batch = owner.import_batch(owner.upload_import(KIND, data, {}))
    assert batch["rows"][0]["code"] == "bank_account_unknown"
    data = owner.statement_csv([[*rows[0][:5], "9876-543-210"]], header=header)
    batch_id = owner.upload_import(KIND, data, {})
    assert owner.import_batch(batch_id)["summary"]["ok"] == 1
    assert owner.import_verb(batch_id, "confirm").status_code == 200
    statement = owner.import_batch(batch_id)["result"]["statement_id"]
    assert owner.statement(statement)["statement"]["bank_account_id"] == second
    # 選了第一個帳戶，檔案的帳號卻是第二個：每一列 error，不會匯進選的帳戶
    other = owner.statement_csv(
        [["2026-11-02", "存入", "", "5", "1005", "9876543210"]], header=header
    )
    batch = owner.import_batch(owner.upload_import(KIND, other, {"bank_account_id": first}))
    assert batch["rows"][0]["code"] == "bank_account_mismatch"
    assert "台北富邦活存" in batch["rows"][0]["message"]
    with prod_engine.connect() as conn:
        count = conn.execute(
            text("SELECT count(*) FROM acc_bank_line WHERE bank_account_id = :b"), {"b": first}
        ).scalar_one()
    assert count == 0


def test_txt_file_and_kind_info(acc_owner: AccUser, prod_engine: Engine):
    owner = acc_owner
    owner.books()
    owner.bank_account()
    info = owner.ok(owner.get(f"/api/v1/imports/{KIND}/info"))
    assert info["extensions"] == [".csv", ".xlsx", ".txt"]
    assert info["formats_label"] == "CSV、Excel（.xlsx） 或 文字檔（.txt）"
    store = owner.ok(owner.get("/api/v1/imports/inventory_count/info"))
    assert store["extensions"] == [".csv", ".xlsx"]
    tsv = "交易日\t摘要\t支出\t存入\t餘額\n2026/11/01\t存入\t\t1,000\t1,000\n".encode("cp950")
    batch_id = owner.upload_import(KIND, tsv, {}, file_name="對帳單.TXT")
    batch = owner.import_batch(batch_id)
    assert batch["status"] == "checked" and batch["summary"]["ok"] == 1
    assert owner.import_verb(batch_id, "confirm").status_code == 200
    # 其他種類不接受 .txt
    body = {
        "file_name": "a.txt",
        "content_base64": base64.b64encode(tsv).decode(),
        "params": {"count_id": "x", "key_type": "code"},
    }
    res = owner.post("/api/v1/imports/inventory_count/upload", body)
    assert error(res) == (422, "file_encoding")
    assert "只接受 CSV 或 Excel（.xlsx）。" in res.json()["error"]["message"]
    # 銀行明細不能刪除
    with prod_engine.connect() as conn:
        with pytest.raises(Exception, match="銀行明細不能刪除"):
            conn.execute(text("DELETE FROM acc_bank_line"))


def test_guarded_problems_csv_round_trips(acc_owner: AccUser):
    """問題清單 CSV 把像公式的摘要加上 `'`；改好再上傳時去掉，已匯入的列仍認得出來。"""
    owner = acc_owner
    owner.books()
    owner.bank_account()
    rows = [["2026-11-05", "-ATM 轉出", "500", "", "99500"]]
    owner.import_statement(rows)
    bad = [*rows, ["2026-13-01", "存入", "", "100", "99600"]]
    batch_id = owner.upload_import(KIND, owner.statement_csv(bad), {})
    batch = owner.import_batch(batch_id)
    assert batch["summary"]["existing"] == 1 and batch["summary"]["error"] == 1
    res = owner.get(f"/api/v1/imports/batches/{batch_id}/problems")
    assert res.status_code == 200, res.text
    content = res.content.decode("utf-8-sig")
    assert "'-ATM 轉出" in content
    fixed = content.replace("2026-13-01", "2026-11-06").encode("utf-8-sig")
    again = owner.upload_import(KIND, fixed, {})
    batch = owner.import_batch(again)
    assert batch["summary"]["existing"] == 1 and batch["summary"]["ok"] == 1
    [existing] = [r for r in batch["rows"] if r["level"] == "existing"]
    assert existing["row_no"] == 2
