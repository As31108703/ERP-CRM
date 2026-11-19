"""撥款報表進件（Task 14）：上傳 → 預檢 → 確認，寫入子專案 3 的撥款資料。"""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.core.problem import Problem
from src.modules.channels.adapters.base import FileKind
from src.modules.erp.accounting.recon import api as recon_api
from src.modules.settlement_inbox import kinds
from tests.erp.channels import fixture_builder as orders_fb
from tests.erp.channels.helpers import FakeAdapter, registered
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
    assert {(s["kind_label"], s["status_label"]) for s in summary["statements"]} == {
        ("撥款", "新的撥款")
    }
    assert {s["problem"] for s in summary["statements"]} == {None}
    assert [s["warnings"] for s in summary["statements"]] == [[], []]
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
    assert [{k: r[k] for k in imported["results"][0]} for r in after["results"]] == imported[
        "results"
    ]
    assert {(r["kind_label"], r["status_label"]) for r in after["results"]} == {("撥款", "已匯入")}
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
    # 多一欄平台新增的費用：第 2 列扣 30 元，淨額也少 30（正好補上殘差 → 歸到 other）
    first = int(table[1][table[0].index("淨額")])
    table = _set_cell(table, 1, "淨額", str(first - 30))
    table = [[*r, "活動費" if i == 0 else ("30" if i == 1 else "0")] for i, r in enumerate(table)]
    batch_id = _upload(pay_owner, xlsx(table), "shopee_income_mismatch.xlsx")

    batch = pay_owner.batch(batch_id)
    flagged = {r["row_no"]: r for r in batch["rows"]}
    assert flagged[3]["level"] == "warning" and flagged[3]["code"] == "net_mismatch"
    assert "差 1 元" in flagged[3]["message"]
    # 第 2 列的「活動費」歸到 other 後對得起來
    assert 2 not in flagged
    assert batch["summary"]["error"] == 0
    assert batch["notices"] == ["平台報表多了一欄『活動費』，已先歸到『其他費用』，請確認"]

    summary = pay_owner.settlement_summary(batch_id)
    assert summary["statements"][0]["mismatched_lines"] == [3]
    assert summary["other_fee_columns"] == ["活動費"]

    _confirm(pay_owner, batch_id)
    results = pay_owner.settlement_summary(batch_id)["results"]
    assert results[0]["mismatched_lines"] == [3]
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


def test_reupload_without_payout_id_unchanged(pay_owner: PayUser):
    """沒有撥款編號的報表：同一份檔案重傳是「未變更」，不提示重複。"""
    pay_owner.ready_channels()
    pay_owner.channel_account("shopee", "蝦皮測試店")
    data, name = _fixture("shopee_income")
    _confirm(pay_owner, _upload(pay_owner, data, name))
    again = _upload(pay_owner, data, name)
    summary = pay_owner.settlement_summary(again)
    assert [s["status"] for s in summary["statements"]] == ["unchanged", "unchanged"]
    assert [s["status_label"] for s in summary["statements"]] == ["已經匯入過，沒有變動"] * 2
    assert [s["warnings"] for s in summary["statements"]] == [[], []]
    assert pay_owner.batch(again)["rows"] == []
    _confirm(pay_owner, again)
    results = pay_owner.settlement_summary(again)["results"]
    assert [r["status"] for r in results] == ["unchanged", "unchanged"]
    assert _count(pay_owner) == 2


def test_possible_duplicate_from_overlapping_export(pay_owner: PayUser):
    """裁定 T14 I-2：另一份檔案（例如期間重疊的重新匯出）有同一個撥款日 → 提示可能重複。"""
    pay_owner.ready_channels()
    pay_owner.channel_account("shopee", "蝦皮測試店")
    table = fb.report_table("shopee_income")
    first_half = [table[0], *table[1:21]]  # 只有 2026-11-15
    _confirm(pay_owner, _upload(pay_owner, xlsx(first_half), "income_1115.xlsx"))

    batch_id = _upload(pay_owner, xlsx(table), "income_1101_1130.xlsx")
    rows = pay_owner.batch(batch_id)["rows"]
    [dup] = [r for r in rows if r["code"] == "possible_duplicate"]
    assert (dup["level"], dup["row_no"]) == ("warning", 2)
    assert "2026-11-15" in dup["message"] and "另一份檔案" in dup["message"]
    summary = pay_owner.settlement_summary(batch_id)
    first, second = summary["statements"]
    assert first["status"] == "new"  # 鍵不同（檔案不同），子專案 3 看來是新的
    assert first["warnings"] == [
        {
            "code": "possible_duplicate",
            "label": "這個撥款日已經從另一份檔案匯入過撥款資料，請確認不是同一次撥款",
        }
    ]
    assert second["warnings"] == []


def test_statement_too_large_blocked_at_precheck(
    pay_owner: PayUser, monkeypatch: pytest.MonkeyPatch
):
    """裁定 T14 I-3：超過子專案 3 一份撥款資料的上限，預檢就擋（上限取自 recon.api）。"""
    monkeypatch.setattr(recon_api, "LINES_MAX", 2)
    pay_owner.ready_channels()
    pay_owner.channel_account("pchome_24h", "PChome 測試店")
    data, name = _fixture("pchome_24h_settlement")
    batch_id = _upload(pay_owner, data, name)
    rows = pay_owner.batch(batch_id)["rows"]
    assert {(r["row_no"], r["level"], r["code"]) for r in rows} == {
        (n, "error", "statement_too_large") for n in range(2, 8)
    }
    assert "超過一份撥款資料最多 2 筆的上限" in rows[0]["message"]
    assert error(pay_owner.confirm_import(batch_id)) == (409, "import_unresolved")


def test_sp3_problem_shown_in_summary(pay_owner: PayUser):
    """子專案 3 拒絕的撥款資料（撥款編號太長）：摘要顯示它的問題，不是 status null 了事。"""
    pay_owner.ready_channels()
    pay_owner.channel_account("pchome_24h", "PChome 測試店")
    table = fb.report_table("pchome_24h_settlement")
    for n in (1, 2, 3):
        table = _set_cell(table, n, "結帳單號", "S" * 201)
    summary = pay_owner.settlement_summary(_upload(pay_owner, xlsx(table), "pchome_long.xlsx"))
    first, second = summary["statements"]
    assert first["status"] is None and first["status_label"] is None
    assert first["problem"]["code"] == "payload_invalid"
    assert "撥款編號" in first["problem"]["message"]
    assert second["problem"] is None and second["status"] == "new"


def test_failed_confirm_rolls_back_every_statement(
    pay_owner: PayUser, monkeypatch: pytest.MonkeyPatch
):
    """多份撥款中第 2 份寫入失敗：第 1 份一起回滾，批次維持未確認。"""
    pay_owner.ready_channels()
    pay_owner.channel_account("pchome_24h", "PChome 測試店")
    data, name = _fixture("pchome_24h_settlement")
    batch_id = _upload(pay_owner, data, name)
    real = kinds.ingest_payout_statement
    calls: list[str] = []

    def failing(ctx: Any, stmt: Any) -> Any:
        calls.append(stmt.statement_key)
        if len(calls) == 2:
            raise Problem(422, "payload_invalid", "第二份撥款資料寫入失敗")
        return real(ctx, stmt)

    monkeypatch.setattr(kinds, "ingest_payout_statement", failing)
    assert error(pay_owner.confirm_import(batch_id)) == (422, "payload_invalid")
    assert calls == ["S2611-01", "S2611-02"]
    assert _count(pay_owner) == 0
    assert pay_owner.rows("SELECT * FROM settlement_import") == []
    assert pay_owner.batch(batch_id)["status"] == "checked"

    monkeypatch.setattr(kinds, "ingest_payout_statement", real)
    _confirm(pay_owner, batch_id)
    assert _count(pay_owner) == 2


def test_summary_after_rows_purged(pay_owner: PayUser):
    """確認超過 7 天、框架清掉檔案明細後，摘要說明明細已清除（不是「沒有撥款資料」）。"""
    pay_owner.ready_channels()
    pay_owner.channel_account("pchome_24h", "PChome 測試店")
    data, name = _fixture("pchome_24h_settlement")
    batch_id = _upload(pay_owner, data, name)
    _confirm(pay_owner, batch_id)
    with pay_owner.engine.begin() as conn:
        conn.execute(text("DELETE FROM imp_row WHERE batch_id = :b"), {"b": batch_id})
    summary = pay_owner.settlement_summary(batch_id)
    assert summary["details_purged"] is True
    assert summary["details_purged_note"] == (
        "這份檔案的明細已經清除（確認超過 7 天），以下是確認時的結果。"
    )
    assert summary["headline"] == (
        "這是PChome 24h 廠商對帳報表：已匯入 2 份撥款資料。檔案的逐列明細已清除，"
        "撥款明細請到撥款頁查看"
    )
    assert summary["statements"] == [] and len(summary["results"]) == 2


class _LooseOrders(FakeAdapter):
    """測試用：任何有「訂單編號」欄的檔案都當成它的訂單報表（製造訂單＋撥款兩個候選）。"""

    def detect(self, header: Any, filename: str) -> Any:
        return self.file_kinds()[0] if "訂單編號" in {h.strip() for h in header} else None


def test_order_candidates_not_offered(pay_owner: PayUser):
    """裁定 T14 M-1：撥款上傳的候選只看撥款報表；訂單報表同時符合時不算模稜兩可。"""
    pay_owner.ready_channels()
    pay_owner.channel_account("shopee", "蝦皮測試店")
    fake = _LooseOrders(
        "website",
        ("file_orders",),
        file_kinds=[FileKind("orders", "website", "channel_orders_website", "假的訂單報表")],
    )
    data, name = _fixture("shopee_income")
    with registered(fake):
        out = pay_owner.ok(pay_owner.upload_settlement(data, name))
    assert out["import_kind"] == "payout_shopee_income"
