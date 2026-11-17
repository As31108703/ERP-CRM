"""大平台進項發票匯入與核對（Task 18）：比對結果、連到進貨單、不是我們的、記為費用、平台手續費。"""

import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.modules.erp.accounting.vat import input_docs
from tests.erp.accounting.closing_helpers import month, step
from tests.erp.accounting.helpers import (
    ACC,
    EXPENSES,
    INPUT_DOCS,
    AccUser,
    channel_shipments,
    consume_all,
)
from tests.erp.helpers import CHANNELS, RECEIPTS
from tests.prod_helpers import CLOUD_MAIL, SITE, TAX_IDS, error

SELLER = "12345675"
OTHER = TAX_IDS[2]
SHOPEE_TAX_ID = "56801904"
CHECK = f"{ACC}/vat/input-import"
ROWS = f"{CHECK}/rows"
HEADER = ["賣方統一編號", "發票號碼", "發票日期", "未稅金額", "稅額"]
MISSING = "這張發票在財政部平台查不到，可能是對方作廢或還沒上傳"


@pytest.fixture
def erp_app(make_prod_client: Callable[..., TestClient], tmp_path: Path) -> TestClient:
    return make_prod_client(
        deployment="cloud", mail=CLOUD_MAIL, public_url=SITE, storage_dir=str(tmp_path)
    )


def _csv(rows: list[list[Any]]) -> bytes:
    lines = [HEADER, *[[str(c) for c in r] for r in rows]]
    return "\n".join(",".join(cells) for cells in lines).encode("utf-8-sig")


def _import(owner: AccUser, rows: list[list[Any]], period: str = "11512") -> dict[str, Any]:
    batch = owner.upload_import(
        "input_invoice", _csv(rows), {"vat_period": period}, file_name="進項.csv"
    )
    res = owner.import_verb(batch, "confirm")
    assert res.status_code == 200, res.text
    return owner.import_batch(batch)


def _check(owner: AccUser, period: str = "11512") -> dict[str, list[dict[str, Any]]]:
    data = owner.ok(owner.get(f"{CHECK}?vat_period={period}"))
    assert [s["key"] for s in data["sections"]] == [
        "not_in_books",
        "amount_mismatch",
        "missing_on_platform",
    ]
    assert all(s["label"] for s in data["sections"])
    return {s["key"]: s["rows"] for s in data["sections"]}


def _doc(owner: AccUser, no: str, net: int, tax: int, seller: str = SELLER) -> str:
    body = {
        "doc_no": no,
        "seller_tax_id": seller,
        "doc_date": "2026-11-10",
        "invoice_format": "e_invoice",
        "net": net,
        "tax": tax,
    }
    return owner.create_doc(INPUT_DOCS, body)


def test_match_mismatch_and_not_in_books(acc_owner: AccUser, prod_engine: Engine):
    owner = acc_owner
    owner.books()
    _doc(owner, "AB10000001", 1_000, 50)
    _doc(owner, "AB10000002", 2_000, 100)
    _doc(owner, "AB10000003", 3_000, 150)
    # 系統有、平台檔沒有的電子發票
    absent = _doc(owner, "AB10000009", 4_000, 200)
    # 匯入前不列「平台查不到」
    assert _check(owner)["missing_on_platform"] == []
    batch = _import(
        owner,
        [
            [SELLER, "AB10000001", "2026/11/10", 1_000, 50],
            [SELLER, "ab10000002", "2026-11-10", 2_000, 100],
            [SELLER, "AB10000003", "2026-11-10", 3_000, 151],
            [OTHER, "AB10000004", "115/11/12", 500, 25],
        ],
    )
    assert batch["status"] == "committed"
    assert batch["result"]["counts"] == {"matched": 2, "amount_mismatch": 1, "not_in_books": 1}
    assert batch["notices"] == ["這一期的大平台進項發票：相符 2 張、金額不同 1 張、帳上沒有 1 張"]
    with prod_engine.connect() as conn:
        stored = {
            r.invoice_no: r.status
            for r in conn.execute(text("SELECT invoice_no, status FROM acc_input_import_row"))
        }
    assert stored == {
        "AB10000001": "matched",
        "AB10000002": "matched",
        "AB10000003": "amount_mismatch",
        "AB10000004": "not_in_books",
    }
    check = _check(owner)
    [missing] = check["not_in_books"]
    assert (missing["invoice_no"], missing["status"], missing["status_label"]) == (
        "AB10000004",
        "not_in_books",
        "帳上沒有",
    )
    assert (missing["invoice_date"], missing["net"], missing["tax"]) == ("2026-11-12", 500, 25)
    # 沒有同賣方的進貨單：不給「這是進貨」
    assert [a["verb"] for a in missing["actions"]] == ["expense", "reject"]
    [mismatch] = check["amount_mismatch"]
    assert mismatch["invoice_no"] == "AB10000003"
    assert mismatch["explanation"] == (
        "帳上是未稅 3,000 元、稅額 150 元（手動登錄的進項憑證），"
        "財政部平台是未稅 3,000 元、稅額 151 元"
    )
    [gone] = check["missing_on_platform"]
    assert (gone["id"], gone["invoice_no"], gone["explanation"]) == (absent, "AB10000009", MISSING)
    assert gone["actions"] == []
    # 帳上改成相同的金額 → 即時變成相符
    doc = next(i for i in owner.input_docs()["items"] if i["cells"]["doc_no"] == "AB10000003")
    res = owner.patch(f"{INPUT_DOCS}/{doc['id']}", {"tax": 151}, record_version=doc["row_version"])
    assert res.status_code == 200, res.text
    assert _check(owner)["amount_mismatch"] == []
    # 第 3 步提醒對不上的張數
    vat = owner.ok(owner.get(f"{ACC}/vat-periods/11512"))
    vat_step = next(s for s in vat["steps"] if s["key"] == "input")
    assert {
        "text": "大平台進項發票有 1 張和帳上對不上",
        "link": "/erp/accounting/input-docs?vat_period=11512",
    } in vat_step["reasons"]
    # 再匯入同一張：更新資料，不重複
    _import(owner, [[OTHER, "AB10000004", "2026-11-12", 600, 30]])
    [again] = _check(owner)["not_in_books"]
    assert (again["id"], again["net"], again["tax"]) == (missing["id"], 600, 30)


def test_import_row_problems(acc_owner: AccUser, prod_engine: Engine):
    owner = acc_owner
    owner.books()
    rows = [
        [SELLER, "AB10000001", "2026-11-10", 1_000, 50],
        [SELLER, "AB10000001", "2026-11-10", 1_000, 50],
        ["12345678", "AB10000002", "2026-11-10", 1_000, 50],
        [SELLER, "A1", "2026-11-10", 1_000, 50],
        [SELLER, "AB10000003", "2026-11-10", "10.5", 50],
        [SELLER, "AB10000004", "2026-09-10", 1_000, 50],
    ]
    batch_id = owner.upload_import(
        "input_invoice", _csv(rows), {"vat_period": "11512"}, file_name="進項.csv"
    )
    batch = owner.import_batch(batch_id)
    problems = {r["row_no"]: (r["level"], r["code"], r["message"]) for r in batch["rows"]}
    # 列號從表頭算起
    assert problems[3][:2] == ("error", "duplicate_in_file")
    assert problems[4][:2] == ("error", "seller_invalid")
    assert problems[5][:2] == ("error", "invoice_no_invalid")
    assert problems[6] == (
        "error",
        "amount_invalid",
        "「未稅金額」要是 0 以上的整數元，看到的是「10.5」",
    )
    assert problems[7] == (
        "warning",
        "date_other_period",
        "發票日期 2026-09-10 不在這一期（115 年 11–12 月），請確認匯入時選的期別",
    )
    assert 2 not in problems
    assert all(message for _l, _c, message in problems.values())
    # 期別參數
    for params in (
        {},
        {"vat_period": "11511"},
        {"vat_period": "abc"},
        {"vat_period": "11512", "x": 1},
    ):
        res = owner.post(
            "/api/v1/imports/input_invoice/upload",
            {"file_name": "a.csv", "content_base64": "YQ==", "params": params},
        )
        assert error(res) == (422, "payload_invalid"), params


def _receipt(owner: AccUser, supplier: str, item: str, qty: str) -> str:
    body = {
        "supplier_id": supplier,
        "doc_date": "2026-11-05",
        "price_includes_tax": False,
        "lines": [{"item_id": item, "qty": qty, "unit_price_minor": 10000}],
    }
    receipt = owner.create_doc(RECEIPTS, body)
    assert owner.verb(RECEIPTS, receipt, "post").status_code == 200
    return receipt


def _missing(engine: Engine, company: str) -> list[str]:
    with Session(engine) as db:
        rows = input_docs.missing_supplier_invoices(db, uuid.UUID(company), "202611")
    return [r["receipt_id"] for r in rows]


def test_link_receipt_and_reject(acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings):
    owner = acc_owner
    company = owner.books()
    supplier = owner.supplier("供應商甲", tax_id=SELLER)
    item = owner.item("醬油")
    receipt = _receipt(owner, supplier, item, "10")
    consume_all(prod_engine, prod_settings)
    assert _missing(prod_engine, company) == [receipt]
    # 月結的「進項憑證」提醒：「去處理」直接開這個月所屬的營業稅期
    input_step = step(month(owner, "202611"), "input_docs")
    assert input_step["reasons"][0]["text"] == "11 月還有 1 張進貨單沒有供應商發票"
    assert input_step["fix"] == {
        "label": "去進項憑證",
        "to": "/erp/accounting/input-docs?vat_period=11512",
    }
    _import(
        owner,
        [
            [SELLER, "AB20000001", "2026-11-06", 1_000, 50],
            [OTHER, "AB20000002", "2026-11-07", 300, 15],
        ],
    )
    check = _check(owner)
    linkable = next(r for r in check["not_in_books"] if r["invoice_no"] == "AB20000001")
    receipt_no = owner.doc(RECEIPTS, receipt)["doc_no"]
    assert linkable["receipt_candidates"] == [
        {"id": receipt, "label": f"進貨單 {receipt_no}（2026-11-05，含稅 1,050 元）"}
    ]
    verbs = {a["verb"]: a for a in linkable["actions"]}
    assert list(verbs) == ["expense", "link_receipt", "reject"]
    assert verbs["link_receipt"]["label"] == "這是進貨"
    # 其他公司的進貨單、不存在的列
    assert error(owner.post(f"{ROWS}/{uuid.uuid4()}/link_receipt", {"receipt_id": receipt})) == (
        404,
        "record_missing",
    )
    res = owner.post(f"{ROWS}/{linkable['id']}/link_receipt", {"receipt_id": str(uuid.uuid4())})
    assert error(res) == (404, "record_missing")
    res = owner.post(f"{ROWS}/{linkable['id']}/link_receipt", {"receipt_id": receipt})
    assert res.status_code == 200, res.text
    # 建立憑證、進貨單從缺發票清單消失、進貨單補上發票號碼
    docs = {i["cells"]["doc_no"]: i for i in owner.input_docs()["items"]}
    doc = docs["AB20000001"]
    assert (doc["source_id"], doc["cells"]["net"], doc["cells"]["tax"]) == (receipt, 1_000, 50)
    assert _missing(prod_engine, company) == []
    assert owner.doc(RECEIPTS, receipt)["supplier_invoice_no"] == "AB20000001"
    # 補填事件入帳後還是同一張憑證
    consume_all(prod_engine, prod_settings)
    assert {i["cells"]["doc_no"]: i["id"] for i in owner.input_docs()["items"]} == {
        "AB20000001": doc["id"]
    }
    with prod_engine.connect() as conn:
        failed = conn.execute(text("SELECT count(*) FROM acc_posting_log WHERE status = 'failed'"))
        assert failed.scalar_one() == 0
    check = _check(owner)
    assert [r["invoice_no"] for r in check["not_in_books"]] == ["AB20000002"]
    # 已處理的列不能再處理
    again = owner.post(f"{ROWS}/{linkable['id']}/link_receipt", {"receipt_id": receipt})
    assert error(again) == (409, "import_row_handled")
    # 不是我們的：原因必填
    other = check["not_in_books"][0]
    assert other["receipt_candidates"] == []
    assert [a["verb"] for a in other["actions"]] == ["expense", "reject"]
    assert error(owner.post(f"{ROWS}/{other['id']}/reject", {"reason": "  "})) == (
        422,
        "reason_required",
    )
    assert error(owner.post(f"{ROWS}/{other['id']}/reject", {})) == (422, "payload_invalid")
    res = owner.post(f"{ROWS}/{other['id']}/reject", {"reason": "員工誤打統編"})
    assert res.status_code == 200, res.text
    assert _check(owner)["not_in_books"] == []
    assert error(owner.post(f"{ROWS}/{other['id']}/reject", {"reason": "再一次"})) == (
        409,
        "import_row_handled",
    )
    with prod_engine.connect() as conn:
        row = conn.execute(
            text("SELECT status, reject_reason FROM acc_input_import_row WHERE id = :i"),
            {"i": other["id"]},
        ).one()
    assert (row.status, row.reject_reason) == ("rejected", "員工誤打統編")


def test_expense_from_import_row(acc_owner: AccUser, prod_engine: Engine):
    """「記為費用」：預先填好的費用單帶 `import_row_id`，確認後連結、作廢後回到帳上沒有。"""
    owner = acc_owner
    owner.books()
    _import(owner, [[OTHER, "AB30000001", "2026-11-08", 1_000, 50]])
    [row] = _check(owner)["not_in_books"]
    [link] = [a for a in row["actions"] if a["verb"] == "expense"]
    url = urlsplit(link["to"])
    assert url.path == "/erp/money/expenses/new"
    query = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert query == {
        "import_row_id": row["id"],
        "date": "2026-11-08",
        "amount": "1050",
        "invoice_no": "AB30000001",
        "seller_tax_id": OTHER,
        "invoice_format": "e_invoice",
    }
    body = owner.expense_body(
        "ad_expense",
        1_050,
        doc_date="2026-11-08",
        evidence="invoice",
        invoice_format="e_invoice",
        invoice_no="AB30000001",
        seller_tax_id=OTHER,
        import_row_id=row["id"],
    )
    expense = owner.create_doc(EXPENSES, body)
    assert owner.verb(EXPENSES, expense, "post").status_code == 200
    assert _check(owner)["not_in_books"] == []
    with prod_engine.connect() as conn:
        status = conn.execute(text("SELECT status FROM acc_input_import_row")).scalar_one()
    assert status == "linked"
    # 已連結的列不能再開另一張費用
    second = owner.post(EXPENSES, body)
    assert error(second) == (409, "import_row_handled")
    res = owner.verb(EXPENSES, expense, "void", {"reason": "記錯了"})
    assert res.status_code == 200, res.text
    [back] = _check(owner)["not_in_books"]
    assert back["id"] == row["id"]
    # 匯入列已經不在（改申報週期去除重複的舊資料）：費用單作廢照常（Task 18 R1-m2）
    again = owner.create_doc(EXPENSES, body)
    assert owner.verb(EXPENSES, again, "post").status_code == 200
    with prod_engine.begin() as conn:
        conn.execute(text("DELETE FROM acc_input_import_row"))
    res = owner.verb(EXPENSES, again, "void", {"reason": "記錯了"})
    assert res.status_code == 200, res.text


def test_platform_invoice_without_payouts(
    erp_app: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    """平台的發票、這一期沒有撥款資料（例如刷卡儲值廣告費）：給「記為費用」並提醒（R1-m1）。"""
    from tests.erp.accounting.closing_helpers import setup_books

    owner = _owner_at(erp_app, prod_engine, monkeypatch)
    setup_books(owner)
    body = {"kind": "shopee", "display_name": "蝦皮", "external_shop_id": "SHOP-1"}
    owner.create_doc(CHANNELS, body)
    _import(owner, [[SHOPEE_TAX_ID, "AB40000009", "2026-11-20", 2_000, 100]])
    [row] = _check(owner)["not_in_books"]
    assert row["explanation"] == (
        PLATFORM_UNMATCHED_NOTE + "（這一期平台發票的稅額合計 100 元、撥款扣的手續費稅額 0 元）"
    )
    [expense] = [a for a in row["actions"] if a["verb"] == "expense"]
    assert expense["hint"] == PLATFORM_EXPENSE_HINT


def test_invoice_date_after_expense_period(acc_owner: AccUser):
    """Task 10 R1-m4：發票日期不能晚於費用日期所在的營業稅期。"""
    owner = acc_owner
    owner.books()
    body = owner.expense_body(
        "ad_expense",
        1_050,
        evidence="invoice",
        invoice_format="e_invoice",
        invoice_no="AB30000002",
        seller_tax_id=OTHER,
        invoice_date="2027-11-05",
    )
    assert error(owner.post(EXPENSES, body)) == (422, "payload_invalid")
    body["invoice_date"] = "2026-12-20"
    assert owner.post(EXPENSES, body).status_code == 200


def _owner_at(app: TestClient, engine: Engine, monkeypatch: pytest.MonkeyPatch) -> AccUser:
    monkeypatch.setattr(clock, "utcnow", lambda: datetime(2027, 1, 10, 4, 0, tzinfo=UTC))
    return AccUser(app.app, engine, "owner@example.com")


def _shopee_payout(owner: AccUser, engine: Engine, settings: Settings, company: str) -> str:
    """蝦皮 38 筆訂單的撥款資料（手續費合計未稅 3,040、稅額 152），回傳撥款資料 id（還沒入帳）。"""
    body = {"kind": "shopee", "display_name": "蝦皮", "external_shop_id": "SHOP-1"}
    shopee = owner.create_doc(CHANNELS, body)
    orders = [(f"26111000{i:02d}", 1200) for i in range(1, 39)]
    channel_shipments(engine, settings, company, shopee, orders, date(2026, 11, 10))
    lines = [
        {
            "line_seq": i,
            "line_kind": "order",
            "gross": 1200,
            "fees": [
                {"fee_kind": "commission", "amount": 60},
                {"fee_kind": "payment_fee", "amount": 24},
            ],
            "net": 1116,
            "channel_order_no": no,
        }
        for i, (no, _total) in enumerate(orders, start=1)
    ]
    return owner.ingest_payout(
        {
            "channel_account_id": shopee,
            "kind": "payout",
            "statement_key": "SP-20261115-01",
            "period_from": "2026-11-01",
            "period_to": "2026-11-14",
            "payout_date": "2026-11-15",
            "net_amount": sum(line["net"] for line in lines),
            "lines": lines,
            "source": "api",
        }
    )


def _pending(engine: Engine) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT net, tax, input_doc_id FROM acc_fee_input_pending"))
        return [dict(r._mapping) for r in rows]


PLATFORM_NOTE = "這是平台手續費的發票，撥款入帳時已經記了費用，不要再記為費用；確認撥款後會自動對上"
PLATFORM_UNMATCHED_NOTE = (
    "這是平台開的發票，但對不上這一期已確認撥款扣的手續費；請核對撥款資料，"
    "如果是另外付款的費用（例如刷卡儲值廣告費）再記為費用"
)
PLATFORM_EXPENSE_HINT = (
    "如果這張是撥款已經扣掉的手續費，記為費用會重複記帳；"
    "只有另外付款的（例如刷卡儲值廣告費）才記為費用"
)


def test_platform_fee_pending_linked(
    erp_app: TestClient,
    prod_engine: Engine,
    prod_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
):
    from tests.erp.accounting.closing_helpers import setup_books

    owner = _owner_at(erp_app, prod_engine, monkeypatch)
    company = setup_books(owner)
    statement = _shopee_payout(owner, prod_engine, prod_settings, company)
    res = owner.payout_verb(statement, "confirm", {"resolutions": []})
    assert res.status_code == 200, res.text

    def pending() -> list[dict[str, Any]]:
        return _pending(prod_engine)

    assert [(p["net"], p["tax"], p["input_doc_id"]) for p in pending()] == [(3_040, 152, None)]
    vat = owner.ok(owner.get(f"{ACC}/vat-periods/11512"))
    fees_diff = [d for d in vat["differences"] if "平台手續費" in d["explanation"]]
    assert [(d["amount"], d["needs_review"]) for d in fees_diff] == [(152, False)]
    # 平台檔同統編、同期合計不同 → 不連結
    batch = _import(owner, [[SHOPEE_TAX_ID, "AB40000001", "2026-11-15", 1_520, 76]])
    assert batch["result"]["platform_fee_linked"] == 0
    assert pending()[0]["input_doc_id"] is None
    # 平台手續費的發票不給「記為費用」（撥款時已經記了費用），說明合計對不上
    [row] = _check(owner)["not_in_books"]
    assert [a["verb"] for a in row["actions"]] == ["reject"]
    assert row["explanation"] == (
        PLATFORM_NOTE + "（這一期平台發票的稅額合計 76 元、撥款扣的手續費稅額 152 元）"
    )
    # 補上另一張後合計相同 → 每張發票建立進項憑證並連結
    batch = _import(owner, [[SHOPEE_TAX_ID, "AB40000002", "2026-11-30", 1_520, 76]])
    assert batch["result"]["platform_fee_linked"] == 2
    assert "已經自動建立進項憑證" in batch["notices"][-1]
    [linked] = pending()
    assert linked["input_doc_id"] is not None
    docs = {i["cells"]["doc_no"]: i for i in owner.input_docs()["items"]}
    assert set(docs) == {"AB40000001", "AB40000002"}
    first = docs["AB40000001"]
    assert (first["source_kind"], first["vat_period"], first["cells"]["tax"]) == (
        "platform_fee",
        "11512",
        76,
    )
    assert first["cells"]["source"] == "平台手續費的發票"
    assert str(linked["input_doc_id"]) == first["id"]
    assert _check(owner)["not_in_books"] == []
    with prod_engine.connect() as conn:
        statuses = {r.status for r in conn.execute(text("SELECT status FROM acc_input_import_row"))}
    assert statuses == {"linked"}
    vat = owner.ok(owner.get(f"{ACC}/vat-periods/11512"))
    assert vat["tables"]["compute"]["rows"][1]["cells"]["amount"] == 152
    assert not [d for d in vat["differences"] if d["kind"] == "input"]
    # 撥款都確認、手續費都對上了，平台又開一張（刷卡儲值廣告費）：說對不上撥款，給「記為費用」
    # 並提醒（Task 18 R1-m1）
    _import(owner, [[SHOPEE_TAX_ID, "AB40000003", "2026-12-02", 1_000, 50]])
    [extra] = _check(owner)["not_in_books"]
    assert extra["explanation"] == (
        PLATFORM_UNMATCHED_NOTE + "（這一期平台發票的稅額合計 202 元、撥款扣的手續費稅額 152 元）"
    )
    [expense] = [a for a in extra["actions"] if a["verb"] == "expense"]
    assert expense["hint"] == PLATFORM_EXPENSE_HINT
    assert [a["verb"] for a in extra["actions"]] == ["expense", "reject"]


def test_missing_reason_after_doc_voided(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    """Task 10 R1-m2：進貨單掛在手動登錄的憑證上，那張憑證作廢後，原因說憑證作廢了（不是統編）。"""
    owner = acc_owner
    company = owner.books()
    manual = _doc(owner, "AB60000001", 1_000, 50)
    supplier = owner.supplier("供應商甲", tax_id=SELLER)
    item = owner.item("醬油")
    body = {
        "supplier_id": supplier,
        "doc_date": "2026-11-05",
        "price_includes_tax": False,
        "lines": [{"item_id": item, "qty": "10", "unit_price_minor": 10000}],
    }
    receipt = owner.create_doc(RECEIPTS, body)
    invoice = {"invoice_no": "AB60000001", "invoice_date": "2026-11-05"}
    assert owner.verb(RECEIPTS, receipt, "set_supplier_invoice", invoice).status_code == 200
    assert owner.verb(RECEIPTS, receipt, "post").status_code == 200
    consume_all(prod_engine, prod_settings)
    assert _missing(prod_engine, company) == []
    version = owner.input_docs()["items"][0]["row_version"]
    res = owner.post(f"{INPUT_DOCS}/{manual}/void", {"reason": "登錄錯了"}, record_version=version)
    assert res.status_code == 200, res.text
    with Session(prod_engine) as db:
        [row] = input_docs.missing_supplier_invoices(db, uuid.UUID(company), "202611")
    assert row["reason"] == (
        "已填發票號碼 AB60000001，但原本連到的進項憑證已經作廢"
        "（例如費用單或手動登錄的憑證作廢了）；"
        "請到進貨單再補填一次供應商發票，系統會重新建立進項憑證"
    )


def test_platform_invoices_imported_before_payout(
    erp_app: TestClient,
    prod_engine: Engine,
    prod_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
):
    """平台的發票先匯入、撥款之後才入帳：確認撥款時在同一個交易重新比對並連結（Task 18 I3）。"""
    from tests.erp.accounting.closing_helpers import setup_books

    owner = _owner_at(erp_app, prod_engine, monkeypatch)
    company = setup_books(owner)
    statement = _shopee_payout(owner, prod_engine, prod_settings, company)
    batch = _import(
        owner,
        [
            [SHOPEE_TAX_ID, "AB40000001", "2026-11-15", 1_520, 76],
            [SHOPEE_TAX_ID, "AB40000002", "2026-11-30", 1_520, 76],
        ],
    )
    assert batch["result"]["platform_fee_linked"] == 0
    rows = _check(owner)["not_in_books"]
    assert [r["invoice_no"] for r in rows] == ["AB40000001", "AB40000002"]
    assert all("expense" not in [a["verb"] for a in r["actions"]] for r in rows)
    assert rows[0]["explanation"] == (
        PLATFORM_NOTE + "（這一期平台發票的稅額合計 152 元、撥款扣的手續費稅額 0 元）"
    )
    res = owner.payout_verb(statement, "confirm", {"resolutions": []})
    assert res.status_code == 200, res.text
    [linked] = _pending(prod_engine)
    assert linked["input_doc_id"] is not None
    assert _check(owner)["not_in_books"] == []
    docs = {i["cells"]["doc_no"]: i for i in owner.input_docs()["items"]}
    assert {k: v["source_kind"] for k, v in docs.items()} == {
        "AB40000001": "platform_fee",
        "AB40000002": "platform_fee",
    }


def test_same_invoice_other_period_and_missing_on_platform(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    """同一張發票已匯入在別的期別：提示、不重複記錄；平台查不到的只列看得出是電子發票的憑證
    （Task 18 m3、m5）。"""
    owner = acc_owner
    owner.books()
    _doc(owner, "AB70000001", 1_000, 50)
    absent = _doc(owner, "AB70000002", 2_000, 100)
    supplier = owner.supplier("供應商甲", tax_id=SELLER)
    item = owner.item("醬油")
    body = {
        "supplier_id": supplier,
        "doc_date": "2026-11-05",
        "price_includes_tax": False,
        "lines": [{"item_id": item, "qty": "10", "unit_price_minor": 10000}],
    }
    receipt = owner.create_doc(RECEIPTS, body)
    invoice = {"invoice_no": "AB70000003", "invoice_date": "2026-11-05"}
    assert owner.verb(RECEIPTS, receipt, "set_supplier_invoice", invoice).status_code == 200
    assert owner.verb(RECEIPTS, receipt, "post").status_code == 200
    consume_all(prod_engine, prod_settings)
    # AB70000001 匯入在 11602 的檔案
    _import(owner, [[SELLER, "AB70000001", "2026-11-10", 1_000, 50]], period="11602")
    rows = [
        [SELLER, "AB70000001", "2026-11-10", 1_000, 50],
        [OTHER, "AB70000009", "2026-11-11", 10, 0],
    ]
    batch_id = owner.upload_import("input_invoice", _csv(rows), {"vat_period": "11512"})
    problems = {
        r["row_no"]: (r["level"], r["code"], r["message"])
        for r in owner.import_batch(batch_id)["rows"]
    }
    assert problems[2] == (
        "existing",
        "row_existing",
        "這張發票之前已經匯入在 116 年 1–2 月，這次不會在這一期重複匯入；要處理請到那一期",
    )
    assert owner.import_verb(batch_id, "confirm").status_code == 200
    with prod_engine.connect() as conn:
        counted = conn.execute(
            text("SELECT vat_period FROM acc_input_import_row WHERE invoice_no = 'AB70000001'")
        )
        assert [r[0] for r in counted] == ["11602"]
    # 平台查不到：AB70000001 在別期的檔案裡；進貨單自動建立的 AB70000003 看不出是不是電子發票
    missing = _check(owner)["missing_on_platform"]
    assert [(r["id"], r["invoice_no"]) for r in missing] == [(absent, "AB70000002")]
