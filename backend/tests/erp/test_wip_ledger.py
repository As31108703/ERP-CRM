"""在製品明細帳（子專案 2 §5.7）：只列已結算月份，數字等於 `cst_wo_cost`；需要 `cost:read`；
可以匯出 XLSX。"""

import io

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import Engine

from tests.erp.helpers import ErpUser, add_member
from tests.erp.test_costing_mfg import (
    close,
    issue,
    mfg_company,
    months,
    receive_fg,
    wo_cost,
)

WIP_LEDGER = "/api/v1/manufacturing/wip-ledger"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PARTS = ("material", "labor", "overhead", "subcontract")


def test_rows_and_visibility(erp_app: TestClient, owner: ErpUser, prod_engine: Engine):
    first, prior, this = months()
    company = mfg_company(owner, first)
    day = first.isoformat()
    supplier = owner.supplier("原料行")
    x = owner.item("原料 X", code="X", item_type="material", stock_unit="公斤")
    p = owner.item("成品 P", code="P", item_type="finished")
    owner.bom(p, [{"component_item_id": x, "qty": "1"}])
    owner.receive(supplier, x, "10", 1000, doc_date=day)
    wo = owner.work_order(p, "4", doc_date=day)
    issue(owner, wo, {x: "4"}, day)
    receive_fg(owner, wo, "1", day, hours="2")
    q = f"from={prior}&to={this}"
    # 還沒結算：沒有任何列
    assert owner.ok(owner.get(f"{WIP_LEDGER}?{q}"))["rows"] == []
    close(owner, prior, 800, 200)
    receive_fg(owner, wo, "3")
    close(owner, this, 0, 0)
    data = owner.ok(owner.get(f"{WIP_LEDGER}?{q}"))
    assert data["footnote"] == (
        "金額單位為元；料、工、費、委外分別是直接材料、直接人工、製造費用、委外加工費。"
        "只列已結算的月份。"
    )
    assert (data["from"], data["to"]) == (prior, this)
    assert [r["yyyymm"] for r in data["rows"]] == [prior, this]
    no = owner.doc("/api/v1/manufacturing/work-orders", wo)["doc_no"]
    for r in data["rows"]:
        stored = wo_cost(prod_engine, wo, r["yyyymm"])
        assert (r["work_order_id"], r["doc_no"], r["item_name"]) == (wo, no, "成品 P")
        for section in ("open", "in", "out", "end"):
            assert r[section] == {p_: stored[f"{section}_{p_}"] for p_ in PARTS}
        assert r["loss_minor"] == stored["loss_minor"]
    nov, dec = data["rows"]
    assert nov["in"] == {"material": 4000, "labor": 800, "overhead": 200, "subcontract": 0}
    assert nov["out"] == {"material": 1000, "labor": 800, "overhead": 200, "subcontract": 0}
    assert nov["end"] == {"material": 3000, "labor": 0, "overhead": 0, "subcontract": 0}
    assert dec["open"] == nov["end"]
    assert dec["out"]["material"] == 3000 and dec["end"]["material"] == 0
    # 篩選單一工單、單一月份
    one = owner.ok(owner.get(f"{WIP_LEDGER}?from={this}&to={this}&work_order_id={wo}"))
    assert [r["yyyymm"] for r in one["rows"]] == [this]
    # 查詢條件
    assert owner.get(f"{WIP_LEDGER}?from={this}&to={prior}").status_code == 422
    assert owner.get(f"{WIP_LEDGER}?from={this}").status_code == 422
    assert owner.get(f"{WIP_LEDGER}?{q}&work_order_id=abc").status_code == 422
    # XLSX
    res = owner.get(f"{WIP_LEDGER}?{q}&format=xlsx")
    assert res.status_code == 200, res.text
    assert res.headers["content-type"] == XLSX
    sheet = load_workbook(io.BytesIO(res.content)).active
    cells = [[c.value for c in row] for row in sheet.iter_rows()]
    assert cells[1][:4] == ["月份", "工單", "主件", "期初料"]
    assert cells[2][:3] == [prior, no, "成品 P"]
    # 倉管沒有 cost:read
    keeper = ErpUser(erp_app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, company, "warehouse")
    assert keeper.get(f"{WIP_LEDGER}?{q}").status_code == 403
