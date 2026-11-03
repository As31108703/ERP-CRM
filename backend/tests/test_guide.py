"""新手引導：依範本推導的設定與流程步驟、寬鬆完成判定、偏好寫入（skip、restart、flow、finish）。"""

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, text

from src.core import clock
from src.modules.guide import service as guide_service
from src.modules.guide.evaluate import evaluate
from src.modules.guide.flows import FLOWS, SETUP_STEPS, module_of
from tests.helpers import ApiClient, wallet_of

GUIDE = "/api/v1/guide"
WALLETS = "/api/v1/wallets"
PRODUCTS = "/api/v1/inventory/products"
ORDERS = "/api/v1/sales/orders"
CRM = "/api/v1/crm"
QUOTES = "/api/v1/crm/quotes"
SERVICES = "/api/v1/services"
BOMS = "/api/v1/manufacturing/boms"
WORK_ORDERS = "/api/v1/manufacturing/work-orders"
EXPORT = "/api/v1/backup/export"
IMPORT = "/api/v1/backup/import"
# 前端 lib/records 的紀錄種類
KINDS = {"customer", "wallet", "product", "order", "case", "quote", "service", "bom", "workOrder"}


def _error(r) -> tuple[int, str]:
    return r.status_code, r.json()["error"]["code"]


def _guide(api: ApiClient) -> dict[str, Any]:
    r = api.get(GUIDE)
    assert r.status_code == 200, r.text
    return r.json()


def _post(api: ApiClient, action: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    return api.ok("POST", f"{GUIDE}/{action}", body)


def _ids(g: dict[str, Any], stage: str | None = None) -> list[str]:
    return [s["id"] for s in g["steps"] if stage is None or s["stage"] == stage]


def _done(g: dict[str, Any]) -> dict[str, bool]:
    return {s["id"]: s["done"] for s in g["steps"]}


def _version(api: ApiClient) -> int:
    return api.state()["version"]


def _result(api: ApiClient, method: str, path: str, body: dict[str, Any] | None = None) -> str:
    return api.ok(method, path, body)["result"]


# --- 以一般模組端點完成各步（名稱、金額、數量皆為測試自訂值） -----------------------------


def _fund(api: ApiClient, kind_or_id: str, amount: int) -> None:
    wallet_id = kind_or_id
    if kind_or_id in ("business", "buyer"):
        wallet_id = wallet_of(api.snapshot(), kind_or_id)["id"]
    api.ok("POST", f"{WALLETS}/{wallet_id}/fund", {"amount_minor": amount})


def _product(api: ApiClient, name: str, sku: str, price: int, cost: int) -> str:
    body = {"name": name, "sku": sku, "price_minor": price, "cost_minor": cost}
    return _result(api, "POST", PRODUCTS, body)


def _receive(api: ApiClient, product_id: str, quantity: int) -> None:
    api.ok("POST", f"{PRODUCTS}/{product_id}/receive", {"quantity": quantity})


def _buyer(api: ApiClient, name: str = "測試用買家甲") -> str:
    return _result(api, "POST", WALLETS, {"name": name, "kind": "buyer"})


def _order(api: ApiClient, buyer: str, product_id: str, quantity: int) -> str:
    body = {"buyer_wallet_id": buyer, "lines": [{"product_id": product_id, "quantity": quantity}]}
    return _result(api, "POST", ORDERS, body)


def _order_row(api: ApiClient, order_id: str) -> dict[str, Any]:
    return next(o for o in api.snapshot()["orders"] if o["id"] == order_id)


def _pay(api: ApiClient, order_id: str) -> None:
    total = _order_row(api, order_id)["total_minor"]
    api.ok("POST", f"{ORDERS}/{order_id}/pay", {"amount_minor": total})


def _ship(api: ApiClient, order_id: str) -> None:
    lines = [
        {"line_id": line["id"], "quantity": line["quantity"]}
        for line in _order_row(api, order_id)["lines"]
    ]
    api.ok("POST", f"{ORDERS}/{order_id}/ship", {"lines": lines})


def _customer(api: ApiClient) -> str:
    return _result(api, "POST", f"{CRM}/customers", {"name": "測試客戶乙"})


def _case(api: ApiClient, customer_id: str) -> str:
    body = {"title": "測試案件丙", "customer_id": customer_id, "status": "open"}
    return _result(api, "POST", f"{CRM}/cases", body)


def _bom(api: ApiClient, finished: str, material: str) -> str:
    body = {"product_id": finished, "components": [{"product_id": material, "quantity": 3}]}
    return _result(api, "POST", BOMS, body)


def _general_setup(api: ApiClient) -> dict[str, str]:
    """general 範本：依第一段順序完成全部設定步驟，回傳後續流程要用的識別碼。"""
    api.setup("general")
    customer = _customer(api)
    _fund(api, "business", 200_000)
    material = _product(api, "測試材料", "T-MAT-01", 500, 400)
    _receive(api, material, 9)
    buyer = _buyer(api)
    _fund(api, buyer, 500_000)
    case = _case(api, customer)
    finished = _product(api, "測試成品", "T-FG-01", 6_000, 0)
    _bom(api, finished, material)
    return {"customer": customer, "buyer": buyer, "case": case, "material": material}


# --- 資料定義 -------------------------------------------------------------------------------


def test_flow_data_derived_from_authoritative_keys() -> None:
    setup_ids = {s.id for s in SETUP_STEPS}
    for step in SETUP_STEPS:
        assert step.module == module_of(step.action)
        assert step.kind in KINDS
        assert step.title and step.body
    assert list(FLOWS) == ["sales", "service", "manufacturing"]
    for flow in FLOWS.values():
        assert set(flow.setup) <= setup_ids
        assert len({s.id for s in flow.steps}) == len(flow.steps)
        for step in flow.steps:
            assert step.module == module_of(step.action)
            assert step.kind in KINDS
        # 設定步驟屬於流程需要的模組（wallets 為 sales、services、manufacturing 的相依模組）
        for sid in flow.setup:
            module = next(s.module for s in SETUP_STEPS if s.id == sid)
            assert module in (*flow.modules, "wallets")


# --- 新工作區與舊工作區 -----------------------------------------------------------------------


def test_new_workspace_starts_guided(api: ApiClient) -> None:
    api.setup("retail")
    g = _guide(api)
    assert g["mode"] == "guided"
    assert g["stage"] == "setup"
    assert g["steps"][0]["id"] == "workspace"
    assert g["steps"][0]["done"] is True
    assert g["steps"][0]["stage"] == "setup"
    assert [f["id"] for f in g["available_flows"]] == ["sales"]
    assert g["available_flows"][0]["title"] == FLOWS["sales"].title
    assert g["available_flows"][0]["modules"] == list(FLOWS["sales"].modules)
    assert g["flow"] == "sales"
    assert g["setup_total"] == 1 + len(FLOWS["sales"].setup) == 5
    assert g["setup_done"] == 1
    assert g["flow_total"] == 3
    assert g["flow_done"] == 0
    assert _ids(g, "setup") == ["workspace", "fund-business", "receive", "buyer", "fund-buyer"]
    assert _ids(g, "flow") == ["order", "pay", "ship"]
    assert g["current"] == "fund-business"
    for s in g["steps"]:
        assert set(s) == {"id", "stage", "title", "body", "module", "kind", "done"}


def test_preexisting_workspace_is_full(api: ApiClient, db_engine: Engine) -> None:
    api.setup("retail")
    with db_engine.begin() as conn:
        conn.execute(text("DELETE FROM guide_state"))
    g = _guide(api)
    assert g["mode"] == "full"
    assert g["steps"] == []
    assert g["current"] is None


@pytest.mark.parametrize(
    ("industry", "modules", "no_state"),
    [
        ("retail", None, False),
        ("general", None, True),
        ("general", ["crm"], False),
    ],
)
def test_full_mode_view_skips_snapshot(
    api: ApiClient,
    db_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    industry: str,
    modules: list[str] | None,
    no_state: bool,
) -> None:
    """完整模式（或沒有引導狀態）只看已啟用模組，不建整份快照；內容與以快照判定的結果完全相同。"""
    api.setup(industry, modules=modules)
    _post(api, "skip")
    if no_state:
        with db_engine.begin() as conn:
            conn.execute(text("DELETE FROM guide_state"))
    expected = evaluate(api.snapshot(), None)

    def no_snapshot(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("完整模式不應建立工作區快照")

    monkeypatch.setattr(guide_service, "snapshot", no_snapshot)
    assert _guide(api) == expected
    assert expected["mode"] == "full"


def test_guide_requires_workspace(api: ApiClient) -> None:
    assert _error(api.get(GUIDE)) == (409, "workspace_missing")
    assert _error(api.mutate("POST", f"{GUIDE}/skip")) == (409, "workspace_missing")


def test_seed_data_does_not_complete_steps(api: ApiClient) -> None:
    api.setup("general")
    ws = api.snapshot()
    # 種子資料已經有商品、錢包、客戶與案件
    assert ws["products"] and ws["wallets"] and ws["customers"] and ws["cases"]
    g = _guide(api)
    done = _done(g)
    assert done.pop("workspace") is True
    assert done and not any(done.values())
    assert g["current"] == "customer"


# --- 零售：完整走一次 ---------------------------------------------------------------------------


def test_retail_full_run_unlocks(api: ApiClient) -> None:
    api.setup("retail")
    version = _version(api)

    def command(fn, *args) -> Any:
        nonlocal version
        out = fn(*args)
        version += 1
        assert _version(api) == version
        return out

    def check(current: str | None, stage: str) -> dict[str, Any]:
        g = _guide(api)
        assert g["current"] == current, g
        assert g["stage"] == stage
        assert _version(api) == version
        return g

    check("fund-business", "setup")
    command(_fund, api, "business", 80_000)
    check("receive", "setup")
    product = command(_product, api, "測試保溫瓶", "T-BOTTLE", 12_000, 7_000)
    check("receive", "setup")
    command(_receive, api, product, 4)
    check("buyer", "setup")
    buyer = command(_buyer, api)
    check("fund-buyer", "setup")
    command(_fund, api, buyer, 100_000)
    g = check("order", "flow")
    assert g["flow"] == "sales"
    assert g["setup_done"] == g["setup_total"] == 5
    order = command(_order, api, buyer, product, 3)
    check("pay", "flow")
    command(_pay, api, order)
    check("ship", "flow")
    command(_ship, api, order)
    g = check(None, "done")
    assert g["flow_done"] == g["flow_total"] == 3
    assert all(s["done"] for s in g["steps"])

    finished = _post(api, "finish")
    assert finished["mode"] == "full"
    assert finished["steps"] == []
    assert _version(api) == version
    assert _guide(api)["mode"] == "full"


def test_steps_must_be_in_order(api: ApiClient) -> None:
    api.setup("retail")
    product = _product(api, "測試帆布包", "T-BAG", 9_000, 3_000)
    # 重新開啟前就先進貨，讓之後能先建訂單；這些舊資料不算進新的引導
    _fund(api, "business", 50_000)
    _receive(api, product, 5)
    _post(api, "restart")
    buyer = wallet_of(api.snapshot(), "buyer")["id"]
    _order(api, buyer, product, 1)
    g = _guide(api)
    assert g["current"] == "fund-business"
    assert _done(g)["order"] is False

    _fund(api, "business", 20_000)
    _receive(api, product, 2)
    assert _done(_guide(api))["order"] is False
    own_buyer = _buyer(api)
    _fund(api, own_buyer, 30_000)
    # 前面都完成後，先前建立的訂單才讓 order 這一步算完成
    g = _guide(api)
    assert _done(g)["order"] is True
    assert g["current"] == "pay"


def test_extra_actions_do_not_break_progress(api: ApiClient) -> None:
    api.setup("retail")
    _fund(api, "business", 80_000)
    product = _product(api, "測試馬克杯", "T-MUG", 5_000, 2_000)
    _receive(api, product, 6)
    buyer = _buyer(api)
    _fund(api, buyer, 100_000)
    first = _order(api, buyer, product, 1)
    assert _guide(api)["current"] == "pay"
    # 引導以外再多建一張訂單、多補一次幣，進度不倒退
    _order(api, buyer, product, 2)
    _fund(api, "business", 1_000)
    g = _guide(api)
    assert g["current"] == "pay"
    assert _done(g)["order"] is True
    _pay(api, first)
    assert _guide(api)["current"] == "ship"


# --- 多流程與特殊模組組合 -------------------------------------------------------------------------


def test_general_requires_choice(api: ApiClient) -> None:
    _general_setup(api)
    g = _guide(api)
    assert _ids(g, "setup") == [
        "workspace",
        "customer",
        "fund-business",
        "receive",
        "buyer",
        "fund-buyer",
        "case",
        "bom",
    ]
    assert g["stage"] == "choose"
    assert g["flow"] is None
    assert g["current"] is None
    assert _ids(g, "flow") == []
    assert [f["id"] for f in g["available_flows"]] == ["sales", "service", "manufacturing"]

    version = _version(api)
    assert _error(api.mutate("POST", f"{GUIDE}/flow", {"flow": "missing"})) == (
        409,
        "guide_flow_invalid",
    )
    assert _error(api.mutate("POST", f"{GUIDE}/flow", {"flow": 1})) == (422, "payload_invalid")
    assert _error(api.mutate("POST", f"{GUIDE}/flow", {"flow": "sales", "x": 1})) == (
        422,
        "payload_invalid",
    )
    chosen = _post(api, "flow", {"flow": "service"})
    assert chosen["stage"] == "flow"
    assert chosen["flow"] == "service"
    assert _ids(chosen, "flow") == [s.id for s in FLOWS["service"].steps]
    assert len(_ids(chosen, "flow")) == 8
    assert chosen["current"] == "quote"
    assert chosen == _guide(api)
    # 選定之後不能再改選
    assert _error(api.mutate("POST", f"{GUIDE}/flow", {"flow": "sales"})) == (
        409,
        "guide_flow_invalid",
    )
    assert _version(api) == version


def test_service_flow_full_run(api: ApiClient) -> None:
    ids = _general_setup(api)
    _post(api, "flow", {"flow": "service"})
    expires = clock.iso(clock.utcnow() + timedelta(days=7))
    quote = _result(
        api, "POST", QUOTES, {"case_id": ids["case"], "amount_minor": 30_000, "expires_at": expires}
    )
    assert _guide(api)["current"] == "issue"
    api.ok("POST", f"{QUOTES}/{quote}/issue")
    assert _guide(api)["current"] == "confirm-quote"
    digest = next(q for q in api.snapshot()["quotes"] if q["id"] == quote)["digest"]
    api.ok("POST", f"{QUOTES}/{quote}/confirm", {"digest": digest})
    assert _guide(api)["current"] == "service"
    service = _result(api, "POST", SERVICES, {"case_id": ids["case"], "amount_minor": 30_000})
    assert _guide(api)["current"] == "confirm-service"
    api.ok("POST", f"{SERVICES}/{service}/confirm")
    assert _guide(api)["current"] == "deliver"
    api.ok("POST", f"{SERVICES}/{service}/deliver", {"artifact_ref": "測試交付物"})
    assert _guide(api)["current"] == "accept"
    row = next(s for s in api.snapshot()["services"] if s["id"] == service)
    delivery = row["deliveries"][-1]
    api.ok(
        "POST",
        f"{SERVICES}/{service}/accept",
        {"delivery_id": delivery["id"], "digest": delivery["digest"]},
    )
    g = _guide(api)
    assert g["current"] == "pay"
    # 確認、交付的狀態已往後推進，前面的步驟仍算完成
    assert all(_done(g)[sid] for sid in ("confirm-service", "deliver", "accept"))
    # 分期付款：只付一部分時「收款」還不算完成
    api.ok(
        "POST",
        f"{SERVICES}/{service}/pay",
        {"buyer_wallet_id": ids["buyer"], "amount_minor": 10_000},
    )
    g = _guide(api)
    assert g["current"] == "pay"
    assert g["stage"] == "flow"
    api.ok(
        "POST",
        f"{SERVICES}/{service}/pay",
        {"buyer_wallet_id": ids["buyer"], "amount_minor": 20_000},
    )
    row = next(s for s in api.snapshot()["services"] if s["id"] == service)
    assert 0 < row["amount_minor"] <= row["paid_minor"]
    g = _guide(api)
    assert g["stage"] == "done"
    assert g["flow_done"] == g["flow_total"] == 8


def test_manufacturing_flow_full_run(api: ApiClient) -> None:
    _general_setup(api)
    _post(api, "flow", {"flow": "manufacturing"})
    bom = next(b for b in api.snapshot()["boms"] if b["components"][0]["quantity"] == 3)
    wo = _result(api, "POST", WORK_ORDERS, {"bom_id": bom["id"], "quantity": 2})
    assert _guide(api)["current"] == "reserve"
    api.ok("POST", f"{WORK_ORDERS}/{wo}/reserve")
    assert _guide(api)["current"] == "start"
    api.ok("POST", f"{WORK_ORDERS}/{wo}/start")
    assert _guide(api)["current"] == "complete"
    api.ok("POST", f"{WORK_ORDERS}/{wo}/complete")
    g = _guide(api)
    assert g["stage"] == "done"
    assert all(s["done"] for s in g["steps"])


def test_no_flow_unlocks_after_setup(api: ApiClient) -> None:
    api.setup("general", modules=["crm"])
    g = _guide(api)
    assert g["mode"] == "guided"
    assert g["available_flows"] == []
    assert g["flow"] is None
    assert _ids(g) == ["workspace"]
    assert g["setup_total"] == g["setup_done"] == 1
    assert g["flow_total"] == g["flow_done"] == 0
    assert g["stage"] == "done"
    assert g["current"] is None
    assert _error(api.mutate("POST", f"{GUIDE}/flow", {"flow": "sales"})) == (
        409,
        "guide_flow_invalid",
    )
    assert _post(api, "finish")["mode"] == "full"


def test_partial_modules_setup_only_enabled(api: ApiClient) -> None:
    api.setup("general", modules=["inventory", "wallets", "sales"])
    g = _guide(api)
    assert [f["id"] for f in g["available_flows"]] == ["sales"]
    setup = _ids(g, "setup")
    assert "customer" not in setup and "case" not in setup and "bom" not in setup
    assert setup == ["workspace", "fund-business", "receive", "buyer", "fund-buyer"]
    assert {s["module"] for s in g["steps"] if s["id"] != "workspace"} <= {
        "inventory",
        "wallets",
        "sales",
    }


# --- 偏好寫入 -------------------------------------------------------------------------------


def test_skip_and_restart(api: ApiClient) -> None:
    api.setup("retail")
    _fund(api, "business", 80_000)
    product = _product(api, "測試茶壺", "T-POT", 8_000, 4_000)
    _receive(api, product, 2)
    assert _guide(api)["current"] == "buyer"
    version = _version(api)

    skipped = _post(api, "skip")
    assert skipped["mode"] == "full"
    assert skipped["steps"] == []
    assert _guide(api)["mode"] == "full"

    restarted = _post(api, "restart")
    assert restarted["mode"] == "guided"
    assert restarted["stage"] == "setup"
    assert restarted["current"] == "fund-business"
    done = _done(restarted)
    assert done.pop("workspace") is True
    assert not any(done.values())
    assert _version(api) == version
    # 重新開啟後的操作照常計入
    _fund(api, "business", 1_000)
    assert _guide(api)["current"] == "receive"


def test_finish_requires_done(api: ApiClient) -> None:
    api.setup("retail")
    version = _version(api)
    assert _error(api.mutate("POST", f"{GUIDE}/finish")) == (409, "guide_incomplete")
    assert _guide(api)["mode"] == "guided"
    assert _version(api) == version


@pytest.mark.parametrize("action", ["skip", "restart", "finish"])
def test_guide_empty_body_required(api: ApiClient, action: str) -> None:
    api.setup("general", modules=["crm"])
    assert _error(api.mutate("POST", f"{GUIDE}/{action}", {"x": 1})) == (422, "payload_invalid")


def test_guide_preference_csrf(api: ApiClient) -> None:
    api.setup("retail")
    version = _version(api)
    r = api.mutate("POST", f"{GUIDE}/skip", csrf="wrong-token")
    assert _error(r) == (403, "csrf_invalid")
    assert _version(api) == version
    assert _guide(api)["mode"] == "guided"


def test_guide_preference_origin(api: ApiClient) -> None:
    api.setup("retail")
    version = _version(api)
    r = api.mutate("POST", f"{GUIDE}/skip", origin="http://evil.example")
    assert _error(r) == (403, "origin_invalid")
    assert _version(api) == version
    assert _guide(api)["mode"] == "guided"


def test_import_sets_full(api: ApiClient) -> None:
    api.setup("retail")
    backup = api.get(EXPORT).json()
    api.ok("POST", IMPORT, backup)
    g = _guide(api)
    assert g["mode"] == "full"
    assert g["steps"] == []


def test_restart_after_import_ignores_imported_history(api: ApiClient, make_client) -> None:
    # 來源工作區累積大量 history，並把第一段與流程全部走完
    api.setup("retail")
    _fund(api, "business", 80_000)
    product = _product(api, "測試燈具", "T-LAMP", 6_000, 2_000)
    for _ in range(10):
        _receive(api, product, 1)
    buyer = _buyer(api)
    _fund(api, buyer, 200_000)
    order = _order(api, buyer, product, 2)
    _pay(api, order)
    _ship(api, order)
    assert _guide(api)["stage"] == "done"
    backup = api.get(EXPORT).json()
    imported_max = max(h["version"] for h in backup["collections"]["history"])

    other = ApiClient(make_client())
    other.ok("POST", IMPORT, backup)
    assert _guide(other)["mode"] == "full"
    assert _version(other) > imported_max
    restarted = _post(other, "restart")
    done = _done(restarted)
    assert done.pop("workspace") is True
    assert not any(done.values())
    assert restarted["current"] == "fund-business"
    # 重新開啟後真正做的設定步驟照常打勾
    _fund(other, "business", 1_000)
    g = _guide(other)
    assert _done(g)["fund-business"] is True
    assert g["current"] == "receive"


def test_clear_then_setup_is_guided(api: ApiClient) -> None:
    api.setup("retail")
    _post(api, "skip")
    api.ok("POST", "/api/v1/workspace/clear")
    assert _error(api.get(GUIDE)) == (409, "workspace_missing")
    api.setup("retail")
    g = _guide(api)
    assert g["mode"] == "guided"
    assert g["current"] == "fund-business"
