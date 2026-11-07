"""商品與組合商品、倉庫主檔（子專案 2 §5.3、§5.4）。"""

from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine

from src.config.settings import Settings
from src.modules.erp.inventory import bundles
from src.modules.erp.inventory.api import ItemRef, match_items, normalize_barcode, normalize_code
from tests.erp.helpers import ErpUser, add_member, erp_ctx
from tests.prod_helpers import error

ITEMS = "/api/v1/inventory/items"
WAREHOUSES = "/api/v1/inventory/warehouses"


def _archive(owner: ErpUser, base: str, row_id: str):
    """倉庫與通路帳號沒有單筆讀取，版本從清單取。"""
    rows = owner.ok(owner.get(f"{base}?include_archived=true"))["items"]
    version = next(r["row_version"] for r in rows if r["id"] == row_id)
    return owner.post(f"{base}/{row_id}/archive", record_version=version)


def _item(owner: ErpUser, **fields: Any) -> str:
    body = {"name": "測試商品", **fields}
    return owner.create_doc(ITEMS, body)


def test_new_company_has_main_warehouse_and_shipping(owner: ErpUser):
    owner.ready()
    houses = owner.ok(owner.get(WAREHOUSES))["items"]
    assert [(h["code"], h["name"], h["kind"]) for h in houses] == [("WH01", "總倉", "warehouse")]
    items = owner.ok(owner.get(ITEMS))["items"]
    assert [(i["code"], i["item_type"], i["tax_type"], i["sale_price_minor"]) for i in items] == [
        ("SHIPPING", "service", "taxable", 0)
    ]
    # 之後自動編號接著是 WH02
    second = owner.create_doc(WAREHOUSES, {"name": "二倉"})
    got = {h["id"]: h for h in owner.ok(owner.get(WAREHOUSES))["items"]}
    assert got[second]["code"] == "WH02"


def test_code_normalization_unique(owner: ErpUser):
    owner.ready()
    auto = _item(owner, name="自動編號")
    assert owner.doc(ITEMS, auto)["code"] == "P000001"
    _item(owner, code="ABC-１")
    res = owner.post(ITEMS, {"name": "另一個", "code": "abc-1"})
    assert error(res) == (409, "code_taken")
    first = _item(owner, name="有條碼", barcode="4710-0000 00000")
    assert owner.doc(ITEMS, first)["barcode"] == "4710000000000"
    assert error(
        owner.post(ITEMS, {"name": "重複條碼", "barcode": "４７１００００００００００"})
    ) == (
        409,
        "barcode_taken",
    )
    assert error(owner.post(ITEMS, {"name": "條碼不對", "barcode": "abc"})) == (
        422,
        "barcode_invalid",
    )


def test_match_items_authoritative_keys_only(
    erp_app: TestClient, prod_engine: Engine, prod_settings: Settings, owner: ErpUser
):
    company = owner.ready()
    _item(owner, code="ABC-１", name="茉莉綠茶", barcode="4710000000000")
    other = _item(owner, code="X1", name="茉莉綠茶隨身包")
    parts = [{"component_item_id": other, "qty": "1"}]
    bundle = _item(owner, code="SET-3", name="三入組", item_type="bundle", bundle_lines=parts)
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        got = match_items(ctx, {"abc-1", "茉莉綠", "set-3"}, {"4710000000000", "4710 0000 00000"})
        assert isinstance(got["abc-1"], ItemRef) and got["abc-1"].item_type == "goods"
        assert got["茉莉綠"] is None
        assert got["4710000000000"] == got["abc-1"]
        assert got["4710 0000 00000"] == got["abc-1"]
        assert got["set-3"] is not None and got["set-3"].item_type == "bundle"
        assert str(got["set-3"].item_id) == bundle
        assert match_items(ctx, set(), {"abc"}) == {"abc": None}
    # 封存後視為找不到
    assert owner.verb(ITEMS, other, "archive").status_code == 200
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        assert match_items(ctx, {"x1"}, set()) == {"x1": None}
    assert normalize_code("  ＡBC-１ ") == "abc-1"
    assert normalize_barcode("4710-0000 00000") == "4710000000000"


def test_match_endpoint(owner: ErpUser):
    owner.ready()
    item = _item(owner, code="ABC-１", barcode="4710000000000")
    res = owner.post(f"{ITEMS}/match", {"codes": ["abc-1", "no"], "barcodes": ["4710-0000-00000"]})
    matches = owner.ok(res)["matches"]
    assert matches["abc-1"]["item_id"] == item
    assert matches["abc-1"]["item_type"] == "goods"
    assert matches["no"] is None
    assert matches["4710-0000-00000"]["item_id"] == item
    too_many = owner.post(f"{ITEMS}/match", {"codes": [f"c{i}" for i in range(1001)]})
    assert error(too_many) == (422, "too_many_inputs")
    exactly = owner.post(f"{ITEMS}/match", {"codes": [f"c{i}" for i in range(1000)]})
    assert exactly.status_code == 200
    assert error(owner.post(f"{ITEMS}/match", {"codes": "abc"})) == (422, "query_invalid")


def test_bundle_rules(owner: ErpUser):
    owner.ready()
    a = _item(owner, name="甲", tax_type="taxable")
    b = _item(owner, name="乙", tax_type="taxable")
    exempt = _item(owner, name="丙", tax_type="exempt")
    ship = next(i["id"] for i in owner.ok(owner.get(ITEMS))["items"] if i["code"] == "SHIPPING")

    def make(lines: list[dict[str, Any]], **kw: Any):
        return owner.post(
            ITEMS, {"name": "組合", "item_type": "bundle", "bundle_lines": lines, **kw}
        )

    line = lambda i, q="1": {"component_item_id": i, "qty": q}  # noqa: E731
    assert error(make([line(ship)])) == (422, "bundle_invalid")
    good = make([line(a), line(b, "2")])
    assert good.status_code == 200
    bundle = good.json()["result"]
    assert error(make([line(bundle)])) == (422, "bundle_invalid")
    assert error(make([line(a), line(exempt)])) == (422, "bundle_mixed_tax")
    assert error(make([line(a), line(a, "2")])) == (422, "bundle_invalid")
    assert error(make([])) == (422, "bundle_invalid")
    assert error(owner.post(ITEMS, {"name": "沒有組成", "item_type": "bundle"})) == (
        422,
        "bundle_invalid",
    )
    assert error(owner.post(ITEMS, {"name": "單品", "bundle_lines": [line(a)]})) == (
        422,
        "bundle_invalid",
    )
    got = owner.doc(ITEMS, bundle)
    assert got["item_type"] == "bundle" and got["replenish"] is None
    assert [(x["component_item_id"], x["qty"]) for x in got["bundle_lines"]] == [(a, "1"), (b, "2")]
    # 改組成與改稅別
    res = owner.patch(
        f"{ITEMS}/{bundle}",
        {"bundle_lines": [line(b, "3")]},
        record_version=got["row_version"],
    )
    assert res.status_code == 200
    assert [x["qty"] for x in owner.doc(ITEMS, bundle)["bundle_lines"]] == ["3"]
    # 組成中含單品的組合，單品改稅別造成稅別不一致時擋下
    both = make([line(a), line(b)]).json()["result"]
    assert both
    version = owner.doc(ITEMS, a)["row_version"]
    assert error(owner.patch(f"{ITEMS}/{a}", {"tax_type": "exempt"}, record_version=version)) == (
        422,
        "bundle_mixed_tax",
    )


def test_bundles_snapshot_and_expand(prod_engine: Engine, prod_settings: Settings, owner: ErpUser):
    import uuid
    from decimal import Decimal

    company = owner.ready()
    a = _item(owner, name="甲")
    b = _item(owner, name="乙")
    lines = [{"component_item_id": a, "qty": "1"}, {"component_item_id": b, "qty": "2"}]
    bundle = _item(owner, name="組", item_type="bundle", bundle_lines=lines)
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        company_id = ctx.require_workspace().id
        snap = bundles.snapshot(ctx.db, company_id, uuid.UUID(bundle))
        assert snap == [{"item_id": a, "qty": "1"}, {"item_id": b, "qty": "2"}]
        assert bundles.expand(snap, Decimal("3")) == [
            (uuid.UUID(a), Decimal("3")),
            (uuid.UUID(b), Decimal("6")),
        ]
        assert bundles.bundles_containing(ctx.db, company_id, {uuid.UUID(b)}) == {uuid.UUID(bundle)}
        assert bundles.bundles_containing(ctx.db, company_id, set()) == set()


def test_cost_fields_hidden_without_cost_read(
    erp_app: TestClient, prod_engine: Engine, owner: ErpUser
):
    company = owner.ready()
    item = _item(owner)
    assert "purchase_price_minor" in owner.doc(ITEMS, item)
    sales = ErpUser(erp_app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, company, "sales")
    seen = sales.doc(ITEMS, item)
    assert "purchase_price_minor" not in seen
    assert all("purchase_price_minor" not in i for i in sales.ok(sales.get(ITEMS))["items"])
    # 最近進價由系統更新，API 不接受寫入
    assert error(owner.post(ITEMS, {"name": "x", "purchase_price_minor": 5})) == (
        422,
        "fields_invalid",
    )


def test_item_update_archive_restore(owner: ErpUser):
    owner.ready()
    item = _item(owner, code="A1", sale_price_minor=100, lot_tracked=True, shelf_life_days=30)
    got = owner.doc(ITEMS, item)
    assert got["lot_tracked"] is True and got["shelf_life_days"] == 30
    assert owner.patch(ITEMS + f"/{item}", {"name": "x"}).status_code == 428
    res = owner.patch(
        f"{ITEMS}/{item}", {"name": "新名稱", "sale_price_minor": 250}, record_version=1
    )
    assert res.status_code == 200
    stale = owner.patch(f"{ITEMS}/{item}", {"name": "舊版本"}, record_version=1)
    assert error(stale) == (409, "record_stale")
    version = owner.doc(ITEMS, item)["row_version"]
    assert error(
        owner.patch(f"{ITEMS}/{item}", {"item_type": "service"}, record_version=version)
    ) == (
        409,
        "item_type_locked",
    )
    assert error(
        owner.patch(f"{ITEMS}/{item}", {"shelf_life_days": 0}, record_version=version)
    ) == (
        422,
        "fields_invalid",
    )
    assert owner.verb(ITEMS, item, "archive").status_code == 200
    assert all(i["id"] != item for i in owner.ok(owner.get(ITEMS))["items"])
    assert any(
        i["id"] == item for i in owner.ok(owner.get(ITEMS + "?include_archived=true"))["items"]
    )
    assert error(owner.patch(f"{ITEMS}/{item}", {"name": "x"}, record_version=version + 1)) == (
        409,
        "record_archived",
    )
    assert owner.verb(ITEMS, item, "restore").status_code == 200
    q = owner.ok(owner.get(ITEMS + "?q=新名"))["items"]
    assert [i["id"] for i in q] == [item]


def test_item_has_stock_blocks_archive(prod_engine: Engine, owner: ErpUser):
    from sqlalchemy import text

    company = owner.ready()
    item = _item(owner)
    warehouse = owner.ok(owner.get(WAREHOUSES))["items"][0]["id"]
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO inv_balance (workspace_id, item_id, warehouse_id, qty) "
                "VALUES (:c, :i, :w, 3)"
            ),
            {"c": company, "i": item, "w": warehouse},
        )
    assert error(owner.verb(ITEMS, item, "archive")) == (409, "item_has_stock")
    assert error(_archive(owner, WAREHOUSES, warehouse)) == (409, "warehouse_has_stock")
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE inv_balance SET qty = 0"))
    assert owner.verb(ITEMS, item, "archive").status_code == 200
    assert _archive(owner, WAREHOUSES, warehouse).status_code == 200


def test_warehouse_crud_and_permissions(erp_app: TestClient, prod_engine: Engine, owner: ErpUser):
    company = owner.ready()
    keeper = ErpUser(erp_app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, company, "warehouse")
    assert error(keeper.post(WAREHOUSES, {"name": "新倉"})) == (403, "permission_denied")
    outsourced = owner.create_doc(WAREHOUSES, {"name": "委外廠", "kind": "subcontractor"})
    assert (
        next(h for h in owner.ok(owner.get(WAREHOUSES))["items"] if h["id"] == outsourced)[
            "nettable"
        ]
        is False
    )
    store = owner.create_doc(WAREHOUSES, {"name": "門市", "kind": "store", "code": "ST1"})
    got = {h["id"]: h for h in owner.ok(owner.get(WAREHOUSES))["items"]}
    assert got[store]["nettable"] is True and got[store]["code"] == "ST1"
    assert error(owner.post(WAREHOUSES, {"name": "重複", "code": "st1"})) == (409, "code_taken")
    assert (
        owner.patch(
            f"{WAREHOUSES}/{store}", {"name": "新門市", "nettable": False}, record_version=1
        ).status_code
        == 200
    )
    assert _archive(owner, WAREHOUSES, store).status_code == 200
    # 倉管可以讀倉庫與商品，也可以建立商品
    assert keeper.ok(keeper.get(WAREHOUSES))["items"]
    assert keeper.post(ITEMS, {"name": "倉管建的"}).status_code == 200


def test_item_validation(owner: ErpUser):
    owner.ready()
    bad: list[tuple[dict[str, Any], str]] = [
        ({"name": ""}, "fields_invalid"),
        ({"name": "x", "item_type": "other"}, "item_type_invalid"),
        ({"name": "x", "tax_type": "free"}, "tax_type_invalid"),
        ({"name": "x", "sale_price_minor": -1}, "price_invalid"),
        ({"name": "x", "sale_price_minor": "100"}, "price_invalid"),
        ({"name": "x", "purchase_factor": 0}, "fields_invalid"),
        ({"name": "x", "item_type": "service", "replenish": "buy"}, "replenish_invalid"),
        ({"name": "x", "item_type": "service", "lot_tracked": True}, "item_invalid"),
        ({"name": "x", "shelf_life_days": 10}, "item_invalid"),
        ({"name": "x", "safety_stock": "1.00001"}, "quantity_invalid"),
        (
            {"name": "x", "default_supplier_id": "00000000-0000-0000-0000-000000000000"},
            "supplier_invalid",
        ),
        ({"name": "x", "nope": 1}, "fields_invalid"),
    ]
    for body, code in bad:
        assert error(owner.post(ITEMS, body))[1] == code, body
    ok = owner.post(ITEMS, {"name": "x", "safety_stock": "2.5", "purchase_factor": 12})
    assert ok.status_code == 200
    got = owner.doc(ITEMS, ok.json()["result"])
    assert got["safety_stock"] == "2.5" and got["purchase_factor"] == 12
    assert got["purchase_unit"] == got["stock_unit"] == "個"


def test_api_list_items(prod_engine: Engine, prod_settings: Settings, owner: ErpUser):
    from src.modules.erp.inventory.api import list_items

    company = owner.ready()
    a = _item(owner, code="A1", name="甲", barcode="4710000000000")
    assert owner.verb(ITEMS, _item(owner, code="B1", name="乙"), "archive").status_code == 200
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        cid = ctx.require_workspace().id
        got = list_items(ctx.db, cid)
        assert [i.code for i in got] == ["SHIPPING", "A1"]
        assert str(got[1].item_id) == a and got[1].barcode == "4710000000000"
        assert got[1].item_type == "goods" and got[1].archived is False
        assert [i.code for i in list_items(ctx.db, cid, include_archived=True)] == [
            "SHIPPING",
            "A1",
            "B1",
        ]


def test_archived_supplier_rejected_as_default(owner: ErpUser):
    owner.ready()
    supplier = owner.create_doc("/api/v1/purchasing/suppliers", {"name": "舊供應商"})
    assert owner.verb("/api/v1/purchasing/suppliers", supplier, "archive").status_code == 200
    res = owner.post(ITEMS, {"name": "x", "default_supplier_id": supplier})
    assert error(res) == (422, "supplier_archived")


def test_options_list_ledger_item_types_from_backend(owner: ErpUser):
    """`/erp/options` 另給存貨明細帳可篩選的商品種類：只有有庫存的種類，名稱與商品種類相同，
    每一個都是明細帳接受的值。"""
    owner.ready()
    out = owner.ok(owner.get("/api/v1/erp/options"))
    labels = {o["value"]: o["label"] for o in out["item_types"]}
    ledger_types = [o["value"] for o in out["ledger_item_types"]]
    assert {"goods", "material"} <= set(ledger_types)
    assert not {"bundle", "service"} & set(ledger_types)
    assert set(ledger_types) <= bundles.STOCKED_TYPES
    assert all(o["label"] == labels[o["value"]] for o in out["ledger_item_types"])
    for value in ledger_types:
        res = owner.get(f"/api/v1/inventory/ledger?item_type={value}&format=json")
        assert res.status_code == 200, res.text


def test_options_item_types_carry_stocked_flag(owner: ErpUser):
    """`/erp/options` 的每個商品種類都帶 `stocked`：與後端有庫存種類的定義一致，
    勞務與組合商品為 False，前端不必自己寫死哪些種類沒有庫存。"""
    owner.ready()
    out = owner.ok(owner.get("/api/v1/erp/options"))
    flags = {o["value"]: o["stocked"] for o in out["item_types"]}
    assert flags["goods"] is True and flags["material"] is True
    assert flags["service"] is False and flags["bundle"] is False
    assert all(isinstance(v, bool) and v == (k in bundles.STOCKED_TYPES) for k, v in flags.items())
