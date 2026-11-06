"""供應商、客戶交易資料與可能重複的提示（子專案 2 §5.3，藍圖 #19、#63）。"""

from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.core.text import digits_only
from src.modules.erp.parties import service
from tests.erp.helpers import ErpUser, add_member, erp_ctx
from tests.helpers import ApiClient
from tests.prod_helpers import CUSTOMERS, TAX_IDS, error

SUPPLIERS = "/api/v1/purchasing/suppliers"


def _supplier(owner: ErpUser, **fields: Any):
    body: dict[str, Any] = {"name": "供應商甲", **fields}
    return owner.post(SUPPLIERS, body)


def test_digits_only():
    assert digits_only("０９１２-345 678") == "0912345678"
    assert digits_only("abc") == ""
    assert digits_only("²٣") == "2"  # NFKC 把上標轉成半形，其他書寫系統的數字不算


def test_customer_gets_profile(owner: ErpUser):
    owner.ready()
    customer = owner.create_customer("客戶甲")
    profile = owner.ok(owner.get(f"{CUSTOMERS}/{customer}/profile"))
    assert profile["code"] == "C000001"
    assert profile["payment_terms"] == "cash"
    assert profile["terms_days"] == 0 and profile["bank_accounts"] == []
    second = owner.create_customer("客戶乙")
    assert owner.ok(owner.get(f"{CUSTOMERS}/{second}/profile"))["code"] == "C000002"
    # 修改交易資料：版本是交易資料自己的 row_version
    res = owner.patch(
        f"{CUSTOMERS}/{customer}/profile",
        {
            "payment_terms": "monthly",
            "terms_days": 30,
            "tax_id": TAX_IDS[2],
            "billing_address": "台北市",
            "bank_accounts": [{"bank_code": "004", "account_no": "1234-5678-90"}],
        },
        record_version=profile["row_version"],
    )
    assert res.status_code == 200
    got = owner.ok(owner.get(f"{CUSTOMERS}/{customer}/profile"))
    assert got["payment_terms"] == "monthly" and got["terms_days"] == 30
    assert got["bank_accounts"] == [{"bank_code": "004", "account_no": "1234567890"}]
    assert got["row_version"] == 2
    stale = owner.patch(f"{CUSTOMERS}/{customer}/profile", {"terms_days": 60}, record_version=1)
    assert error(stale) == (409, "record_stale")
    cash = owner.patch(
        f"{CUSTOMERS}/{customer}/profile", {"payment_terms": "cash"}, record_version=2
    )
    assert error(cash) == (422, "payment_terms_invalid")
    assert error(
        owner.patch(f"{CUSTOMERS}/{second}/profile", {"code": "c000001"}, record_version=1)
    ) == (
        409,
        "code_taken",
    )
    assert error(
        owner.patch(f"{CUSTOMERS}/{second}/profile", {"tax_id": TAX_IDS[2]}, record_version=1)
    ) == (
        409,
        "tax_id_taken",
    )
    # 供應商與客戶是不同集合：同一個統一編號可以各用一次
    assert _supplier(owner, profile={"tax_id": TAX_IDS[2]}).status_code == 200


def test_supplier_create_with_profile(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    assert error(_supplier(owner, profile={"tax_id": "12345678"})) == (422, "tax_id_invalid")
    first = _supplier(
        owner,
        phone="02-1234-5678",
        profile={
            "tax_id": TAX_IDS[1],
            "invoice_title": "供應商甲股份有限公司",
            "billing_address": "台北市中正區",
            "shipping_address": "新北市板橋區",
            "payment_terms": "monthly",
            "terms_days": 30,
            "price_includes_tax": False,
            "bank_accounts": [{"bank_code": "012", "account_no": "1234-5678-90"}],
        },
    )
    assert first.status_code == 200, first.text
    supplier = first.json()["result"]
    got = owner.ok(owner.get(f"{SUPPLIERS}/{supplier}"))
    assert got["name"] == "供應商甲" and got["row_version"] == 1
    profile = got["profile"]
    assert profile["code"] == "S000001" and profile["collection"] == "suppliers"
    assert profile["bank_accounts"] == [{"bank_code": "012", "account_no": "1234567890"}]
    assert profile["price_includes_tax"] is False and profile["terms_days"] == 30
    assert error(_supplier(owner, name="重複統編", profile={"tax_id": TAX_IDS[1]})) == (
        409,
        "tax_id_taken",
    )
    assert error(
        _supplier(
            owner,
            name="重複帳號",
            profile={"bank_accounts": [{"bank_code": "012", "account_no": "1234567890"}]},
        )
    ) == (409, "bank_account_taken")
    for accounts in (
        [{"bank_code": "12", "account_no": "1234567890"}],
        [{"bank_code": "012", "account_no": "12345"}],
        [{"bank_code": "012", "account_no": "12345678901234567"}],
        [{"bank_code": "012"}],
    ):
        assert error(_supplier(owner, name="壞帳號", profile={"bank_accounts": accounts})) == (
            422,
            "bank_account_invalid",
        )
    # 失敗的建立不留下任何資料
    names = [s["name"] for s in owner.ok(owner.get(SUPPLIERS))["items"]]
    assert names == ["供應商甲"]
    # 稽核：地址只記已變更
    with prod_engine.connect() as conn:
        changes = conn.execute(
            text("SELECT changes FROM audit_log WHERE event = 'supplier.create'")
        ).scalar_one()
    assert changes["billing_address"] == {"changed": True}
    assert changes["shipping_address"] == {"changed": True}
    assert changes["bank_accounts"] == {"changed": True}
    assert changes["phone"] == {"changed": True}
    assert changes["name"] == {"from": None, "to": "供應商甲"}
    assert changes["invoice_title"] == {"from": None, "to": "供應商甲股份有限公司"}
    assert "台北市" not in str(changes)


def test_supplier_update_archive_and_list(owner: ErpUser):
    owner.ready()
    supplier = _supplier(owner, profile={"code": "S-A"}).json()["result"]
    other = _supplier(owner, name="另一家", email="b@example.com").json()["result"]
    # 只改交易資料也會讓紀錄版本加 1
    res = owner.patch(
        SUPPLIERS + f"/{supplier}",
        {"profile": {"terms_days": 0, "invoice_title": "抬頭"}},
        record_version=1,
    )
    assert res.status_code == 200
    got = owner.ok(owner.get(f"{SUPPLIERS}/{supplier}"))
    assert got["row_version"] == 2 and got["profile"]["invoice_title"] == "抬頭"
    assert error(owner.patch(f"{SUPPLIERS}/{supplier}", {"name": "舊"}, record_version=1)) == (
        409,
        "record_stale",
    )
    assert error(owner.patch(f"{SUPPLIERS}/{supplier}", {"name": ""}, record_version=2)) == (
        422,
        "name_required",
    )
    assert (
        owner.patch(
            f"{SUPPLIERS}/{supplier}", {"name": "改名", "notes": "備註"}, record_version=2
        ).status_code
        == 200
    )
    # 客戶的 id 不是供應商
    customer = owner.create_customer()
    assert error(owner.get(f"{SUPPLIERS}/{customer}")) == (404, "record_missing")
    assert owner.verb(SUPPLIERS, supplier, "archive").status_code == 200
    assert error(owner.patch(f"{SUPPLIERS}/{supplier}", {"name": "x"}, record_version=4)) == (
        409,
        "record_archived",
    )
    listed = owner.ok(owner.get(SUPPLIERS))["items"]
    assert [s["id"] for s in listed] == [other]
    everything = owner.ok(owner.get(SUPPLIERS + "?include_archived=true"))["items"]
    assert len(everything) == 2
    assert [
        s["id"] for s in owner.ok(owner.get(SUPPLIERS + "?q=S-A&include_archived=true"))["items"]
    ] == [supplier]
    assert owner.verb(SUPPLIERS, supplier, "restore").status_code == 200
    page = owner.ok(owner.get(SUPPLIERS + "?limit=1"))
    assert len(page["items"]) == 1 and page["next_cursor"]
    nxt = owner.ok(owner.get(SUPPLIERS + f"?limit=1&cursor={page['next_cursor']}"))
    assert [s["id"] for s in nxt["items"]] == [other] and nxt["next_cursor"] is None


def test_supplier_permissions(erp_app: TestClient, prod_engine: Engine, owner: ErpUser):
    company = owner.ready()
    sales = ErpUser(erp_app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, company, "sales")
    assert error(sales.post(SUPPLIERS, {"name": "x"})) == (403, "permission_denied")
    assert error(sales.get(SUPPLIERS)) == (403, "permission_denied")
    keeper = ErpUser(erp_app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, company, "warehouse")
    assert keeper.post(SUPPLIERS, {"name": "倉管建的"}).status_code == 200


def test_possible_duplicates_hint_only(
    prod_engine: Engine, prod_settings: Settings, owner: ErpUser
):
    company = owner.ready()
    first = owner.post(
        CUSTOMERS, {"name": "王小明", "phone": "0912-345-678", "email": "Wang@Example.com"}
    )
    one = first.json()["result"]
    owner.post(CUSTOMERS, {"name": "李小華", "phone": "0987654321"})
    ids = owner.ok(owner.get(f"{CUSTOMERS}/duplicates?phone=0912345678"))["ids"]
    assert ids == [one]
    assert owner.ok(owner.get(f"{CUSTOMERS}/duplicates?phone=%EF%BC%90912-345678"))["ids"] == [one]
    assert owner.ok(owner.get(f"{CUSTOMERS}/duplicates?email=wang@example.COM"))["ids"] == [one]
    assert owner.ok(owner.get(f"{CUSTOMERS}/duplicates"))["ids"] == []
    assert owner.ok(owner.get(f"{CUSTOMERS}/duplicates?phone=abc"))["ids"] == []
    # 只提示：不合併，兩筆客戶都存在
    owner.post(CUSTOMERS, {"name": "王小明二", "phone": "0912345678"})
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        found = service.possible_duplicates(
            ctx.db, ctx.require_workspace().id, "customers", email=None, phone="0912-345-678"
        )
        assert len(found) == 2
        # 供應商是另一個集合
        assert (
            service.possible_duplicates(
                ctx.db, ctx.require_workspace().id, "suppliers", email=None, phone="0912345678"
            )
            == []
        )


def test_suppliers_not_in_simulation(api: ApiClient):
    assert api.mutate("POST", "/api/v1/purchasing/suppliers", {"name": "x"}).status_code == 404
    assert api.get("/api/v1/purchasing/suppliers").status_code == 404
    assert api.get("/api/v1/crm/customers/duplicates").status_code in (404, 405)
    assert api.get("/api/v1/crm/customers/x/profile").status_code == 404
    api.setup()
    snapshot = api.snapshot()
    assert "customers" in snapshot and "suppliers" not in snapshot
    # 模擬模式不能經由通用建立函式建出供應商
    from src.modules.crm import records

    assert "suppliers" not in records.RECORD_COLLECTIONS


def test_archived_warehouse_rejected_as_default(owner: ErpUser):
    owner.ready()
    warehouses = "/api/v1/inventory/warehouses"
    house = owner.create_doc(warehouses, {"name": "舊倉"})
    assert owner.post(f"{warehouses}/{house}/archive", record_version=1).status_code == 200
    customer = owner.create_customer()
    res = owner.patch(
        f"{CUSTOMERS}/{customer}/profile", {"default_warehouse_id": house}, record_version=1
    )
    assert error(res) == (409, "record_archived")
    assert error(_supplier(owner, profile={"default_warehouse_id": house})) == (
        409,
        "record_archived",
    )
    # 找不到的倉庫：與庫存單據相同的 404 warehouse_missing
    missing = {"default_warehouse_id": "00000000-0000-0000-0000-000000000000"}
    assert error(_supplier(owner, profile=missing)) == (404, "warehouse_missing")


def test_customer_list_search_and_limit(owner: ErpUser):
    """客戶選擇器：`q` 以 casefold 後不分大小寫比對名稱、編號、統一編號；`limit` 限制筆數。"""
    owner.ready()
    first = owner.create_customer("Alpha 商行")
    second = owner.create_customer("乙公司")
    owner.create_customer("丙公司")
    res = owner.patch(
        f"{CUSTOMERS}/{second}/profile", {"code": "VIP-9", "tax_id": TAX_IDS[3]}, record_version=1
    )
    assert res.status_code == 200, res.text

    def ids(query: str) -> list[str]:
        return [c["id"] for c in owner.ok(owner.get(f"{CUSTOMERS}?{query}"))["items"]]

    assert ids("q=ALPHA") == [first]
    assert ids("q=vip-9") == [second]
    assert ids(f"q={TAX_IDS[3][2:6]}") == [second]
    assert len(ids("limit=2")) == 2
    item = owner.ok(owner.get(f"{CUSTOMERS}?q=vip"))["items"][0]
    assert item["name"] == "乙公司" and item["profile"]["code"] == "VIP-9"
    assert error(owner.get(f"{CUSTOMERS}?limit=0")) == (422, "query_invalid")
