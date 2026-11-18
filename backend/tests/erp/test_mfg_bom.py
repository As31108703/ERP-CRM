"""正式模式的製造模組與 BOM（子專案 2 §5.9）：模組啟用、版本與鎖定、循環檢查、商品規則、
展開試算與成本可見性、跨公司的 id、權限，以及 `/erp/options` 的稅別與製造商品種類。"""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.core.problem import Problem
from src.core.tax import TAX_TYPES
from src.platform import commands
from tests.erp.helpers import BOMS, ITEMS, ErpUser, add_member
from tests.prod_helpers import TAX_IDS, error

MANUFACTURING = [
    "inventory",
    "purchasing",
    "sales",
    "manufacturing",
    "crm",
    "accounting",
    "einvoice",
    "channels",
    "logistics",
    "developer",
    "settlement_inbox",
]
NOT_AVAILABLE = "not_available_in_production"
EXPLODE = f"{BOMS}/explode"


def _line(item: str, qty: str = "1", **fields: Any) -> dict[str, Any]:
    return {"component_item_id": item, "qty": qty, **fields}


def _maker(owner: ErpUser, tax_id: str = TAX_IDS[0]) -> str:
    return owner.ready("manufacturing", tax_id)


def _verbs(doc: dict[str, Any]) -> tuple[str | None, list[tuple[str, str]]]:
    nxt = doc["next_action"]["verb"] if doc["next_action"] else None
    return nxt, [(a["verb"], a["label"]) for a in doc["secondary_actions"]]


def test_manufacturing_template_enables_module(
    make_prod_client, client: TestClient, prod_engine: Engine, prod_settings: Settings
):
    prod = make_prod_client()
    templates = {t["id"]: t for t in prod.get("/api/templates").json()["items"]}
    assert templates["manufacturing"]["modules"] == MANUFACTURING
    assert templates["manufacturing"]["module_dependencies"]["manufacturing"] == [
        "inventory",
        "purchasing",
    ]
    owner = ErpUser(prod.app, prod_engine, "owner@example.com")
    _maker(owner)
    assert owner.view()["modules"] == MANUFACTURING
    # 正式模式的 BOM 路由可用
    item = owner.item("成品", item_type="finished")
    part = owner.item("原料", item_type="material")
    res = owner.post(BOMS, {"item_id": item, "lines": [_line(part)]})
    assert res.status_code == 200, res.text
    assert owner.doc(BOMS, res.json()["result"])["status"] == "draft"
    # 模擬版的命令與其餘路由在正式模式一律 404
    for action in ("bom.create", "workOrder.create", "workOrder.complete"):
        with pytest.raises(Problem) as exc:
            commands.require_available(prod_settings, action, "manufacturing")
        assert exc.value.code == NOT_AVAILABLE
    # 模擬版其餘的工單路由（正式版的工單只有 release、complete、close、void）
    for path in (
        "/api/v1/manufacturing/work-orders/x/start",
        "/api/v1/manufacturing/work-orders/x/reserve",
        "/api/v1/manufacturing/work-orders/x/cancel",
    ):
        assert error(prod.post(path, content=b"{}")) == (404, NOT_AVAILABLE)
    # 模擬模式的 bom.create 路由照舊（沒有 Origin 時由模擬版的管線擋下）
    assert error(client.post(BOMS, content=b"{}")) == (403, "origin_invalid")
    # 模擬模式的範本不變
    sim = {t["id"]: t for t in client.get("/api/templates").json()["items"]}
    assert "manufacturing" in sim["manufacturing"]["modules"]
    assert "purchasing" not in sim["manufacturing"]["modules"]


def test_retail_company_has_no_manufacturing(owner: ErpUser):
    owner.ready("retail")
    assert "manufacturing" not in owner.view()["modules"]
    assert error(owner.get(BOMS)) == (403, "module_disabled")
    assert error(owner.post(BOMS, {"item_id": "x", "lines": []})) == (403, "module_disabled")


def test_bom_versions_and_lock(owner: ErpUser, prod_engine: Engine):
    _maker(owner)
    fg = owner.item("成品甲", code="F1", item_type="finished", stock_unit="台")
    part = owner.item("鋼板", code="X1", item_type="material", stock_unit="片")
    other = owner.item("螺絲", code="X2", item_type="material")
    b1 = owner.bom(fg, [_line(part, "2", scrap_pct="5", notes="裁切")], activate=False)
    doc = owner.doc(BOMS, b1)
    assert (doc["version"], doc["status"], doc["status_label"]) == (1, "draft", "草稿")
    assert (doc["item_code"], doc["item_name"], doc["item_unit"]) == ("F1", "成品甲", "台")
    assert doc["base_qty"] == "1"
    [line] = doc["lines"]
    assert (line["code"], line["name"], line["unit"]) == ("X1", "鋼板", "片")
    assert (line["qty"], line["scrap_pct"], line["backflush"], line["notes"]) == (
        "2",
        "5",
        True,
        "裁切",
    )
    assert _verbs(doc) == ("activate", [])
    assert doc["next_action"]["label"] == "啟用"
    # 修改草稿（整份取代明細）
    res = owner.update_doc(
        BOMS,
        b1,
        {"base_qty": "10", "lines": [_line(part, "3"), _line(other, "4", backflush=False)]},
    )
    assert res.status_code == 200, res.text
    doc = owner.doc(BOMS, b1)
    assert doc["base_qty"] == "10"
    assert [(x["code"], x["qty"], x["scrap_pct"], x["backflush"]) for x in doc["lines"]] == [
        ("X1", "3", "0", True),
        ("X2", "4", "0", False),
    ]
    # 啟用後不能修改
    assert owner.verb(BOMS, b1, "activate").status_code == 200
    doc = owner.doc(BOMS, b1)
    assert (doc["status"], doc["status_label"]) == ("active", "使用中")
    assert doc["activated_at"] is not None
    assert _verbs(doc) == (None, [("copy", "複製成新版本"), ("deactivate", "停用")])
    res = owner.update_doc(BOMS, b1, {"notes": "改"})
    assert error(res) == (409, "bom_locked")
    assert "複製成新版本" in res.json()["error"]["message"]
    assert error(owner.verb(BOMS, b1, "activate")) == (409, "doc_status")
    # 複製成新版本：下一版草稿，明細相同
    res = owner.verb(BOMS, b1, "copy")
    assert res.status_code == 200, res.text
    b2 = res.json()["result"]
    doc2 = owner.doc(BOMS, b2)
    assert (doc2["version"], doc2["status"], doc2["base_qty"]) == (2, "draft", "10")
    assert [(x["code"], x["qty"], x["backflush"]) for x in doc2["lines"]] == [
        ("X1", "3", True),
        ("X2", "4", False),
    ]
    # 啟用第 2 版後第 1 版停用
    assert owner.verb(BOMS, b2, "activate").status_code == 200
    doc = owner.doc(BOMS, b1)
    assert (doc["status"], doc["status_label"]) == ("inactive", "停用")
    assert _verbs(doc) == ("activate", [("copy", "複製成新版本")])
    assert owner.doc(BOMS, b2)["status"] == "active"
    # 停用只限使用中
    assert owner.verb(BOMS, b2, "deactivate").status_code == 200
    assert error(owner.verb(BOMS, b2, "deactivate")) == (409, "doc_status")
    # 版本號依序遞增
    b3 = owner.bom(fg, [_line(part)], activate=False)
    assert owner.doc(BOMS, b3)["version"] == 3
    # 清單：新建的在前，可依主件與狀態篩選
    rows = owner.ok(owner.get(f"{BOMS}?item_id={fg}"))["items"]
    assert [(r["version"], r["status"], r["status_label"]) for r in rows] == [
        (3, "draft", "草稿"),
        (2, "inactive", "停用"),
        (1, "inactive", "停用"),
    ]
    assert all(r["item_code"] == "F1" and r["item_name"] == "成品甲" for r in rows)
    assert [r["version"] for r in owner.ok(owner.get(f"{BOMS}?status=draft"))["items"]] == [3]
    page = owner.ok(owner.get(f"{BOMS}?limit=2"))
    assert len(page["items"]) == 2 and page["next_cursor"] is not None
    rest = owner.ok(owner.get(f"{BOMS}?limit=2&cursor={page['next_cursor']}"))
    assert [r["version"] for r in rest["items"]] == [1] and rest["next_cursor"] is None
    assert error(owner.get(f"{BOMS}?status=nope")) == (422, "query_invalid")
    # 修改需要紀錄版本
    assert owner.patch(f"{BOMS}/{b3}", {"notes": "x"}).status_code == 428
    # 稽核紀錄以「BOM」為目標
    with prod_engine.connect() as conn:
        events = conn.execute(
            text("SELECT event FROM audit_log WHERE target_kind = 'mfg_bom' ORDER BY id")
        ).scalars()
        assert {"mfg_bom.create", "mfg_bom.update", "mfg_bom.activate", "mfg_bom.copy"} <= set(
            events
        )


def test_three_level_cycle_path(owner: ErpUser):
    _maker(owner)
    fg = owner.item("成品", code="F", item_type="finished")
    semi = owner.item("半成品", code="S", item_type="semi")
    sub = owner.item("組件", code="X", item_type="semi")
    owner.bom(fg, [_line(semi)])
    owner.bom(semi, [_line(sub)])
    res = owner.post(BOMS, {"item_id": sub, "lines": [_line(fg)]})
    assert error(res) == (422, "bom_cycle")
    body = res.json()["error"]
    assert [p["code"] for p in body["detail"]["path"]] == ["X", "F", "S", "X"]
    assert [p["item_id"] for p in body["detail"]["path"]] == [sub, fg, semi, sub]
    assert "BOM 形成循環" in body["message"]
    assert "X 組件 → F 成品 → S 半成品 → X 組件" in body["message"]


def test_cycle_checked_on_update_and_activate(owner: ErpUser):
    _maker(owner)
    fg = owner.item("成品", code="F", item_type="finished")
    semi = owner.item("半成品", code="S", item_type="semi")
    sub = owner.item("組件", code="X", item_type="semi")
    raw = owner.item("原料", code="M", item_type="material")
    owner.bom(fg, [_line(semi)])
    # 只有使用中的 BOM 構成圖：S → X 還是草稿時，X → F 可以建立
    s_bom = owner.bom(semi, [_line(sub)], activate=False)
    x_bom = owner.bom(sub, [_line(fg)], activate=False)
    assert owner.verb(BOMS, s_bom, "activate").status_code == 200
    # 啟用 X → F 時形成 X → F → S → X
    res = owner.verb(BOMS, x_bom, "activate")
    assert error(res) == (422, "bom_cycle")
    assert [p["code"] for p in res.json()["error"]["detail"]["path"]] == ["X", "F", "S", "X"]
    assert owner.doc(BOMS, x_bom)["status"] == "draft"
    # 修改草稿時也檢查；改成不形成循環的元件就可以啟用
    assert error(owner.update_doc(BOMS, x_bom, {"lines": [_line(semi)]})) == (422, "bom_cycle")
    assert owner.update_doc(BOMS, x_bom, {"lines": [_line(raw)]}).status_code == 200
    assert owner.verb(BOMS, x_bom, "activate").status_code == 200
    # 同主件換版本時不把自己的舊版本算進圖：F 的新版本仍可用 S
    assert owner.bom(fg, [_line(semi), _line(raw)])


def test_bom_item_rules(owner: ErpUser):
    _maker(owner)
    fg = owner.item("成品", item_type="finished")
    raw = owner.item("原料", item_type="material")
    resin = owner.item("樹脂", item_type="material", allow_fraction=True, stock_unit="公斤")
    labor = owner.item("加工", item_type="service")
    kit = owner.item(
        "組合", item_type="bundle", bundle_lines=[{"component_item_id": raw, "qty": "1"}]
    )

    def create(item: str, lines: list[dict[str, Any]]) -> tuple[int, str]:
        return error(owner.post(BOMS, {"item_id": item, "lines": lines}))

    assert create(raw, [_line(resin)]) == (422, "bom_invalid")
    assert create(fg, [_line(labor)]) == (422, "bom_invalid")
    assert create(fg, [_line(kit)]) == (409, "bundle_not_stocked")
    assert create(kit, [_line(raw)]) == (409, "bundle_not_stocked")
    assert create(fg, [_line(raw), _line(raw, "2")]) == (422, "bom_invalid")
    assert create(fg, [_line(fg)]) == (422, "bom_invalid")
    assert create(fg, []) == (422, "bom_invalid")
    assert create(fg, [_line(raw, scrap_pct="100")]) == (422, "bom_invalid")
    assert create(fg, [_line(raw, scrap_pct="-1")]) == (422, "bom_invalid")
    assert create(fg, [_line(raw, scrap_pct="5.123")]) == (422, "bom_invalid")
    assert create(fg, [_line(raw, "0")]) == (422, "quantity_invalid")
    assert create(fg, [_line(raw, "0.5")]) == (422, "quantity_fraction")
    assert create(fg, [{"component_item_id": raw}]) == (422, "bom_invalid")
    assert create(fg, [_line(raw, color="red")]) == (422, "bom_invalid")
    assert error(owner.post(BOMS, {"item_id": fg, "base_qty": "0", "lines": [_line(raw)]})) == (
        422,
        "quantity_invalid",
    )
    ok = owner.post(BOMS, {"item_id": fg, "lines": [_line(resin, "0.5", scrap_pct="99.99")]})
    assert ok.status_code == 200, ok.text
    [line] = owner.doc(BOMS, ok.json()["result"])["lines"]
    assert (line["qty"], line["scrap_pct"], line["unit"]) == ("0.5", "99.99", "公斤")
    # 封存的商品
    old = owner.item("舊料", item_type="material")
    draft = owner.bom(fg, [_line(old)], activate=False)
    assert owner.verb(ITEMS, old, "archive").status_code == 200
    assert create(fg, [_line(old)]) == (409, "item_archived")
    assert error(owner.verb(BOMS, draft, "activate")) == (409, "item_archived")


def test_explode_two_levels_and_cost_visibility(
    erp_app: TestClient, prod_engine: Engine, owner: ErpUser
):
    company = _maker(owner)
    fg = owner.item("成品", code="F", item_type="finished", stock_unit="台")
    semi = owner.item("半成品", code="S", item_type="semi", stock_unit="個")
    steel = owner.item(
        "鋼材", code="X", item_type="material", allow_fraction=True, stock_unit="公斤"
    )
    owner.bom(fg, [_line(semi, "1"), _line(steel, "1")])
    s_bom = owner.bom(semi, [_line(steel, "2")])
    supplier = owner.supplier()
    owner.receive(supplier, steel, "100", 1234)

    out = owner.ok(owner.get(f"{EXPLODE}?item_id={fg}&qty=10"))
    root = out["root"]
    assert (root["code"], root["qty"], root["level"], root["unit"]) == ("F", "10", 0, "台")
    assert root["bom_version"] == 1
    [s_node, x_node] = root["children"]
    assert (s_node["code"], s_node["qty"], s_node["level"]) == ("S", "10", 1)
    assert s_node["bom_id"] == s_bom
    [deep] = s_node["children"]
    assert (deep["code"], deep["qty"], deep["level"], deep["children"]) == ("X", "20", 2, [])
    assert (deep["bom_id"], deep["bom_version"]) == (None, None)
    assert (x_node["code"], x_node["qty"]) == ("X", "10")
    [total] = out["totals"]
    assert (total["code"], total["name"], total["unit"], total["qty"]) == (
        "X",
        "鋼材",
        "公斤",
        "30",
    )
    # 老闆看得到暫估成本：最近進價每公斤 12.34 元 × 30 公斤
    assert total["estimated_minor"] == 30 * 1234
    assert (deep["estimated_unit_cost_minor"], deep["estimated_source"]) == (
        1234,
        "purchase_price",
    )
    assert s_node["estimated_unit_cost_minor"] is None

    # 倉管有 manufacturing:read 但沒有 cost:read：回應中沒有任何 estimated_ 鍵
    keeper = ErpUser(erp_app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, company, "warehouse")
    res = keeper.get(f"{EXPLODE}?item_id={fg}&qty=10")
    assert res.status_code == 200, res.text
    assert "estimated_" not in res.text
    assert res.json()["totals"][0]["qty"] == "30"

    # 沒有使用中 BOM 的商品本身就是葉節點
    leaf = owner.ok(owner.get(f"{EXPLODE}?item_id={steel}&qty=1.5"))
    assert leaf["root"]["children"] == [] and leaf["totals"][0]["qty"] == "1.5"
    assert error(owner.get(f"{EXPLODE}?item_id={fg}&qty=abc")) == (422, "quantity_invalid")
    assert error(owner.get(f"{EXPLODE}?item_id={fg}&qty=1.5")) == (422, "quantity_fraction")
    assert error(owner.get(f"{EXPLODE}?item_id=nope&qty=1")) == (404, "record_missing")


def test_explode_rejects_absurd_quantities(owner: ErpUser):
    """極大的數量（逐階相乘超出數量範圍）或位數過多的數量回 422 quantity_invalid，不是 500。"""
    _maker(owner)
    fg = owner.item("成品", item_type="finished")
    semi = owner.item("半成品", item_type="semi", allow_fraction=True)
    steel = owner.item("鋼材", item_type="material", allow_fraction=True)
    owner.bom(fg, [_line(semi, "1000")], base_qty="0.0001")
    owner.bom(semi, [_line(steel, "1000")], base_qty="0.0001")
    # 第一階 1 × 1000 ÷ 0.0001 = 10^7 可以；第二階 10^14 超出 NUMERIC(18,4)
    for qty in ("1", "99999999999999"):
        res = owner.get(f"{EXPLODE}?item_id={fg}&qty={qty}")
        assert error(res) == (422, "quantity_invalid"), res.text
    for qty in ("1" + "0" * 40, "0." + "0" * 40 + "1", "1e99999", "9" * 5000):
        res = owner.get(f"{EXPLODE}?item_id={fg}&qty={qty}")
        assert error(res) == (422, "quantity_invalid"), res.text
    # 一般的數量照常展開
    out = owner.ok(owner.get(f"{EXPLODE}?item_id={semi}&qty=0.001"))
    assert out["totals"][0]["qty"] == "10000"


def test_cross_company_components_hidden(erp_app: TestClient, prod_engine: Engine, owner: ErpUser):
    _maker(owner, TAX_IDS[0])
    other = ErpUser(erp_app.app, prod_engine, "other@example.com")
    _maker(other, TAX_IDS[1])
    secret = other.item("乙公司機密原料", item_type="material")
    their_fg = other.item("乙公司成品", item_type="finished")
    their_bom = other.bom(their_fg, [_line(secret)])

    fg = owner.item("成品", item_type="finished")
    res = owner.post(BOMS, {"item_id": fg, "lines": [_line(secret)]})
    assert error(res) == (404, "record_missing")
    assert "機密" not in res.text
    res = owner.post(BOMS, {"item_id": their_fg, "lines": [_line(fg)]})
    assert error(res) == (404, "record_missing")
    assert "乙公司" not in res.text
    res = owner.get(f"{BOMS}/{their_bom}")
    assert error(res) == (404, "record_missing")
    assert "乙公司" not in res.text
    assert error(owner.post(f"{BOMS}/{their_bom}/copy", {}, record_version=1)) == (
        404,
        "record_missing",
    )
    assert error(owner.get(f"{EXPLODE}?item_id={their_fg}&qty=1")) == (404, "record_missing")
    assert owner.ok(owner.get(BOMS))["items"] == []


def test_permissions(make_prod_client, prod_engine: Engine):
    """自架版（可以直接指派記帳士）：業務不能讀寫 BOM、倉管可以寫、記帳士只能讀。"""
    app = make_prod_client()
    owner = ErpUser(app.app, prod_engine, "owner@example.com")
    company = _maker(owner)
    fg = owner.item("成品", item_type="finished")
    raw = owner.item("原料", item_type="material")
    body = {"item_id": fg, "lines": [_line(raw)]}

    sales = ErpUser(app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, company, "sales")
    assert sales.post(BOMS, body).status_code == 403
    assert sales.get(BOMS).status_code == 403

    keeper = ErpUser(app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, company, "warehouse")
    bom = keeper.bom(fg, [_line(raw)])
    assert _verbs(keeper.doc(BOMS, bom)) == (
        None,
        [("copy", "複製成新版本"), ("deactivate", "停用")],
    )

    bookkeeper = ErpUser(app.app, prod_engine, "bk@example.com")
    add_member(prod_engine, bookkeeper, company, "bookkeeper")
    doc = bookkeeper.doc(BOMS, bom)
    # 動作依身分過濾：記帳士沒有 manufacturing:write，沒有任何動作
    assert _verbs(doc) == (None, [])
    assert [r["id"] for r in bookkeeper.ok(bookkeeper.get(BOMS))["items"]] == [bom]
    assert bookkeeper.post(BOMS, body).status_code == 403
    assert (
        bookkeeper.post(f"{BOMS}/{bom}/copy", {}, record_version=doc["row_version"]).status_code
        == 403
    )


def test_options_tax_types_and_manufacturing_item_types(
    erp_app: TestClient, prod_engine: Engine, owner: ErpUser
):
    _maker(owner)
    out = owner.ok(owner.get("/api/v1/erp/options"))
    values = [o["value"] for o in out["item_types"]]
    assert {"semi", "finished"} <= set(values)
    assert {"semi", "finished"} <= {o["value"] for o in out["ledger_item_types"]}
    assert out["tax_types"] == [
        {"value": "taxable", "label": "應稅"},
        {"value": "zero_rated", "label": "零稅率"},
        {"value": "exempt", "label": "免稅"},
    ]
    assert tuple(o["value"] for o in out["tax_types"]) == TAX_TYPES
    # 每個稅別都是商品接受的值
    for tax in TAX_TYPES:
        assert owner.post(ITEMS, {"name": f"稅別 {tax}", "tax_type": tax}).status_code == 200
    # 零售公司沒有製造模組：沒有半成品、製成品，稅別相同
    shop = ErpUser(erp_app.app, prod_engine, "shop@example.com")
    shop.ready("retail", TAX_IDS[1])
    out = shop.ok(shop.get("/api/v1/erp/options"))
    assert not {"semi", "finished"} & {o["value"] for o in out["item_types"]}
    assert [o["value"] for o in out["tax_types"]] == list(TAX_TYPES)
