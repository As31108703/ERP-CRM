"""個資保護（子專案 6 Task 20）：遮罩顯示與顯示稽核、只用權威鍵查找、停止利用並遮蔽、
匯出給當事人、唯讀時照常處理、匯出稽核。"""

import io
import json
from collections.abc import Callable
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import Engine, text

from src.modules.privacy import mask, retention, sources
from tests.erp.einvoice.conftest import _einvoice_hooks, _simulated_provider  # noqa: F401
from tests.erp.helpers import MEMBERS, SALES_ORDERS, SHIPMENTS
from tests.launch.helpers import clear_limits, set_limits
from tests.launch.privacy_helpers import (
    ADDRESS,
    EMAIL,
    OTHER_PHONE,
    PHONE,
    PRIVACY,
    World,
    build_world,
)
from tests.prod_helpers import CUSTOMERS, error

ERASED = retention.ERASED


@pytest.fixture
def app(make_prod_client: Callable[..., TestClient]) -> TestClient:
    # 自架版：記帳士可以直接指派（雲端版要經過事務所委任）
    return make_prod_client()


@pytest.fixture
def world(app: TestClient, prod_engine: Engine) -> World:
    return build_world(app, prod_engine)


def _customer(user: object, customer_id: str) -> dict:
    items = user.ok(user.get(f"{CUSTOMERS}?include_archived=true"))["items"]  # type: ignore[attr-defined]
    return next(i for i in items if i["id"] == customer_id)


def test_mask_rules() -> None:
    assert mask.mask_phone("0912345678") == "0912***678"
    assert mask.mask_phone("0912-345-678") == "0912***678"
    assert mask.mask_address(ADDRESS) == "臺北市大安區***"
    assert mask.mask_address("新竹縣竹北市光明六路 10 號") == "新竹縣竹北市***"
    assert mask.mask_address("忠孝東路 1 號") == "***"


def test_mask_for_sales_and_reveal_audited(world: World) -> None:
    w = world
    seen = _customer(w.sales, w.customer)
    assert seen["phone"] == "0912***678"
    assert seen["profile"]["billing_address"] == "臺北市大安區***"
    assert seen["email"] == EMAIL
    full = _customer(w.owner, w.customer)
    assert full["phone"] == PHONE and full["profile"]["billing_address"] == ADDRESS
    # crm 紀錄清單、會員清單與訂單也遮罩
    records = w.sales.ok(w.sales.get("/api/v1/crm/records?collection=customers"))["items"]
    assert {r["phone"] for r in records} - {None} == {"0912***678", "0922***111"}
    members = w.sales.ok(w.sales.get(MEMBERS))["items"]
    assert members[0]["phone"] == "0912***678"
    order = w.sales.doc(SALES_ORDERS, w.order)
    assert order["buyer"]["phone"] == "0912***678"
    assert order["buyer"]["address"] == "臺北市大安區***"
    assert w.owner.doc(SALES_ORDERS, w.order)["buyer"]["phone"] == PHONE

    res = w.sales.post(
        f"{PRIVACY}/reveal", {"target_kind": "customer", "target_id": w.customer, "field": "phone"}
    )
    assert res.status_code == 200, res.text
    assert res.json()["reveal"] == {"value": PHONE}
    res = w.sales.post(
        f"{PRIVACY}/reveal",
        {"target_kind": "customer_profile", "target_id": w.customer, "field": "billing_address"},
    )
    assert res.json()["reveal"] == {"value": ADDRESS}
    res = w.sales.post(
        f"{PRIVACY}/reveal",
        {"target_kind": "sales_order", "target_id": w.order, "field": "buyer.phone"},
    )
    assert res.json()["reveal"] == {"value": PHONE}
    rows = w.owner.audit_rows("pii.revealed")
    assert [r["changes"] for r in rows] == [
        {"field": "phone"},
        {"field": "billing_address"},
        {"field": "buyer.phone"},
    ]
    assert all(r["account_id"] == w.sales.account_id for r in rows)
    assert all("0912" not in str(r["changes"]) for r in rows)
    # 不是個資的欄位、加密欄位、沒有權限的清單都不能顯示
    for body in (
        {"target_kind": "customer", "target_id": w.customer, "field": "notes"},
        {"target_kind": "sales_order", "target_id": w.order, "field": "carrier_id_enc"},
        {"target_kind": "nope", "target_id": w.customer, "field": "phone"},
    ):
        assert error(w.sales.post(f"{PRIVACY}/reveal", body)) == (422, "reveal_invalid")

    # 業務拿遮罩值原樣存回不會改掉資料
    version = _customer(w.owner, w.customer)
    record = next(r for r in records if r["id"] == w.customer)
    res = w.sales.patch(
        f"{CUSTOMERS}/{w.customer}",
        {"phone": record["phone"], "notes": "常客"},
        record_version=version["row_version"],
    )
    assert res.status_code == 200, res.text
    assert _customer(w.owner, w.customer)["phone"] == PHONE


def test_lookup_by_authoritative_keys_only(world: World) -> None:
    w = world
    res = w.owner.lookup("phone", "0912-345-678")
    assert res.status_code == 200, res.text
    hits = res.json()["hits"]
    found = {(h["target_table"], h["target_id"]) for h in hits}
    assert ("crm_record", w.customer) in found
    assert ("crm_record", w.other) not in found
    assert ("rtl_member", w.member) in found
    assert ("sal_order", w.order) in found
    assert ("sal_shipment", w.shipment) in found
    assert ("evt_invoice_request", str(w.request_id)) in found
    assert ("einvoice", w.invoice_id) in found
    assert ("party_trade_profile", w.customer) in found
    plan = res.json()["plan"]
    assert {h["target_table"] for h in plan["erase"]} == {
        "crm_record",
        "party_trade_profile",
        "rtl_member",
    }
    restrict = {r["hit"]["target_table"] for r in plan["restrict"]}
    assert restrict == {"sal_order", "sal_shipment", "evt_invoice_request", "einvoice"}
    year = date.today().year
    assert {r["retained_until"] for r in plan["restrict"]} == {f"{year + 10}-12-31"}
    # Email、會員編號、紀錄編號也找得到；沒有姓名查找
    by_email = {
        h["target_id"] for h in w.owner.ok(w.owner.lookup("email", " Ming@Example.com"))["hits"]
    }
    assert w.customer in by_email and w.member in by_email
    by_record = w.owner.ok(w.owner.lookup("record_id", w.other))["hits"]
    assert [h["target_id"] for h in by_record if h["target_table"] == "crm_record"] == [w.other]
    for kind, value in (("name", "王小明"), ("phone", "12345"), ("email", "nope"), ("tax_id", "1")):
        assert error(w.owner.lookup(kind, value)) == (422, "privacy_key_invalid")
    # 查找寫稽核，不記鍵的值
    rows = w.owner.audit_rows("privacy.lookup")
    assert rows[0]["changes"] == {"key_kind": "phone", "hits": len(hits)}
    assert all("0912" not in str(r["changes"]) for r in rows)
    # 業務不能查找
    assert error(w.sales.lookup("phone", PHONE)) == (403, "permission_denied")


def test_screen_flags_and_sentences(world: World) -> None:
    """畫面照登的欄位（Task 22）：遮罩的欄位、停止利用前的確認句、保留期限與「更正」的連結。"""
    w = world
    records = w.sales.ok(w.sales.get("/api/v1/crm/records?collection=customers"))["items"]
    mine = next(r for r in records if r["id"] == w.customer)
    assert mine[mask.MASKED_KEY] == ["phone"]
    owner_records = w.owner.ok(w.owner.get("/api/v1/crm/records?collection=customers"))["items"]
    assert all(mask.MASKED_KEY not in r for r in owner_records)
    assert w.sales.doc(SALES_ORDERS, w.order)[mask.MASKED_KEY] == ["buyer"]
    assert mask.MASKED_KEY not in w.owner.doc(SALES_ORDERS, w.order)
    assert w.sales.ok(w.sales.get(MEMBERS))["items"][0][mask.MASKED_KEY] == ["phone"]

    body = w.owner.ok(w.owner.lookup("phone", PHONE))
    plan = body["plan"]
    year = date.today().year
    until = f"依法保留至 {year + 10}/12/31"
    assert {r["retained_label"] for r in plan["restrict"]} == {until}
    erased, retained = len(plan["erase"]), len(plan["restrict"])
    assert plan["summary"] == (
        f"會立即遮蔽 {erased} 筆客戶關係資料；{retained} 張帳務單據{until}，"
        "期間只有老闆、會計、記帳士查帳時看得到，保存期滿自動清除"
    )
    links = {(h["target_table"], h["target_id"]): h["link"] for h in body["hits"]}
    assert links[("crm_record", w.customer)] == f"/m/crm?record={w.customer}"
    assert links[("rtl_member", w.member)] == f"/erp/retail/members?record={w.member}"
    assert links[("sal_order", w.order)] == f"/erp/sales/orders/{w.order}"
    assert links[("einvoice", w.invoice_id)] == f"/erp/einvoice/invoices/{w.invoice_id}"
    assert links[("evt_invoice_request", str(w.request_id))] is None
    nobody = w.owner.ok(w.owner.lookup("email", "nobody@example.com"))["plan"]
    assert nobody["summary"] == "沒有找到這個人的資料"
    opts = w.owner.ok(w.owner.get(f"{PRIVACY}/options"))
    assert [k["value"] for k in opts["key_kinds"]] == [
        "email",
        "phone",
        "tax_id",
        "member_no",
        "record_id",
    ]
    assert "稽核紀錄中舊的客戶名稱不會改寫" in opts["stop_use_explain"]
    assert "24 小時內有效" in opts["export_note"]
    # 「更正」連到的那一筆：單筆讀取（遮罩規則同清單）
    one = w.sales.ok(w.sales.get(f"/api/v1/crm/records/{w.customer}"))
    assert (one["id"], one["collection"], one["phone"]) == (w.customer, "customers", "0912***678")
    assert w.owner.ok(w.owner.get(f"/api/v1/crm/records/{w.customer}"))["phone"] == PHONE
    assert error(w.owner.get("/api/v1/crm/records/not-a-uuid")) == (404, "record_missing")
    member = w.sales.ok(w.sales.get(f"{MEMBERS}/{w.member}"))
    assert (member["id"], member["phone"]) == (w.member, "0912***678")


def test_link_templates_match_frontend_fixture() -> None:
    """後端的「更正」連結樣板與前端測試的樣板清單相同（前端以 router.resolve 確認都是真的頁面）。"""
    fixture = Path(__file__).resolve().parents[3] / "frontend/tests/fixtures/privacy-links.json"
    if not fixture.exists():
        pytest.skip("沒有前端原始碼（例如在映像檔內執行）")
    from src import bootstrap

    bootstrap.load()  # 各模組登記自己的來源；單獨執行這個測試時也要齊全
    assert sources.link_templates() == json.loads(fixture.read_text(encoding="utf-8"))


def test_erase_crm_and_restrict_vouchers(world: World) -> None:
    w = world
    before_order = w.owner.rows("SELECT buyer, doc_no FROM sal_order WHERE id = :i", i=w.order)
    before_invoice = w.owner.invoice(w.invoice_id)
    res = w.owner.new_request()
    assert res.status_code == 200, res.text
    request_id = res.json()["result"]
    # 查找鍵與請求的當事人不同
    assert error(w.owner.subject("erase", request_id, "phone", OTHER_PHONE)) == (
        422,
        "privacy_key_mismatch",
    )
    res = w.owner.subject("erase", request_id)
    assert res.status_code == 200, res.text

    [customer] = w.owner.rows("SELECT * FROM crm_record WHERE id = :i", i=w.customer)
    assert (
        customer["name"] == ERASED and customer["phone"] == ERASED and customer["email"] == ERASED
    )
    assert customer["archived_at"] is not None
    [profile] = w.owner.rows("SELECT * FROM party_trade_profile WHERE party_id = :i", i=w.customer)
    assert profile["billing_address"] == ERASED and profile["shipping_address"] == ERASED
    [member] = w.owner.rows("SELECT * FROM rtl_member WHERE id = :i", i=w.member)
    assert (member["name"], member["phone"], member["email"]) == (ERASED, ERASED, ERASED)
    assert member["phone_key"] is None and member["archived_at"] is not None
    [other] = w.owner.rows("SELECT name, phone FROM crm_record WHERE id = :i", i=w.other)
    assert other == {"name": "王小明", "phone": OTHER_PHONE}
    # 稽核只記「已變更」
    [erased] = w.owner.audit_rows("privacy.erase_subject")
    assert erased["changes"] == {"erased": 3, "retained": 4}

    # 帳務單據內容不變
    assert (
        w.owner.rows("SELECT buyer, doc_no FROM sal_order WHERE id = :i", i=w.order) == before_order
    )
    after_invoice = w.owner.invoice(w.invoice_id)
    assert after_invoice["buyer_email"] == before_invoice["buyer_email"] == EMAIL
    # 業務讀到的買方欄位是 null；記帳士看得到
    order = w.sales.doc(SALES_ORDERS, w.order)
    assert order["pii_restricted"] is True
    assert order["buyer"] == {"name": None, "phone": None, "email": None, "address": None}
    assert w.bookkeeper.doc(SALES_ORDERS, w.order)["buyer"]["phone"] == PHONE
    assert "pii_restricted" not in w.bookkeeper.doc(SALES_ORDERS, w.order)
    assert w.sales.doc(SHIPMENTS, w.shipment)["pii_restricted"] is True
    invoice = w.sales.ok(w.sales.get(f"/api/v1/einvoice/invoices/{w.invoice_id}"))
    assert invoice["pii_restricted"] is True and invoice["buyer_name"] is None
    assert invoice["carrier"] is None
    full = w.bookkeeper.ok(w.bookkeeper.get(f"/api/v1/einvoice/invoices/{w.invoice_id}"))
    assert full["buyer_name"] == before_invoice["buyer_name"]
    res = w.sales.post(
        f"{PRIVACY}/reveal",
        {"target_kind": "sales_order", "target_id": w.order, "field": "buyer.phone"},
    )
    assert error(res) == (403, "pii_restricted")

    # 保存期限：帳簿保存期滿的隔天（preflight R-31）
    year = date.today().year
    rows = w.owner.rows(
        "SELECT target_table, clear_after, columns, json_keys FROM pii_retention ORDER BY id"
    )
    assert {r["target_table"] for r in rows} == {"sal_order", "evt_invoice_request", "einvoice"}
    assert {r["clear_after"] for r in rows} == {date(year + 11, 1, 1)}
    by_table = {r["target_table"]: r for r in rows}
    assert by_table["sal_order"]["json_keys"] == [
        "buyer.address",
        "buyer.email",
        "buyer.name",
        "buyer.phone",
    ]
    assert "content.buyer_email" in by_table["evt_invoice_request"]["json_keys"]
    assert "buyer_email" in by_table["einvoice"]["columns"]
    [note] = w.owner.rows(
        "SELECT result_note, status FROM privacy_request WHERE id = :i", i=request_id
    )
    assert "依法保留至" in note["result_note"] and f"{year + 10}/12/31" in note["result_note"]
    assert note["status"] == "open"
    listed = w.owner.ok(w.owner.get(f"{PRIVACY}/requests"))["items"]
    assert listed[0]["days_left"] is not None and listed[0]["status"] == "open"
    res = w.owner.post(f"{PRIVACY}/requests/{request_id}/close", {"status": "done"})
    assert res.status_code == 200, res.text
    assert error(w.owner.subject("erase", request_id)) == (409, "privacy_request_closed")


def test_erase_clears_legal_acceptance_ip(world: World) -> None:
    """T21 n-2：老闆代表公司同意條款的紀錄，來源 IP 是個資（`legal_acceptance.ip`）：以老闆的
    Email 找得到，停止利用並遮蔽時清成 NULL（trigger 唯一放行的修改），其他欄位不變；帳號自己的
    同意紀錄不屬於公司，不動。"""
    w = world
    account = w.owner.account_id
    with w.owner.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO legal_document (kind, version, effective_at, content_md, "
                "published_at) VALUES ('dpa', 1, now(), 'x', now()), "
                "('terms', 1, now(), 'x', now())"
            )
        )
        conn.execute(
            text(
                "INSERT INTO legal_acceptance (account_id, company_id, document_kind, version, "
                "accepted_at, ip) VALUES (:a, :c, 'dpa', 1, now(), '203.0.113.5'), "
                "(:a, NULL, 'terms', 1, now(), '203.0.113.6')"
            ),
            {"a": account, "c": w.company},
        )
    email = w.owner.email
    hits = w.owner.ok(w.owner.lookup("email", email.upper()))["hits"]
    [hit] = [h for h in hits if h["target_table"] == "legal_acceptance"]
    assert hit["label"] == "條款同意紀錄" and hit["display"].startswith("個資委託處理條款 第 1 版")
    request_id = w.owner.ok(w.owner.new_request(key_kind="email", key_value=email))["result"]
    res = w.owner.subject("erase", request_id, "email", email)
    assert res.status_code == 200, res.text
    rows = w.owner.rows(
        "SELECT company_id, document_kind, version, ip FROM legal_acceptance "
        "WHERE account_id = :a ORDER BY id",
        a=account,
    )
    assert [(r["document_kind"], r["version"], r["ip"]) for r in rows] == [
        ("dpa", 1, None),
        ("terms", 1, "203.0.113.6"),
    ]
    # 再做一次沒有可以清的
    res = w.owner.subject("erase", request_id, "email", email)
    assert res.status_code == 200, res.text


def test_export_subject_only_that_person(world: World) -> None:
    w = world
    request_id = w.owner.ok(w.owner.new_request(kind="access"))["result"]
    res = w.owner.subject("export", request_id)
    assert res.status_code == 200, res.text
    token = res.json()["reveal"]["download_token"]
    download = w.owner.client.get(f"{PRIVACY}/exports/{token}", headers={"X-Company-Id": w.company})
    assert download.status_code == 200, download.text
    book = load_workbook(io.BytesIO(download.content))
    cells = [
        str(c) for ws in book.worksheets for row in ws.iter_rows(values_only=True) for c in row
    ]
    text_all = "\n".join(cells)
    assert w.customer in text_all and w.member in text_all and PHONE in text_all
    assert w.other not in text_all and OTHER_PHONE not in text_all
    assert "gAAAAA" not in text_all
    [audit_row] = w.owner.audit_rows("privacy.export_subject")
    rows = sum(ws.max_row - 1 for ws in book.worksheets)
    assert audit_row["changes"]["rows"] == rows >= 6
    # 下載也寫匯出稽核
    [exported] = w.owner.audit_rows("data.exported")
    assert exported["changes"]["rows"] == rows and exported["changes"]["personal"] is True
    # 別家公司的代碼、不存在的代碼
    assert error(
        w.owner.client.get(f"{PRIVACY}/exports/nope", headers={"X-Company-Id": w.company})
    ) == (
        404,
        "privacy_export_missing",
    )


def test_privacy_allowed_while_read_only(world: World) -> None:
    w = world
    set_limits(w.company, write_allowed=False, read_only_reason="past_due")
    try:
        assert error(w.owner.post(CUSTOMERS, {"name": "新客戶"})) == (403, "read_only")
        res = w.owner.new_request()
        assert res.status_code == 200, res.text
        request_id = res.json()["result"]
        assert w.owner.lookup("phone", PHONE).status_code == 200
        assert w.owner.subject("export", request_id).status_code == 200
        assert w.owner.subject("erase", request_id).status_code == 200
        res = w.sales.post(
            f"{PRIVACY}/reveal", {"target_kind": "member", "target_id": w.member, "field": "phone"}
        )
        assert res.status_code == 200, res.text
        res = w.owner.post(f"{PRIVACY}/requests/{request_id}/close", {"status": "done"})
        assert res.status_code == 200, res.text
    finally:
        clear_limits()


def test_export_middleware_audits_rows(world: World) -> None:
    w = world
    res = w.owner.get(f"{CUSTOMERS}/export")
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith("text/csv")
    lines = res.content.decode("utf-8-sig").strip().splitlines()
    [row] = w.owner.audit_rows("data.exported")
    assert row["changes"] == {
        "route": "/api/v1/crm/customers/export",
        "rows": len(lines) - 1,
        "personal": True,
    }
    assert row["account_id"] == w.owner.account_id
    assert len(lines) - 1 >= 2
    # 業務匯出的是遮罩值
    res = w.sales.get(f"{CUSTOMERS}/export")
    assert "0912***678" in res.text and PHONE not in res.text
    for path in (f"{MEMBERS}/export", f"{SALES_ORDERS}/export"):
        res = w.sales.get(path)
        assert res.status_code == 200, res.text
        assert PHONE not in res.text
    routes = [r["changes"]["route"] for r in w.owner.audit_rows("data.exported")]
    assert routes[-2:] == ["/api/v1/retail/members/export", "/api/v1/sales/sales-orders/export"]
    # 稽核清單看得到白話事件名稱
    events = w.owner.ok(w.owner.get("/api/v1/company/audit?event=data.exported"))
    assert events["items"][0]["event_label"] == "下載匯出檔"


def test_import_rows_found_exported_and_erased(world: World) -> None:
    """匯入暫存的原始儲存格也是當事人資料（T2 m-5）：查得到、匯出得到，停止利用時改成刪除字樣，
    原檔一併清除。"""
    from tests.launch.privacy_helpers import exec_sql, new_id

    w = world
    batch = new_id()
    exec_sql(
        w.owner.engine,
        "INSERT INTO imp_batch (id, company_id, kind, status, file_name, file_sha256, "
        "file_data, encoding, header_row, headers, mapping, enum_values, params, "
        "created_at, updated_at) VALUES (:id, :c, 'migration.customers', 'committed', "
        "'舊系統客戶.csv', :sha, :data, 'utf-8', 0, '[\"姓名\", \"手機\"]', '{}', '{}', '{}', "
        "now(), now())",
        id=batch,
        c=w.company,
        sha="0" * 64,
        data="姓名,手機\n王小明,0912-345-678\n".encode(),
    )
    for row_no, raw in ((1, ["王小明", PHONE]), (2, ["陳大文", OTHER_PHONE])):
        exec_sql(
            w.owner.engine,
            "INSERT INTO imp_row (batch_id, row_no, raw, values, params) "
            "VALUES (:b, :n, CAST(:raw AS jsonb), CAST(:v AS jsonb), '{}')",
            b=batch,
            n=row_no,
            raw=json.dumps(raw, ensure_ascii=False),
            v=json.dumps({"name": raw[0], "phone": raw[1]}, ensure_ascii=False),
        )
    hits = w.owner.ok(w.owner.lookup("phone", PHONE))["hits"]
    imports = [h for h in hits if h["target_table"] == "imp_row"]
    assert [h["target_id"] for h in imports] == [f"{batch}:1"]
    assert imports[0]["display"] == "舊系統客戶.csv 第 1 列"

    request_id = w.owner.ok(w.owner.new_request())["result"]
    token = w.owner.ok(w.owner.subject("export", request_id))["reveal"]["download_token"]
    download = w.owner.client.get(f"{PRIVACY}/exports/{token}", headers={"X-Company-Id": w.company})
    book = load_workbook(io.BytesIO(download.content))
    sheet = book["匯入的原始資料"]
    assert list(sheet.iter_rows(values_only=True)) == [
        ("檔名", "列", "姓名", "手機"),
        ("舊系統客戶.csv", 1, "王小明", PHONE),
    ]

    assert w.owner.subject("erase", request_id).status_code == 200
    rows = w.owner.rows(
        'SELECT row_no, raw, "values" FROM imp_row WHERE batch_id = :b ORDER BY row_no', b=batch
    )
    assert rows[0]["raw"] == [ERASED, ERASED]
    assert rows[0]["values"] == {"name": ERASED, "phone": ERASED}
    assert rows[1]["raw"] == ["陳大文", OTHER_PHONE]
    [stored] = w.owner.rows("SELECT file_data FROM imp_batch WHERE id = :b", b=batch)
    assert stored["file_data"] is None


def test_role_hints_mention_privacy_requests() -> None:
    from src.platform.permissions import ROLE_HINTS, ROLE_PERMISSIONS

    for role in ("owner", "accountant"):
        assert "個資請求" in ROLE_HINTS[role]
        assert "privacy:manage" in ROLE_PERMISSIONS[role]
    for role in ("sales", "warehouse", "bookkeeper"):
        assert "privacy:manage" not in ROLE_PERMISSIONS[role]


# --- 修正第 1 輪（T20 審查 I-1、m-1–m-9） -------------------------------------------------------


def _count(w: World, table: str) -> int:
    return w.owner.rows(f"SELECT count(*) AS n FROM {table}")[0]["n"]


def test_lookup_is_post_read_without_command(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """查找是 POST 的讀取：查找鍵在 body，不進網址；不建立收據或命令稽核，只有 `privacy.lookup`；
    檢查 Origin 與 CSRF；每個帳號每小時有上限（I-1、m-9）。"""
    from src.modules.privacy import requests

    w = world
    url = f"{PRIVACY}/lookup"
    # GET 已移除
    res = w.owner.client.get(
        url, params={"key_kind": "phone", "key_value": PHONE}, headers={"X-Company-Id": w.company}
    )
    assert res.status_code == 405
    receipts, audits = _count(w, "receipt"), _count(w, "audit_log")
    res = w.owner.lookup("phone", PHONE)
    assert res.status_code == 200, res.text
    assert _count(w, "receipt") == receipts
    assert _count(w, "audit_log") == audits + 1
    assert w.owner.audit_rows("privacy.lookup")[-1]["changes"]["key_kind"] == "phone"
    body = {"key_kind": "phone", "key_value": PHONE}
    headers = {"X-Company-Id": w.company}
    # 沒有 CSRF、跨來源：拒絕，也不寫稽核
    res = w.owner.client.post(url, json=body, headers={**headers, "Origin": "http://testserver"})
    assert error(res) == (403, "csrf_invalid")
    res = w.owner.client.post(
        url,
        json=body,
        headers={**headers, "Origin": "https://evil.example", "x-csrf-token": w.owner.csrf},
    )
    assert error(res) == (403, "origin_invalid")
    assert error(w.owner.post(url, {"key_kind": "phone"})) == (422, "payload_invalid")
    assert _count(w, "audit_log") == audits + 1
    # 次數上限
    monkeypatch.setattr(requests, "LOOKUP_LIMIT", 2)
    assert w.owner.lookup("email", EMAIL).status_code == 200
    res = w.owner.lookup("email", EMAIL)
    assert error(res) == (429, "rate_limit")
    assert _count(w, "audit_log") == audits + 2


def test_lookup_phone_with_country_code(world: World) -> None:
    """`+886 912 345 678` 與 `0912-345-678` 是同一支電話：查找鍵與資料庫的值套用同一條機械規則
    （m-9）。"""
    from src.modules.privacy import sources

    w = world
    assert sources.normalize_phone("+886 912 345 678") == "0912345678"
    assert sources.normalize_phone("886-0912-345-678") == "0912345678"
    assert sources.normalize_phone("02-2345-6789") == "0223456789"
    stored = w.owner.ok(w.owner.post(CUSTOMERS, {"name": "陳大文", "phone": "+886 912 345 678"}))
    found = {h["target_id"] for h in w.owner.ok(w.owner.lookup("phone", "0912345678"))["hits"]}
    assert stored["result"] in found and w.customer in found
    found = {h["target_id"] for h in w.owner.ok(w.owner.lookup("phone", "+886912345678"))["hits"]}
    assert stored["result"] in found and w.customer in found and w.other not in found


def test_privacy_secrets_masked_in_access_logs() -> None:
    """隨附的 nginx 與後端存取日誌：當事人資料檔的下載代碼與 `key_value=` 記成 `***`（I-1）。"""
    from src.core import logs
    from tests.launch.test_support import NGINX, _nginx_map

    request_uri = _nginx_map(NGINX.read_text(encoding="utf-8"), "log_request_uri")
    token = "Ab" * 20
    assert request_uri(f"/api/v1/privacy/exports/{token}") == "/api/v1/privacy/exports/***"
    assert (
        request_uri("/api/v1/privacy/lookup?key_kind=phone&key_value=0912345678")
        == "/api/v1/privacy/lookup?key_kind=phone&key_value=***"
    )
    assert (
        request_uri("/api/v1/privacy/lookup?key_value=a%40b.com&key_kind=email")
        == "/api/v1/privacy/lookup?key_value=***&key_kind=email"
    )
    assert request_uri("/api/v1/privacy/requests") == "/api/v1/privacy/requests"
    assert logs.access_path(f"/api/v1/privacy/exports/{token}") == "/api/v1/privacy/exports/***"


def test_export_refused_when_audit_fails(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """匯出稽核寫不進去時回 500，檔案內容一個字也不送出（m-8）。"""
    from src.middleware import export_audit

    def broken(_engine: object, _values: object) -> None:
        raise RuntimeError("audit down")

    monkeypatch.setattr(export_audit, "_write", broken)
    w = world
    client = TestClient(
        w.owner.client.app, base_url="http://testserver", raise_server_exceptions=False
    )
    client.cookies = w.owner.client.cookies
    res = client.get(f"{CUSTOMERS}/export", headers={"X-Company-Id": w.company})
    assert res.status_code == 500
    assert not res.headers.get("content-type", "").startswith("text/csv")
    assert PHONE not in res.text and "王小明" not in res.text
    assert w.owner.audit_rows("data.exported") == []


def test_exports_escape_formulas(world: World) -> None:
    """三個清單匯出與當事人資料檔：以 `=`、`+`、`@` 開頭的值前面加 `'`，不會變成公式（m-8）。"""
    w = world
    evil = '=HYPERLINK("http://x")'
    customer = w.owner.ok(w.owner.post(CUSTOMERS, {"name": evil, "phone": PHONE}))["result"]
    w.owner.ok(w.owner.post(MEMBERS, {"name": "@SUM(1)", "phone": "0933111222", "email": EMAIL}))
    w.owner.sale_order(customer_id=customer, buyer={"name": "+SUM(1)", "phone": PHONE})

    def cells(path: str) -> list[str]:
        res = w.owner.get(path)
        assert res.status_code == 200, res.text
        import csv as csv_mod

        rows = csv_mod.reader(io.StringIO(res.content.decode("utf-8-sig")))
        return [c for row in rows for c in row]

    for path, value in (
        (f"{CUSTOMERS}/export", evil),
        (f"{MEMBERS}/export", "@SUM(1)"),
        (f"{SALES_ORDERS}/export", evil),
    ):
        found = cells(path)
        assert "'" + value in found, path
        assert not any(c.startswith(("=", "+", "@")) for c in found), path
    request_id = w.owner.ok(w.owner.new_request(kind="access"))["result"]
    token = w.owner.subject("export", request_id).json()["reveal"]["download_token"]
    download = w.owner.client.get(f"{PRIVACY}/exports/{token}", headers={"X-Company-Id": w.company})
    book = load_workbook(io.BytesIO(download.content))
    values = [
        str(c)
        for ws in book.worksheets
        for row in ws.iter_rows(values_only=True)
        for c in row
        if c is not None
    ]
    assert "'" + evil in values
    assert not any(v.startswith(("=", "+", "@")) for v in values)


def test_list_export_truncation_is_announced(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """超過一次的上限：只寫前面的筆數，最後一列說明，回應帶 `X-Export-Truncated: 1`，稽核也記
    `truncated`（m-7）。"""
    from src.modules.privacy import listexport

    w = world
    monkeypatch.setattr(listexport, "LIST_EXPORT_MAX", 1)
    res = w.owner.get(f"{CUSTOMERS}/export")
    assert res.status_code == 200, res.text
    assert res.headers["X-Export-Truncated"] == "1"
    assert res.headers["X-Export-Rows"] == "1"
    lines = res.content.decode("utf-8-sig").strip().splitlines()
    assert len(lines) == 3 and lines[-1] == "只匯出前 1 筆，還有資料沒有匯出"
    [row] = w.owner.audit_rows("data.exported")
    assert row["changes"]["truncated"] is True and row["changes"]["rows"] == 1
    monkeypatch.setattr(listexport, "LIST_EXPORT_MAX", 5000)
    res = w.owner.get(f"{CUSTOMERS}/export")
    assert "X-Export-Truncated" not in res.headers
    assert "truncated" not in w.owner.audit_rows("data.exported")[-1]["changes"]


def test_export_audit_records_platform_operator(world: World, prod_engine: Engine) -> None:
    """不是帳號的身分（平台支援人員）照記下的身分寫匯出稽核，不寫成匿名帳號（m-6）。"""
    import uuid

    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import Response
    from starlette.routing import Route

    from src.middleware import request_log
    from src.middleware.export_audit import ExportAuditMiddleware
    from src.middleware.request_log import RequestLogMiddleware

    w = world
    operator = uuid.uuid4()

    def endpoint(request: Request) -> Response:
        request_log.note(request, company_id=w.company)
        request_log.note_actor(
            request, "platform_operator", platform_operator_id=operator, support_grant_id=7
        )
        return Response("a\n1\n", media_type="text/csv", headers={"X-Export-Rows": "1"})

    mini = Starlette(routes=[Route("/x.csv", endpoint)])
    mini.state.engine = prod_engine
    mini.add_middleware(ExportAuditMiddleware)
    mini.add_middleware(RequestLogMiddleware)
    assert TestClient(mini).get("/x.csv").status_code == 200
    [row] = w.owner.audit_rows("data.exported")
    assert row["actor_kind"] == "platform_operator"
    assert (row["platform_operator_id"], row["support_grant_id"]) == (operator, 7)
    assert row["account_id"] is None
