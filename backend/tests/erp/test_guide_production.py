"""正式模式的新手引導（子專案 2 §5.15）：零售範本的開店設定、兩條業務流程與月底成本結算提示。

判定直接查詢單據的目前狀態（不建快照）；模擬模式的流程與步驟不受影響。
"""

import csv
import io
from datetime import timedelta
from typing import Any

import pytest

from src.core import clock
from src.modules.guide import flows
from src.platform.events import TAIPEI
from tests.erp.helpers import ORDERS, QUOTES, RECEIPTS, SALES_ORDERS, ErpUser
from tests.prod_helpers import COMPANY

GUIDE = "/api/v1/guide"
SALE_HEADER = ["日期", "條碼", "數量", "含稅金額", "發票號碼", "付款方式"]
BARCODE = "4710000000017"


def _guide(owner: ErpUser) -> dict[str, Any]:
    return owner.ok(owner.get(GUIDE))


def _ids(guide: dict[str, Any], stage: str) -> list[str]:
    return [s["id"] for s in guide["steps"] if s["stage"] == stage]


def _today() -> str:
    return clock.utcnow().astimezone(TAIPEI).date().isoformat()


def _accounting_setup(owner: ErpUser) -> None:
    """完成會計的兩個設定步驟：新增銀行帳戶、選「沒有期初餘額」（子專案 3 Task 23）。"""
    body = {"bank_code": "012", "account_no": "1234-5678-9012", "display_name": "活存"}
    res = owner.post("/api/v1/accounting/bank-accounts", body)
    assert res.status_code == 200, res.text
    res = owner.post("/api/v1/accounting/opening/skip", {})
    assert res.status_code == 200, res.text


def _setup(owner: ErpUser) -> tuple[str, str, str]:
    """完成零售範本的七個設定步驟，回傳（商品、供應商、客戶）。"""
    owner.ready()
    assert owner.patch(COMPANY, {"name": "甲商行"}).status_code == 200
    res = owner.post(f"{COMPANY}/members/invite", {"email": "s@example.com", "roles": ["sales"]})
    assert res.status_code == 200, res.text
    customer = owner.create_customer("客戶甲")
    item = owner.item("茉莉綠茶", barcode=BARCODE, sale_price_minor=5000)
    supplier = owner.supplier("茶葉行")
    _accounting_setup(owner)
    return item, supplier, customer


def _choose(owner: ErpUser, flow: str) -> dict[str, Any]:
    return owner.ok(owner.post(f"{GUIDE}/flow", {"flow": flow}))


def test_retail_setup_and_flows(owner: ErpUser):
    owner.ready()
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
        "acc_bank",
        "acc_opening",
    ]
    item_step = next(s for s in guide["steps"] if s["id"] == "item")
    assert (item_step["module"], item_step["title"]) == ("inventory", "建立第一項商品")
    supplier_step = next(s for s in guide["steps"] if s["id"] == "supplier")
    assert (supplier_step["module"], supplier_step["title"]) == ("purchasing", "建立第一家供應商")

    assert owner.patch(COMPANY, {"name": "甲商行"}).status_code == 200
    res = owner.post(f"{COMPANY}/members/invite", {"email": "s@example.com", "roles": ["sales"]})
    assert res.status_code == 200, res.text
    owner.create_customer("客戶甲")
    # 勞務不算「第一項商品」
    owner.item("安裝服務", item_type="service")
    assert _guide(owner)["current"] == "item"
    item = owner.item("茉莉綠茶", barcode=BARCODE, sale_price_minor=5000)
    assert _guide(owner)["current"] == "supplier"
    supplier = owner.supplier("茶葉行")
    assert _guide(owner)["current"] == "acc_bank"
    _accounting_setup(owner)

    guide = _guide(owner)
    assert guide["stage"] == "choose"
    # 含已完成的「建立公司」
    assert (guide["setup_done"], guide["setup_total"]) == (9, 9)
    # 電子發票的「開通電子發票」流程（子專案 4，裁定 R-19）
    assert [f["id"] for f in guide["available_flows"]] == [
        "retail-store",
        "customer-order",
        "einvoice-setup",
        "channel-connect",
    ]
    assert guide["available_flows"][0]["title"] == "完成一次進貨與門市銷售"

    guide = _choose(owner, "retail-store")
    assert (guide["stage"], guide["flow"]) == ("flow", "retail-store")
    assert _ids(guide, "flow") == ["po", "receipt", "store-sale"]
    assert guide["current"] == "po"
    # 門市銷售步驟附範例檔連結
    sale_step = next(s for s in guide["steps"] if s["id"] == "store-sale")
    assert sale_step["sample"] == "/api/v1/retail/store-sales/sample.csv"
    assert "sample" not in next(s for s in guide["steps"] if s["id"] == "po")

    po = owner.create_doc(
        ORDERS,
        {
            "supplier_id": supplier,
            "lines": [{"item_id": item, "qty": "10", "unit_price_minor": 3000}],
        },
    )
    # 草稿不算完成
    assert _guide(owner)["current"] == "po"
    assert owner.verb(ORDERS, po, "confirm").status_code == 200
    assert _guide(owner)["current"] == "receipt"

    receipt = owner.create_doc(RECEIPTS, {"source_kind": "pur_order", "source_id": po})
    assert _guide(owner)["current"] == "receipt"
    assert owner.verb(RECEIPTS, receipt, "post").status_code == 200
    guide = _guide(owner)
    assert guide["current"] == "store-sale"
    # 採購單已全部到貨（狀態往後推進）仍算「已確認以後」
    assert all(s["done"] for s in guide["steps"] if s["id"] in ("po", "receipt"))

    store = owner.warehouse("中山店", kind="store")
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\r\n").writerows(
        [SALE_HEADER, [_today(), BARCODE, "2", "100", "", "cash"]]
    )
    batch = owner.upload_import(
        "store_sale",
        buf.getvalue().encode("utf-8-sig"),
        {"warehouse_id": store, "key_type": "barcode"},
    )
    res = owner.import_verb(batch, "confirm")
    assert res.status_code == 200, res.text
    guide = _guide(owner)
    assert (guide["stage"], guide["current"]) == ("done", None)
    assert (guide["flow_done"], guide["flow_total"]) == (3, 3)
    assert owner.post(f"{GUIDE}/finish").json()["mode"] == "full"


def test_retail_flow_ignores_voided_documents(owner: ErpUser):
    item, supplier, _ = _setup(owner)
    _choose(owner, "retail-store")
    po = owner.create_doc(
        ORDERS,
        {
            "supplier_id": supplier,
            "lines": [{"item_id": item, "qty": "1", "unit_price_minor": 3000}],
        },
    )
    assert owner.verb(ORDERS, po, "confirm").status_code == 200
    assert _guide(owner)["current"] == "receipt"
    assert owner.verb(ORDERS, po, "void", {"reason": "下錯單"}).status_code == 200
    # 判定看單據目前的狀態：作廢之後這一步回到未完成
    assert _guide(owner)["current"] == "po"


def test_customer_order_flow_requires_full_shipment(owner: ErpUser):
    item, supplier, customer = _setup(owner)
    owner.receive(supplier, item, "10", 3000)
    guide = _choose(owner, "customer-order")
    assert _ids(guide, "flow") == ["quote", "order", "ship"]
    assert guide["current"] == "quote"

    valid = (clock.utcnow().astimezone(TAIPEI).date() + timedelta(days=30)).isoformat()
    quote = owner.create_doc(
        QUOTES,
        {
            "customer_id": customer,
            "valid_until": valid,
            "lines": [{"item_id": item, "qty": "4", "unit_price_minor": 5000}],
        },
    )
    assert _guide(owner)["current"] == "quote"
    assert owner.verb(QUOTES, quote, "send").status_code == 200
    assert _guide(owner)["current"] == "order"
    assert owner.verb(QUOTES, quote, "accept").status_code == 200
    res = owner.verb(QUOTES, quote, "to_order")
    assert res.status_code == 200, res.text
    order = res.json()["result"]
    # 報價轉成訂單後狀態往後推進，仍算「已送出以後」
    assert _guide(owner)["current"] == "order"
    assert owner.verb(SALES_ORDERS, order, "confirm").status_code == 200
    assert _guide(owner)["current"] == "ship"

    [line] = owner.doc(SALES_ORDERS, order)["lines"]
    owner.ship(order, {line["id"]: "1"})
    guide = _guide(owner)
    # 出貨單已過帳，但訂單還沒全部出貨
    assert (guide["stage"], guide["current"]) == ("flow", "ship")
    owner.ship(order)
    guide = _guide(owner)
    assert (guide["stage"], guide["current"]) == ("done", None)
    assert owner.doc(SALES_ORDERS, order)["status"] == "shipped"


def test_cost_close_hint(owner: ErpUser, monkeypatch: pytest.MonkeyPatch):
    owner.ready()
    opening = owner.opening_date()
    yyyymm = opening[:7].replace("-", "")
    guide = _guide(owner)
    # 開帳當月還沒過完：不提示
    assert guide["cost_close_hint"] is False
    real = clock.utcnow()
    monkeypatch.setattr(clock, "utcnow", lambda: real + timedelta(days=40))
    # 工作階段在一個多月後已過期，重新登入
    owner.login()
    guide = _guide(owner)
    assert guide["cost_close_hint"] is True
    # 只是提示，不列入引導的步驟
    assert all(s["id"] != "cost-close" for s in guide["steps"])
    res = owner.close_month(yyyymm)
    assert res.status_code == 200, res.text
    assert _guide(owner)["cost_close_hint"] is False
    # 引導結束（完整模式）後也照樣提示
    assert owner.post(f"{GUIDE}/skip").json()["mode"] == "full"
    assert owner.reopen_month(yyyymm).status_code == 200
    assert _guide(owner)["cost_close_hint"] is True


def test_simulation_flows_unchanged():
    """模擬模式的流程與設定步驟沒有變；正式模式的流程另外宣告，模組由命令表推導。"""
    assert list(flows.FLOWS) == ["sales", "service", "manufacturing"]
    assert [s.id for s in flows.SETUP_STEPS] == [
        "customer",
        "fund-business",
        "receive",
        "buyer",
        "fund-buyer",
        "case",
        "bom",
    ]
    assert list(flows.PRODUCTION_FLOWS) == [
        "retail-store",
        "customer-order",
        "work-order",
        "einvoice-setup",
        "channel-connect",
    ]
    retail = flows.PRODUCTION_FLOWS["retail-store"]
    assert retail.modules == ("inventory", "purchasing", "retail")
    assert retail.setup == ("item", "supplier")
    assert [(s.id, s.action, s.module) for s in retail.steps] == [
        ("po", "po.confirm", "purchasing"),
        ("receipt", "receipt.post", "purchasing"),
        ("store-sale", "import.store_sale.confirm", "retail"),
    ]
    order = flows.PRODUCTION_FLOWS["customer-order"]
    assert order.modules == ("inventory", "sales")
    assert order.setup == ("item", "customer")
    assert [(s.id, s.action, s.module) for s in order.steps] == [
        ("quote", "sales_quote.send", "sales"),
        ("order", "sales_order.confirm", "sales"),
        ("ship", "shipment.post", "sales"),
    ]
