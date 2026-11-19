"""門市銷售匯入（子專案 2 §5.12、§5.18 第 4 項）：編碼、找不到的商品、重複匯入、退貨與負庫存、
依日期拆單與付款方式、門市發票登錄掛鉤、範例檔。"""

import csv
import dataclasses
import io
import uuid
from collections.abc import Iterator
from datetime import date, timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, text

from src.modules.erp import store_invoice_hooks
from src.modules.erp.store_invoice_hooks import RegisterResult, StoreSaleInvoice
from src.platform.events import TAIPEI
from tests.erp.helpers import STORE_SALES, ErpUser
from tests.prod_helpers import error

HEADER = ["日期", "條碼", "數量", "含稅金額", "發票號碼", "付款方式"]
TEA = "4710000000017"
COOKIE = "4710000000024"


def _rows(engine: Engine, sql: str, **params: object) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def _csv(rows: list[list[str]], header: list[str] = HEADER, encoding: str = "utf-8-sig") -> bytes:
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\r\n").writerows([header, *rows])
    return buf.getvalue().encode(encoding)


def _today() -> str:
    from datetime import datetime

    return datetime.now(TAIPEI).date().isoformat()


def _setup(owner: ErpUser, tea_stock: str = "10") -> tuple[str, str, str]:
    owner.ready()
    store = owner.warehouse("中山店", kind="store")
    tea = owner.item("茉莉綠茶", barcode=TEA, sale_price_minor=5000)
    if tea_stock != "0":
        owner.stock(tea, store, tea_stock)
    return store, tea, owner.main_warehouse()


def _upload(owner: ErpUser, store: str, data: bytes, file_name: str = "pos.csv") -> str:
    return owner.upload_import(
        "store_sale", data, {"warehouse_id": store, "key_type": "barcode"}, file_name
    )


def _confirm(owner: ErpUser, batch: str) -> dict[str, Any]:
    res = owner.import_verb(batch, "confirm")
    assert res.status_code == 200, res.text
    return owner.import_batch(batch)


def _problems(batch: dict[str, Any]) -> dict[int, tuple[str, str]]:
    return {r["row_no"]: (r["level"], r["code"]) for r in batch["rows"]}


def _events(engine: Engine, kind: str = "retail.store_sale_posted") -> list[dict[str, Any]]:
    return _rows(
        engine, "SELECT * FROM evt_business_event WHERE event_type = :k ORDER BY id", k=kind
    )


class _Hook:
    def __init__(self) -> None:
        self.registered: list[tuple[uuid.UUID, list[StoreSaleInvoice]]] = []
        self.withdrawn: list[uuid.UUID] = []

    def register(self, ctx, store_sale_id, invoices):  # type: ignore[no-untyped-def]
        self.registered.append((store_sale_id, invoices))
        return RegisterResult(registered=[i.invoice_no for i in invoices], skipped=[])

    def withdraw(self, ctx, store_sale_id):  # type: ignore[no-untyped-def]
        self.withdrawn.append(store_sale_id)


@pytest.fixture
def hook() -> Iterator[_Hook]:
    saved = store_invoice_hooks.current()
    h = _Hook()
    store_invoice_hooks.register(h)
    yield h
    store_invoice_hooks.clear()
    if saved is not None:
        store_invoice_hooks.register(saved)


@pytest.fixture
def no_hook() -> Iterator[None]:
    saved = store_invoice_hooks.current()
    store_invoice_hooks.clear()
    yield
    if saved is not None:
        store_invoice_hooks.register(saved)


def test_big5_and_utf8_same_result(owner: ErpUser):
    store, _tea, _main = _setup(owner)
    rows = [
        [_today(), TEA, "2", "100", "AB-12345678", "cash"],
        [_today(), "4710000000999", "1", "50", "AB-12345679", "cash"],
    ]
    a = owner.import_batch(_upload(owner, store, _csv(rows), "utf8.csv"))
    b = owner.import_batch(_upload(owner, store, _csv(rows, encoding="cp950"), "big5.csv"))
    assert (a["encoding"], b["encoding"]) == ("utf-8", "cp950")
    for key in ("headers", "mapping", "summary", "rows", "fields", "notices"):
        assert a[key] == b[key], key
    assert a["summary"] == {"ok": 1, "warning": 0, "error": 1, "existing": 0}
    # 欄位定義與選項名稱都由後端輸出（前端沒有鏡像）；範例檔的表頭不需要設定欄位
    fields = {f["key"]: f for f in a["fields"]}
    assert a["mapping"] == {
        "date": 0,
        "item_key": 1,
        "qty": 2,
        "amount": 3,
        "invoice_no": 4,
        "payment": 5,
    }
    assert fields["item_key"]["label"] == "條碼" and fields["item_key"]["required"] is True
    assert fields["payment"]["type"] == "enum"
    assert fields["payment"]["options"] == [
        {"value": "cash", "label": "現金"},
        {"value": "card", "label": "刷卡"},
        {"value": "other", "label": "其他"},
    ]
    assert fields["qty"]["options"] is None
    [problem] = a["rows"]
    assert problem["params"]["key"] == "4710000000999" and problem["message"]


def test_missing_item_then_recheck(owner: ErpUser, prod_engine: Engine, no_hook: None):
    store, tea, _main = _setup(owner)
    rows = [
        [_today(), TEA, "2", "100", "AB-00000001", "cash"],
        [_today(), "4710000000000", "1", "80", "AB-00000002", "cash"],
    ]
    batch_id = _upload(owner, store, _csv(rows))
    batch = owner.import_batch(batch_id)
    [problem] = batch["rows"]
    assert (problem["row_no"], problem["level"], problem["code"]) == (3, "error", "item_not_found")
    assert problem["params"]["key"] == "4710000000000"
    assert error(owner.import_verb(batch_id, "confirm")) == (409, "import_unresolved")
    owner.item("烏龍茶", barcode="4710000000000", sale_price_minor=8000)
    assert owner.import_verb(batch_id, "recheck").status_code == 200
    batch = owner.import_batch(batch_id)
    # 新建的商品在門市沒有庫存：允許先賣後補，只給 warning
    assert batch["summary"] == {"ok": 1, "warning": 1, "error": 0, "existing": 0}
    assert _problems(batch) == {3: ("warning", "negative_stock")}
    done = _confirm(owner, batch_id)
    assert done["status"] == "committed"
    [sale_id] = done["result"]["store_sale_ids"]
    assert done["commit_result"] == sale_id
    assert done["result"]["negative_items"] == [
        {"item_name": "烏龍茶", "warehouse_name": "中山店", "after": "-1"}
    ]
    assert owner.balances(store)[(tea, store)] == "8"
    [event] = _events(prod_engine)
    payload = event["payload"]
    assert event["occurred_on"].isoformat() == _today()
    assert payload["gross_by_tax"] == {"taxable": 180, "zero_rated": 0, "exempt": 0}
    assert payload["tax_by_tax"] == {"taxable": 9, "zero_rated": 0, "exempt": 0}
    assert payload["invoice_nos"] == ["AB00000001", "AB00000002"]
    assert payload["invoice_range"] == {"from": "AB00000001", "to": "AB00000002"}
    assert payload["invoices_registered"] is False
    assert payload["payments"] == {"cash": 180, "card": 0, "other": 0}
    assert (payload["returns_total"], payload["reversal"]) == (0, False)
    doc = owner.doc(STORE_SALES, sale_id)
    assert doc["doc_no"].startswith("RS-") and doc["status"] == "posted"
    assert (doc["warehouse_name"], doc["business_date"]) == ("中山店", _today())
    assert (doc["net"], doc["tax"], doc["total"]) == ("171", "9", "180")
    assert doc["invoices_registered"] is False and doc["skipped_invoice_nos"] == []
    assert doc["payments"] == {"cash": 180, "card": 0, "other": 0}
    line = doc["lines"][0]
    assert (line["item_name"], line["qty"], line["amount"], line["invoice_no"]) == (
        "茉莉綠茶",
        "2",
        100,
        "AB00000001",
    )
    assert (line["payment"], line["payment_label"]) == ("cash", "現金")
    assert doc["void"]["allowed"] is True
    listing = owner.ok(owner.get(STORE_SALES))["items"]
    assert [d["id"] for d in listing] == [sale_id] and listing[0]["party_name"] == "中山店"
    assert "這份檔案沒有逐張發票資料" not in "".join(done["notices"])


def test_warehouse_must_be_store(owner: ErpUser):
    _store, _tea, main = _setup(owner)
    import base64

    body = {
        "file_name": "pos.csv",
        "content_base64": base64.b64encode(_csv([[_today(), TEA, "1", "50"]])).decode(),
        "params": {"warehouse_id": main, "key_type": "barcode"},
    }
    res = owner.post("/api/v1/imports/store_sale/upload", body)
    assert error(res) == (422, "payload_invalid")
    body["params"] = {"warehouse_id": _store, "key_type": "sku"}
    assert error(owner.post("/api/v1/imports/store_sale/upload", body)) == (
        422,
        "payload_invalid",
    )


def test_duplicate_invoice_and_reimport_after_void(owner: ErpUser, prod_engine: Engine):
    store, tea, _main = _setup(owner)
    data = _csv([[_today(), TEA, "1", "50", "AB-11111111", "cash"]])
    first = _confirm(owner, _upload(owner, store, data))
    [sale_id] = first["result"]["store_sale_ids"]
    # 同一張發票（寫法不同也算）：existing，確認時略過
    again = _csv([[_today(), TEA, "1", "50", "ab11111111", "cash"]], encoding="utf-8")
    batch_id = _upload(owner, store, again, "again.csv")
    batch = owner.import_batch(batch_id)
    assert _problems(batch) == {2: ("existing", "duplicate_invoice")}
    assert batch["summary"]["existing"] == 1
    assert owner.balances(store)[(tea, store)] == "9"
    res = owner.verb(STORE_SALES, sale_id, "void", {"reason": "重複匯入"})
    assert res.status_code == 200, res.text
    assert owner.doc(STORE_SALES, sale_id)["status"] == "voided"
    assert owner.balances(store)[(tea, store)] == "10"
    events = _events(prod_engine)
    assert [e["payload"]["reversal"] for e in events] == [False, True]
    assert events[1]["reverses_event_id"] == events[0]["id"]
    assert events[1]["payload"]["gross_by_tax"]["taxable"] == -50
    assert error(owner.verb(STORE_SALES, sale_id, "void", {"reason": "再一次"})) == (
        409,
        "doc_status",
    )
    # 作廢後同一張發票可以重新匯入
    assert owner.import_verb(batch_id, "recheck").status_code == 200
    assert owner.import_batch(batch_id)["summary"]["ok"] == 1
    _confirm(owner, batch_id)
    assert owner.balances(store)[(tea, store)] == "9"


def test_no_keys_file_hash_only(owner: ErpUser):
    store, tea, _main = _setup(owner)
    data = _csv([[_today(), TEA, "1", "50"]], header=["日期", "條碼", "數量", "含稅金額"])
    first_id = _upload(owner, store, data)
    first = owner.import_batch(first_id)
    hint = "這份檔案沒有發票號碼或交易序號，系統只能防止同一份檔案重複匯入。"
    assert hint in first["notices"]
    assert any("這份檔案沒有逐張發票資料" in n for n in first["notices"])
    assert first["summary"]["ok"] == 1
    _confirm(owner, first_id)
    second = owner.import_batch(_upload(owner, store, data))
    assert _problems(second) == {2: ("existing", "duplicate_file")}
    assert second["rows"][0]["params"]["field"] is None
    assert hint in second["notices"]
    # 全部都是已匯入過的列：確認時不建立單據，命令結果是空字串
    res = owner.import_verb(second["id"], "confirm")
    assert res.status_code == 200 and res.json()["result"] == ""
    assert owner.import_batch(second["id"])["result"]["store_sale_ids"] == []
    assert owner.balances(store)[(tea, store)] == "9"


def test_negative_qty_return_and_negative_stock_allowed(owner: ErpUser, prod_engine: Engine):
    store, tea, _main = _setup(owner, tea_stock="1")
    cookie = owner.item("手工餅乾", barcode=COOKIE, sale_price_minor=12000)
    owner.stock(cookie, store, "5")
    rows = [
        [_today(), TEA, "3", "150", "CD-00000001", "cash"],
        [_today(), COOKIE, "-1", "-120", "CD-00000002", "cash"],
    ]
    batch_id = _upload(owner, store, _csv(rows))
    batch = owner.import_batch(batch_id)
    [warn] = batch["rows"]
    assert (warn["row_no"], warn["level"], warn["code"]) == (2, "warning", "negative_stock")
    assert warn["params"] == {"item": "茉莉綠茶", "warehouse": "中山店", "after": "-2"}
    done = _confirm(owner, batch_id)
    assert done["result"]["negative_items"] == [
        {"item_name": "茉莉綠茶", "warehouse_name": "中山店", "after": "-2"}
    ]
    balances = owner.balances(store)
    assert (balances[(tea, store)], balances[(cookie, store)]) == ("-2", "6")
    moves = _rows(
        prod_engine, "SELECT move_kind, qty FROM inv_move WHERE doc_kind = 'rtl_store_sale'"
    )
    assert sorted((m["move_kind"], str(m["qty"])) for m in moves) == [
        ("store_return", "1.0000"),
        ("store_sale", "-3.0000"),
    ]
    pending = owner.ok(owner.get("/api/v1/inventory/pending"))
    assert [(n["item_id"], n["warehouse_id"]) for n in pending["negative"]] == [(tea, store)]
    [event] = _events(prod_engine)
    assert event["payload"]["returns_total"] == 120
    assert event["payload"]["gross_by_tax"]["taxable"] == 30


def test_split_by_date_and_payments(owner: ErpUser, prod_engine: Engine):
    store, _tea, _main = _setup(owner)
    # 開帳日（某月 1 號）與隔天，兩天都不早於開帳日
    first = date.fromisoformat(owner.opening_date())
    yesterday, today = first.isoformat(), first + timedelta(days=1)
    rows = [
        [yesterday, TEA, "1", "50", "EF-00000001", "現金"],
        [yesterday, TEA, "1", "50.4", "EF-00000002", "信用卡"],
        [today.isoformat(), TEA, "2", "100", "EF-00000003", "信用卡"],
    ]
    batch_id = _upload(owner, store, _csv(rows))
    batch = owner.import_batch(batch_id)
    # 「現金」是 cash 宣告的名稱，直接採用（裁定 R-13.2）；「信用卡」不是任何選項的名稱
    assert batch["enum_unmapped"] == {"payment": ["信用卡"]}
    assert {r["code"] for r in batch["rows"]} == {"enum_unmapped"}
    assert len(batch["rows"]) == 2
    res = owner.import_verb(
        batch_id,
        "mapping",
        {
            "header_row": 0,
            "columns": batch["mapping"],
            "enum_values": {"payment": {"現金": "cash", "信用卡": "card"}},
        },
    )
    assert res.status_code == 200, res.text
    assert owner.import_batch(batch_id)["summary"]["ok"] == 3
    done = _confirm(owner, batch_id)
    ids = done["result"]["store_sale_ids"]
    assert len(ids) == 2
    docs = [owner.doc(STORE_SALES, i) for i in ids]
    assert [d["business_date"] for d in docs] == [yesterday, today.isoformat()]
    assert docs[0]["payments"] == {"cash": 50, "card": 50, "other": 0}
    assert [line["payment_label"] for line in docs[0]["lines"]] == ["現金", "刷卡"]
    events = _events(prod_engine)
    assert [e["payload"]["payments"] for e in events] == [
        {"cash": 50, "card": 50, "other": 0},
        {"cash": 0, "card": 100, "other": 0},
    ]
    assert [e["occurred_on"].isoformat() for e in events] == [yesterday, today.isoformat()]


@pytest.mark.usefixtures("without_einvoice_hooks")
def test_invoices_registered_via_hook(owner: ErpUser, prod_engine: Engine, hook: _Hook):
    store, _tea, _main = _setup(owner)
    cookie = owner.item("手工餅乾", barcode=COOKIE, sale_price_minor=12000)
    owner.stock(cookie, store, "5")
    rows = [
        [_today(), TEA, "1", "50", "GH-00000001", "cash"],
        [_today(), COOKIE, "1", "120", "GH-00000001", "cash"],
        [_today(), TEA, "1", "50", "GH-00000002", "cash"],
    ]
    done = _confirm(owner, _upload(owner, store, _csv(rows)))
    [sale_id] = done["result"]["store_sale_ids"]
    [(registered_id, invoices)] = hook.registered
    assert str(registered_id) == sale_id
    assert [(i.invoice_no, i.total, i.tax_type, i.voided) for i in invoices] == [
        ("GH00000001", 170, "taxable", False),
        ("GH00000002", 50, "taxable", False),
    ]
    invoice_rows = _rows(
        prod_engine, "SELECT invoice_no, total FROM rtl_store_sale_invoice ORDER BY invoice_no"
    )
    assert [(r["invoice_no"], r["total"]) for r in invoice_rows] == [
        ("GH00000001", 170),
        ("GH00000002", 50),
    ]
    doc = owner.doc(STORE_SALES, sale_id)
    assert doc["invoices_registered"] is True
    assert _events(prod_engine)[0]["payload"]["invoices_registered"] is True
    assert owner.verb(STORE_SALES, sale_id, "void", {"reason": "錯誤"}).status_code == 200
    assert [str(i) for i in hook.withdrawn] == [sale_id]


def test_invoices_not_registered_without_hook(owner: ErpUser, no_hook: None):
    store, _tea, _main = _setup(owner)
    done = _confirm(
        owner, _upload(owner, store, _csv([[_today(), TEA, "1", "50", "JK-00000001", "cash"]]))
    )
    [sale_id] = done["result"]["store_sale_ids"]
    assert owner.doc(STORE_SALES, sale_id)["invoices_registered"] is False


def test_unregistered_store_sales_api(owner: ErpUser, prod_engine: Engine, prod_settings, no_hook):  # type: ignore[no-untyped-def]
    from sqlmodel import Session

    from src.modules.erp.retail import api as retail_api
    from tests.erp.helpers import erp_ctx

    store, _tea, _main = _setup(owner)
    company = owner.company_id
    done = _confirm(
        owner, _upload(owner, store, _csv([[_today(), TEA, "1", "50", "LM-00000001", "cash"]]))
    )
    [sale_id] = done["result"]["store_sale_ids"]
    with Session(prod_engine) as db:
        [(found_id, invoices)] = retail_api.unregistered_store_sales(db, uuid.UUID(company))
    assert str(found_id) == sale_id and [i.invoice_no for i in invoices] == ["LM00000001"]
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        retail_api.record_invoice_registration(
            ctx, found_id, RegisterResult(registered=[], skipped=["LM00000001"])
        )
    doc = owner.doc(STORE_SALES, sale_id)
    assert doc["invoices_registered"] is True and doc["skipped_invoice_nos"] == ["LM00000001"]
    with Session(prod_engine) as db:
        assert retail_api.unregistered_store_sales(db, uuid.UUID(company)) == []


def test_sample_csv_uses_company_items(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    owner.item("沒有條碼")
    for n, name in enumerate(("甲", "乙", "丙", "丁"), start=1):
        owner.item(name, barcode=f"471000000010{n}", sale_price_minor=1000 * n)
    before = _rows(prod_engine, "SELECT count(*) AS n FROM evt_business_event")[0]["n"]
    res = owner.get(f"{STORE_SALES}/sample.csv")
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith("text/csv")
    content = res.content.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(content)))
    assert rows[0] == HEADER
    assert [r[1] for r in rows[1:]] == ["4710000000101", "4710000000102", "4710000000103"]
    assert {r[0] for r in rows[1:]} == {_today().replace("-", "/")}
    after = _rows(prod_engine, "SELECT count(*) AS n FROM evt_business_event")[0]["n"]
    assert before == after
    assert _rows(prod_engine, "SELECT count(*) AS n FROM rtl_store_sale")[0]["n"] == 0


def test_lots_bundles_dates_and_txn(owner: ErpUser, prod_engine: Engine):
    """批號商品先到期先出、不夠的記在最近的批號；組合商品依組成展開；開帳日前的列與沒有批號的
    批號商品為 error；同門市同日的交易序號重複為 existing。"""
    store, tea, _main = _setup(owner)
    milk = owner.item("鮮奶", barcode="4710000000031", lot_tracked=True)
    owner.stock(milk, store, "1", lot_no="A", expiry_date="2030-01-01")
    owner.stock(milk, store, "1", lot_no="B", expiry_date="2030-06-01")
    cookie = owner.item("手工餅乾", barcode=COOKIE)
    owner.stock(cookie, store, "5")
    owner.item(
        "禮盒",
        barcode="4710000000048",
        item_type="bundle",
        bundle_lines=[
            {"component_item_id": tea, "qty": "2"},
            {"component_item_id": cookie, "qty": "1"},
        ],
    )
    owner.item("新品", barcode="4710000000055", lot_tracked=True)
    opening = date.fromisoformat(owner.opening_date())
    header = ["日期", "條碼", "數量", "含稅金額", "交易序號"]
    rows = [
        [_today(), "4710000000031", "3", "90", "T1"],
        [_today(), "4710000000048", "1", "300", "T2"],
        [(opening - timedelta(days=1)).isoformat(), TEA, "1", "50", "T3"],
        [_today(), "4710000000055", "1", "10", "T4"],
    ]
    batch_id = _upload(owner, store, _csv(rows, header=header))
    batch = owner.import_batch(batch_id)
    got = _problems(batch)
    assert got[4] == ("error", "before_opening") and got[5] == ("error", "lot_unavailable")
    assert got[2] == ("warning", "negative_stock")
    assert (
        "這份檔案沒有逐張發票資料，請另外用『外部發票登錄』上傳收銀機的發票檔。" in batch["notices"]
    )
    assert owner.import_verb(batch_id, "skip", {"rows": [4, 5], "skip": True}).status_code == 200
    done = _confirm(owner, batch_id)
    [sale_id] = done["result"]["store_sale_ids"]
    moves = _rows(
        prod_engine,
        "SELECT m.item_id::text AS item, l.lot_no, m.qty, m.bundle_item_id FROM inv_move m "
        "LEFT JOIN inv_lot l ON l.id = m.lot_id WHERE m.doc_kind = 'rtl_store_sale' ORDER BY m.id",
    )
    got_moves = [
        (m["item"], m["lot_no"], str(m["qty"]), m["bundle_item_id"] is not None) for m in moves
    ]
    assert got_moves == [
        (milk, "A", "-1.0000", False),
        (milk, "B", "-2.0000", False),
        (tea, None, "-2.0000", True),
        (cookie, None, "-1.0000", True),
    ]
    assert owner.doc(STORE_SALES, sale_id)["lines"][1]["bundle_snapshot"] == [
        {"item_id": tea, "qty": "2"},
        {"item_id": cookie, "qty": "1"},
    ]
    again = owner.import_batch(
        _upload(owner, store, _csv([[_today(), TEA, "1", "50", "t1"]], header=header), "b.csv")
    )
    assert _problems(again) == {2: ("existing", "duplicate_txn")}
    assert again["rows"][0]["params"]["txn_no"] == "t1"


def test_field_options_and_label_validation(monkeypatch: pytest.MonkeyPatch):
    """匯入框架：列舉選項沒有宣告名稱時以值當名稱；名稱與值數量不符時拒絕登記。"""
    from src.platform import commands
    from src.platform.fileimport import kinds
    from src.platform.fileimport.kinds import FieldDef

    plain = FieldDef("pay", "付款", False, "enum", ("a", "b"))
    assert plain.options() == [{"value": "a", "label": "a"}, {"value": "b", "label": "b"}]
    assert FieldDef("qty", "數量", True, "number").options() is None
    monkeypatch.setattr(commands, "_COMMANDS", dict(commands._COMMANDS))
    monkeypatch.setattr(commands, "_PRODUCTION_ACTIONS", set(commands._PRODUCTION_ACTIONS))
    monkeypatch.setattr(kinds, "_KINDS", dict(kinds._KINDS))
    from src.modules.erp.retail.store_sale_import import STORE_SALE_KIND

    bad = FieldDef("pay", "付款", False, "enum", ("a", "b"), ("甲",))
    with pytest.raises(ValueError):
        kinds.register_kind(dataclasses.replace(STORE_SALE_KIND, kind="bad_kind", fields=(bad,)))
    labels = STORE_SALE_KIND.labels({"key_type": "code"})
    assert labels["item_key"] == "商品編號" and labels["date"] == "日期"


def test_fefo_within_one_document(owner: ErpUser, prod_engine: Engine):
    """同一張單據內兩列都賣批號商品：後一列不會重複挑前一列已挑走的批號。"""
    store, _tea, _main = _setup(owner)
    milk = owner.item("鮮奶", barcode="4710000000031", lot_tracked=True)
    owner.stock(milk, store, "1", lot_no="A", expiry_date="2030-01-01")
    owner.stock(milk, store, "1", lot_no="B", expiry_date="2030-06-01")
    header = ["日期", "條碼", "數量", "含稅金額", "交易序號"]
    rows = [
        [_today(), "4710000000031", "1", "30", "T1"],
        [_today(), "4710000000031", "1", "30", "T2"],
    ]
    batch_id = _upload(owner, store, _csv(rows, header=header))
    assert owner.import_batch(batch_id)["summary"]["ok"] == 2
    _confirm(owner, batch_id)
    lots = _rows(
        prod_engine,
        "SELECT l.lot_no, b.qty FROM inv_balance b JOIN inv_lot l ON l.id::text = b.lot_key "
        "WHERE b.item_id = :i ORDER BY l.lot_no",
        i=milk,
    )
    assert [(r["lot_no"], str(r["qty"])) for r in lots] == [("A", "0.0000"), ("B", "0.0000")]


def test_hash_only_file_keys_per_day(owner: ErpUser):
    """沒有發票號碼與序號的 7 天檔案：作廢某一天後重新匯入，只重建那一天。"""
    store, tea, _main = _setup(owner, tea_stock="100")
    first = date.fromisoformat(owner.opening_date())
    days = [(first + timedelta(days=n)).isoformat() for n in range(7)]
    data = _csv([[d, TEA, "1", "50"] for d in days], header=["日期", "條碼", "數量", "含稅金額"])
    done = _confirm(owner, _upload(owner, store, data))
    ids = done["result"]["store_sale_ids"]
    assert len(ids) == 7

    def live() -> dict[str, int]:
        out: dict[str, int] = {}
        for d in owner.ok(owner.get(f"{STORE_SALES}?limit=200"))["items"]:
            if d["status"] == "posted":
                out[d["doc_date"]] = out.get(d["doc_date"], 0) + 1
        return out

    for void_index in (0, 2):
        res = owner.verb(STORE_SALES, ids[void_index], "void", {"reason": "重新匯入"})
        assert res.status_code == 200, res.text
        batch_id = _upload(owner, store, data)
        batch = owner.import_batch(batch_id)
        existing = {r["row_no"] for r in batch["rows"] if r["code"] == "duplicate_file"}
        assert existing == {n + 2 for n in range(7) if n != void_index}
        again = _confirm(owner, batch_id)
        [new_id] = again["result"]["store_sale_ids"]
        assert owner.doc(STORE_SALES, new_id)["business_date"] == days[void_index]
        assert live() == dict.fromkeys(days, 1)
    assert owner.balances(store)[(tea, store)] == "93"


def test_voided_invoice_rows_are_not_sales(owner: ErpUser, prod_engine: Engine, hook: _Hook):
    store, tea, _main = _setup(owner)
    header = ["日期", "條碼", "數量", "含稅金額", "發票號碼", "付款方式", "invoice_status"]
    rows = [
        [_today(), TEA, "1", "50", "PQ-00000001", "cash", "valid"],
        [_today(), TEA, "2", "100", "PQ-00000002", "card", "voided"],
    ]
    done = _confirm(owner, _upload(owner, store, _csv(rows, header=header)))
    [sale_id] = done["result"]["store_sale_ids"]
    assert owner.balances(store)[(tea, store)] == "9"
    doc = owner.doc(STORE_SALES, sale_id)
    assert [line["invoice_no"] for line in doc["lines"]] == ["PQ00000001"]
    assert doc["payments"] == {"cash": 50, "card": 0, "other": 0} and doc["total"] == "50"
    assert [(i["invoice_no"], i["total"], i["voided"]) for i in doc["invoices"]] == [
        ("PQ00000001", 50, False),
        ("PQ00000002", 100, True),
    ]
    [(_id, invoices)] = hook.registered
    assert [(i.invoice_no, i.voided) for i in invoices] == [
        ("PQ00000001", False),
        ("PQ00000002", True),
    ]
    [event] = _events(prod_engine)
    payload = event["payload"]
    assert payload["invoice_nos"] == ["PQ00000001", "PQ00000002"]
    assert payload["gross_by_tax"]["taxable"] == 50
    assert payload["payments"] == {"cash": 50, "card": 0, "other": 0}
    # 作廢發票的號碼照樣防重複
    again = owner.import_batch(
        _upload(owner, store, _csv(rows[1:], header=header, encoding="utf-8"), "again.csv")
    )
    assert _problems(again) == {2: ("existing", "duplicate_invoice")}
    # 只有作廢發票的檔案：沒有明細，但保留發票紀錄
    only = [[_today(), TEA, "1", "50", "PQ-00000003", "cash", "voided"]]
    done = _confirm(owner, _upload(owner, store, _csv(only, header=header), "only.csv"))
    [only_id] = done["result"]["store_sale_ids"]
    doc = owner.doc(STORE_SALES, only_id)
    assert doc["lines"] == [] and doc["total"] == "0"
    assert [(i["invoice_no"], i["voided"]) for i in doc["invoices"]] == [("PQ00000003", True)]
    assert owner.balances(store)[(tea, store)] == "9"


def test_invoice_no_format(owner: ErpUser):
    store, _tea, _main = _setup(owner)
    rows = [
        [_today(), TEA, "1", "50", "AB-1234", "cash"],
        [_today(), TEA, "1", "50", "ab 1234 5678", "cash"],
    ]
    batch = owner.import_batch(_upload(owner, store, _csv(rows)))
    [problem] = batch["rows"]
    assert (problem["row_no"], problem["level"], problem["code"]) == (
        2,
        "error",
        "invoice_no_invalid",
    )
    assert problem["params"]["value"] == "AB-1234" and problem["message"]
