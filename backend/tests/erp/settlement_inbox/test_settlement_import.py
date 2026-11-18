"""撥款報表進件（Task 14）：上傳 → 預檢 → 確認，寫入子專案 3 的撥款資料。"""

from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine

from tests.erp.channels import fixture_builder as orders_fb
from tests.erp.helpers import add_member
from tests.erp.settlement_inbox import fixture_builder as fb
from tests.erp.settlement_inbox.helpers import PayUser, xlsx
from tests.prod_helpers import TAX_IDS, error

PAYOUTS = "/api/v1/accounting/payouts"


def _fixture(kind: str) -> tuple[bytes, str]:
    path = fb.report_path(kind)
    return path.read_bytes(), path.name


def _count(user: PayUser) -> int:
    [row] = user.rows(
        "SELECT count(*) AS n FROM acc_payout_statement WHERE company_id = :c", c=user.company_id
    )
    return int(row["n"])


def _upload(user: PayUser, data: bytes, name: str, **kw: Any) -> str:
    out = user.ok(user.upload_settlement(data, name, **kw))
    return str(out["batch_id"])


def _confirm(user: PayUser, batch_id: str) -> Any:
    return user.ok(user.confirm_import(batch_id))


def test_preview_then_commit_into_sp3(pay_owner: PayUser):
    pay_owner.ready_channels()
    account = pay_owner.channel_account("shopee", "蝦皮測試店")
    data, name = _fixture("shopee_income")
    out = pay_owner.ok(pay_owner.upload_settlement(data, name))
    assert out["import_kind"] == "payout_shopee_income"
    assert out["label"] == "蝦皮我的進帳報表"
    assert out["channel_account_id"] == account
    batch_id = out["batch_id"]

    summary = pay_owner.settlement_summary(batch_id)
    expected = fb.expected_of("shopee_income")
    total = sum(s["net_amount"] for s in expected)
    assert summary["headline"] == (
        f"這是蝦皮我的進帳報表：撥款 2 次、共 38 筆訂單，淨額合計 {total:,} 元"
    )
    assert summary["channel_account"] == {"id": account, "display_name": "蝦皮測試店"}
    assert [s["status"] for s in summary["statements"]] == ["new", "new"]
    assert [s["payout_date"] for s in summary["statements"]] == ["2026-11-15", "2026-11-22"]
    assert [s["lines"] for s in summary["statements"]] == [20, 18]
    assert all(s["key_from_file"] for s in summary["statements"])
    assert summary["statements"][0]["key_note"] == (
        "這份報表沒有撥款編號，系統用檔案內容與撥款日辨認，同一份檔案重傳不會重複"
    )
    assert summary["other_fee_columns"] == [] and summary["results"] == []
    assert _count(pay_owner) == 0

    _confirm(pay_owner, batch_id)
    assert _count(pay_owner) == 2
    [imported] = pay_owner.rows(
        "SELECT results FROM settlement_import WHERE batch_id = :b", b=batch_id
    )
    assert [r["status"] for r in imported["results"]] == ["created", "created"]
    after = pay_owner.settlement_summary(batch_id)
    assert after["results"] == imported["results"]
    assert {s["status"] for s in after["statements"]} == {None}

    # 子專案 3 的撥款頁看得到這兩份「還沒入帳」（待比對）的撥款
    items = pay_owner.ok(pay_owner.get(PAYOUTS))["items"]
    assert sorted(i["payout_date"] for i in items) == ["2026-11-15", "2026-11-22"]
    assert {i["status"] for i in items} == {"unconfirmed"}
    assert {i["channel_account_id"] for i in items} == {account}


def _set_cell(table: list[list[str]], row: int, column: str, value: str) -> list[list[str]]:
    out = [list(r) for r in table]
    out[row][out[0].index(column)] = value
    return out


def test_reimport_unchanged_and_new_version(pay_owner: PayUser):
    pay_owner.ready_channels()
    pay_owner.channel_account("pchome_24h", "PChome 測試店")
    data, name = _fixture("pchome_24h_settlement")
    first = _upload(pay_owner, data, name)
    assert [s["status"] for s in pay_owner.settlement_summary(first)["statements"]] == [
        "new",
        "new",
    ]
    _confirm(pay_owner, first)

    again = _upload(pay_owner, data, name)
    summary = pay_owner.settlement_summary(again)
    assert [s["status"] for s in summary["statements"]] == ["unchanged", "unchanged"]
    assert [s["key_from_file"] for s in summary["statements"]] == [False, False]
    assert summary["previous_upload"] is not None

    # 改第 2 列（S2611-01）的淨額 → 這份是新版本，另一份未變更
    table = _set_cell(fb.report_table("pchome_24h_settlement"), 1, "實付金額", "1300")
    changed = _upload(pay_owner, xlsx(table), "pchome_24h_settlement_v2.xlsx")
    summary = pay_owner.settlement_summary(changed)
    assert [s["status"] for s in summary["statements"]] == ["new_version", "unchanged"]
    _confirm(pay_owner, changed)
    results = pay_owner.settlement_summary(changed)["results"]
    assert [r["status"] for r in results] == ["new_version", "unchanged"]

    versions = pay_owner.rows(
        "SELECT id, version, supersedes_id FROM acc_payout_statement "
        "WHERE company_id = :c AND statement_key = 'S2611-01' ORDER BY version",
        c=pay_owner.company_id,
    )
    assert [v["version"] for v in versions] == [1, 2]
    assert versions[1]["supersedes_id"] == versions[0]["id"]
    assert str(versions[1]["id"]) == results[0]["statement_id"]


def test_mismatch_flagged_but_importable(pay_owner: PayUser):
    pay_owner.ready_channels()
    pay_owner.channel_account("shopee", "蝦皮測試店")
    table = fb.report_table("shopee_income")
    net = int(table[2][table[0].index("淨額")])
    table = _set_cell(table, 2, "淨額", str(net + 1))  # 檔案第 3 列
    # 多一欄平台新增的費用
    table = [[*r, "活動費" if i == 0 else ("30" if i == 1 else "0")] for i, r in enumerate(table)]
    batch_id = _upload(pay_owner, xlsx(table), "shopee_income_mismatch.xlsx")

    batch = pay_owner.batch(batch_id)
    flagged = {r["row_no"]: r for r in batch["rows"]}
    assert flagged[3]["level"] == "warning" and flagged[3]["code"] == "net_mismatch"
    assert "差 1 元" in flagged[3]["message"]
    # 第 2 列多了 30 元的「活動費」（other），扣掉後與淨額也不同
    assert flagged[2]["code"] == "net_mismatch"
    assert batch["summary"]["error"] == 0
    assert batch["notices"] == ["平台報表多了一欄『活動費』，已先歸到『其他費用』，請確認"]

    summary = pay_owner.settlement_summary(batch_id)
    assert summary["statements"][0]["mismatched_lines"] == [2, 3]
    assert summary["other_fee_columns"] == ["活動費"]

    _confirm(pay_owner, batch_id)
    results = pay_owner.settlement_summary(batch_id)["results"]
    assert results[0]["mismatched_lines"] == [2, 3]
    [line] = pay_owner.rows(
        "SELECT fees, detail FROM acc_payout_line WHERE company_id = :c AND line_seq = 2",
        c=pay_owner.company_id,
    )
    assert {"fee_kind": "other", "amount": 30, "tax_included": True} in line["fees"]
    assert line["detail"] == {"欄位": "活動費"}


def test_error_row_must_be_skipped(pay_owner: PayUser):
    pay_owner.ready_channels()
    pay_owner.channel_account("momo_supplier", "momo 供應商")
    table = _set_cell(fb.report_table("momo_supplier_settlement"), 2, "貨款金額", "1180.5")
    batch_id = _upload(pay_owner, xlsx(table), "momo_supplier_bad.xlsx")
    row = next(r for r in pay_owner.batch(batch_id)["rows"] if r["row_no"] == 3)
    assert (row["level"], row["code"]) == ("error", "amount_not_integer")
    assert error(pay_owner.confirm_import(batch_id)) == (409, "import_unresolved")
    pay_owner.ok(
        pay_owner.post(f"/api/v1/imports/batches/{batch_id}/skip", {"rows": [3], "skip": True})
    )
    assert pay_owner.settlement_summary(batch_id)["statements"][0]["lines"] == 4
    _confirm(pay_owner, batch_id)
    [stmt] = pay_owner.rows(
        "SELECT net_amount FROM acc_payout_statement WHERE company_id = :c", c=pay_owner.company_id
    )
    assert stmt["net_amount"] == sum(
        g - lo - m for i, (_o, g, lo, m) in enumerate(fb._SUPPLIER_DATA) if i != 1
    )


def test_h101_monthly_settlement_import(pay_owner: PayUser):
    pay_owner.ready_channels()
    pay_owner.channel_account("momo_store", "momo 測試商店")
    data, name = _fixture("momo_store_h101")
    batch_id = _upload(pay_owner, data, name)
    summary = pay_owner.settlement_summary(batch_id)
    assert summary["headline"].startswith("這是mo店+ H101 對帳明細表：月結對帳單 1 份、共 5 筆訂單")
    _confirm(pay_owner, batch_id)
    [stmt] = pay_owner.rows(
        "SELECT kind, invoice_split FROM acc_payout_statement WHERE company_id = :c",
        c=pay_owner.company_id,
    )
    assert stmt["kind"] == "monthly_settlement"
    assert [s["issue_via"] for s in stmt["invoice_split"]] == [
        "system",
        "platform_value_center",
        "system",
    ]


def test_permission_and_cross_company(pay_owner: PayUser, erp_app: TestClient, prod_engine: Engine):
    pay_owner.ready_channels()
    pay_owner.channel_account("shopee", "蝦皮測試店")
    data, name = _fixture("shopee_income")

    # 業務沒有 recon:write
    sales = PayUser(erp_app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, pay_owner.company_id, "sales")
    assert error(sales.upload_settlement(data, name)) == (403, "permission_denied")

    # 另一家公司的通路帳號：404 record_missing（不透露是否存在）
    other = PayUser(erp_app.app, prod_engine, "other@example.com")
    other.ready_channels(tax_id=TAX_IDS[1])
    foreign = other.channel_account("shopee", "別家的蝦皮")
    res = pay_owner.upload_settlement(data, name, channel_account_id=foreign)
    assert error(res) == (404, "record_missing")
    # 另一家公司的批次摘要也是 404
    batch_id = _upload(pay_owner, data, name)
    assert error(other.get(f"/api/v1/settlement-inbox/imports/{batch_id}/summary")) == (
        404,
        "import_batch_missing",
    )

    # 訂單報表 → 409 file_is_orders；撥款報表傳到通路的上傳 → 409 file_is_settlement
    orders = orders_fb.FIXTURES / "shopee_orders.xlsx"
    res = pay_owner.upload_settlement(orders.read_bytes(), orders.name)
    assert error(res) == (409, "file_is_orders")
    assert res.json()["error"]["message"] == "這是訂單報表，請到『通路』頁上傳"
    assert error(pay_owner.upload_report(data, name)) == (409, "file_is_settlement")
    # 選了不是撥款報表的種類 → 422
    res = pay_owner.upload_settlement(data, name, import_kind="channel_orders_shopee")
    assert error(res) == (422, "payload_invalid")
