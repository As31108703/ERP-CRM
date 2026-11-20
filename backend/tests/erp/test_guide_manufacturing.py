"""正式模式製造公司的新手引導（子專案 2 第二段 Task 9）：設定步驟多出「建立原料與成品」的判定與
「建立並啟用一個 BOM」，第二段多一條「完成一張工單」；零售公司的步驟與流程不變。

判定直接查詢資料表的目前狀態（商品型別與封存、BOM 狀態、工單狀態、進貨單明細的商品型別）。
"""

from typing import Any

from tests.erp.helpers import BOMS, ITEMS, WORK_ORDERS, ErpUser
from tests.prod_helpers import COMPANY

GUIDE = "/api/v1/guide"


def _guide(owner: ErpUser) -> dict[str, Any]:
    return owner.ok(owner.get(GUIDE))


def _ids(guide: dict[str, Any], stage: str) -> list[str]:
    return [s["id"] for s in guide["steps"] if s["stage"] == stage]


def _step(guide: dict[str, Any], step_id: str) -> dict[str, Any]:
    return next(s for s in guide["steps"] if s["id"] == step_id)


def _profile_invite_customer(owner: ErpUser) -> None:
    assert owner.patch(COMPANY, {"name": "甲工廠"}).status_code == 200
    body = {"email": "w@example.com", "roles": ["warehouse"]}
    res = owner.post(f"{COMPANY}/members/invite", body)
    assert res.status_code == 200, res.text
    owner.create_customer("客戶甲")


def _accounting_setup(owner: ErpUser) -> None:
    """完成會計的兩個設定步驟：新增銀行帳戶、選「沒有期初餘額」（子專案 3 Task 23）。"""
    body = {"bank_code": "012", "account_no": "1234-5678-9012", "display_name": "活存"}
    res = owner.post("/api/v1/accounting/bank-accounts", body)
    assert res.status_code == 200, res.text
    res = owner.post("/api/v1/accounting/opening/skip", {})
    assert res.status_code == 200, res.text


def _setup(owner: ErpUser) -> dict[str, str]:
    """完成製造公司的設定步驟，回傳（原料、成品、供應商、BOM）。"""
    owner.ready("manufacturing")
    _profile_invite_customer(owner)
    x = owner.item("鋼料", code="X1", item_type="material", stock_unit="公斤")
    f = owner.item("置物架", code="F1", item_type="finished")
    supplier = owner.supplier("鋼材行")
    bom = owner.bom(f, [{"component_item_id": x, "qty": "2", "backflush": True}])
    _accounting_setup(owner)
    return {"x": x, "f": f, "supplier": supplier, "bom": bom}


def test_manufacturing_setup_steps(owner: ErpUser):
    owner.ready("manufacturing")
    guide = _guide(owner)
    assert guide["stage"] == "setup"
    assert [s["id"] for s in guide["steps"]] == [
        "workspace",
        "company-profile",
        "migration",
        "invite",
        "customer",
        "item",
        "supplier",
        "bom",
        "acc_bank",
        "acc_opening",
    ]
    item_step = _step(guide, "item")
    assert (item_step["module"], item_step["kind"], item_step["title"]) == (
        "inventory",
        "erp-items",
        "建立原料與成品",
    )
    bom_step = _step(guide, "bom")
    assert (bom_step["module"], bom_step["kind"], bom_step["title"]) == (
        "manufacturing",
        "erp-mfg-boms",
        "建立並啟用一個 BOM",
    )

    _profile_invite_customer(owner)
    assert _guide(owner)["current"] == "item"
    # 只建原料：還不算完成
    x = owner.item("鋼料", code="X1", item_type="material", stock_unit="公斤")
    assert _guide(owner)["current"] == "item"
    # 已封存的成品不算
    old = owner.item("舊款置物架", code="F0", item_type="finished")
    version = owner.ok(owner.get(f"{ITEMS}/{old}"))["row_version"]
    res = owner.post(f"{ITEMS}/{old}/archive", {}, record_version=version)
    assert res.status_code == 200, res.text
    assert _guide(owner)["current"] == "item"
    f = owner.item("置物架", code="F1", item_type="finished")
    assert _guide(owner)["current"] == "supplier"
    owner.supplier("鋼材行")
    assert _guide(owner)["current"] == "bom"

    # BOM 建立但還沒啟用：未完成
    bom = owner.bom(f, [{"component_item_id": x, "qty": "2"}], activate=False)
    assert _guide(owner)["current"] == "bom"
    assert owner.verb(BOMS, bom, "activate").status_code == 200
    assert _guide(owner)["current"] == "acc_bank"
    _accounting_setup(owner)
    guide = _guide(owner)
    assert guide["stage"] == "choose"
    assert (guide["setup_done"], guide["setup_total"]) == (10, 10)
    # 電子發票的「開通電子發票」流程（子專案 4，裁定 R-19）
    assert [f["id"] for f in guide["available_flows"]] == [
        "customer-order",
        "work-order",
        "einvoice-setup",
        "channel-connect",
    ]
    assert guide["available_flows"][1]["title"] == "完成一張工單"
    # 停用之後沒有使用中的 BOM：回到未完成
    assert owner.verb(BOMS, bom, "deactivate").status_code == 200
    assert _guide(owner)["current"] == "bom"


def test_work_order_flow(owner: ErpUser):
    ids = _setup(owner)
    guide = owner.ok(owner.post(f"{GUIDE}/flow", {"flow": "work-order"}))
    assert (guide["stage"], guide["flow"]) == ("flow", "work-order")
    assert _ids(guide, "flow") == ["wo", "material-receipt", "fg"]
    assert [_step(guide, s)["kind"] for s in ("wo", "material-receipt", "fg")] == [
        "erp-mfg-work-orders",
        "erp-pur-receipts",
        "erp-mfg-fg-receipts",
    ]
    assert guide["current"] == "wo"

    # 草稿工單不算；下達後才算
    wo = owner.work_order(ids["f"], "3", release=False)
    assert _guide(owner)["current"] == "wo"
    assert owner.verb(WORK_ORDERS, wo, "release").status_code == 200
    assert _guide(owner)["current"] == "material-receipt"

    # 進貨的不是原料（成品）不算；進一項原料後才算
    owner.receive(ids["supplier"], ids["f"], "1", 100)
    assert _guide(owner)["current"] == "material-receipt"
    owner.receive(ids["supplier"], ids["x"], "10", 5000)
    assert _guide(owner)["current"] == "fg"

    # 部分完工：工單還沒完工，這一步未完成
    owner.fg_receipt(wo, "1", hours="1")
    guide = _guide(owner)
    assert (guide["stage"], guide["current"]) == ("flow", "fg")
    owner.fg_receipt(wo, "2", hours="2")
    assert owner.doc(WORK_ORDERS, wo)["status"] == "completed"
    guide = _guide(owner)
    assert (guide["stage"], guide["current"]) == ("done", None)
    assert (guide["flow_done"], guide["flow_total"]) == (3, 3)
    assert owner.post(f"{GUIDE}/finish").json()["mode"] == "full"


def test_work_order_flow_ignores_voided_work_order(owner: ErpUser):
    ids = _setup(owner)
    owner.ok(owner.post(f"{GUIDE}/flow", {"flow": "work-order"}))
    wo = owner.work_order(ids["f"], "3")
    assert _guide(owner)["current"] == "material-receipt"
    assert owner.verb(WORK_ORDERS, wo, "void", {"reason": "開錯了"}).status_code == 200
    assert _guide(owner)["current"] == "wo"


def test_retail_unchanged(owner: ErpUser):
    owner.ready()
    guide = _guide(owner)
    assert [s["id"] for s in guide["steps"]] == [
        "workspace",
        "company-profile",
        "migration",
        "invite",
        "customer",
        "item",
        "supplier",
        "acc_bank",
        "acc_opening",
    ]
    assert _step(guide, "item")["title"] == "建立第一項商品"
    _profile_invite_customer(owner)
    # 零售公司只要有一項商品（不分原料或成品）就算完成
    owner.item("茉莉綠茶")
    owner.supplier("茶葉行")
    _accounting_setup(owner)
    guide = _guide(owner)
    assert guide["stage"] == "choose"
    assert [f["id"] for f in guide["available_flows"]] == [
        "retail-store",
        "customer-order",
        "einvoice-setup",
        "channel-connect",
    ]
