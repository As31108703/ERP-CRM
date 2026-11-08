"""成本結算製造部分的規則：工費必填與預設值掛鉤、沒有分攤對象時擋結算、部分完工不會讓在製品
變負、委外加工費與用料循環的前置條件、重新開啟清除工單成本、同月作廢的完工入庫不列入。"""

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import Engine

from src.modules.erp.costing import hooks
from tests.erp.helpers import FG_RECEIPTS, PERIODS, WORK_ORDERS, ErpUser
from tests.erp.test_costing_mfg import (
    close,
    cols,
    fg_cost,
    issue,
    material_return,
    mfg_company,
    months,
    preview,
    receive_fg,
    rows,
    this_month,
    wo_cost,
)
from tests.prod_helpers import TAX_IDS, error

NO_TARGET = "本月有人工或製造費用，但沒有工單有完工入庫或領料可以分攤"


def _reasons(res: Any) -> list[str]:
    assert error(res) == (409, "period_not_ready"), res.text
    return res.json()["error"]["detail"]["reasons"]


def _close_raw(owner: ErpUser, yyyymm: str, **body: Any) -> Any:
    return owner.post(f"{PERIODS}/{yyyymm}/close", {"acknowledge_drafts": True, **body})


def _simple(owner: ErpUser) -> tuple[str, str]:
    """原料 X（每公斤 1000 分，20 公斤）與成品 P = X × 1。"""
    supplier = owner.supplier("原料行")
    x = owner.item("原料 X", code="X", item_type="material", stock_unit="公斤")
    p = owner.item("成品 P", code="P", item_type="finished")
    owner.bom(p, [{"component_item_id": x, "qty": "1"}])
    owner.receive(supplier, x, "20", 1000)
    return x, p


@pytest.fixture
def conversion_hook(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # monkeypatch 結束時還原成原本登記的掛鉤（會計模組登記的 conversion_costs），不是 None
    monkeypatch.setattr(
        hooks, "_conversion_costs", lambda db, c, m: {"labor_minor": 12300, "overhead_minor": 4500}
    )
    yield


def test_conversion_costs_without_target_blocks(owner: ErpUser, prod_engine: Engine):
    mfg_company(owner)
    _simple(owner)
    month = this_month()
    assert NO_TARGET in _reasons(_close_raw(owner, month, labor_minor=80000, overhead_minor=0))
    assert preview(owner, month, 80000)["allocation"] == {"basis": None, "notice": NO_TARGET}
    payload = close(owner, month)
    assert payload["labor_minor"] == 0 and payload["wip_ending_minor"] == 0
    period = rows(
        prod_engine,
        "SELECT labor_minor, overhead_minor, allocation_basis FROM cst_period WHERE yyyymm = :m",
        m=month,
    )
    assert period == [{"labor_minor": 0, "overhead_minor": 0, "allocation_basis": None}]


def test_partial_completion_never_negative_wip(owner: ErpUser, prod_engine: Engine):
    mfg_company(owner)
    x, p = _simple(owner)
    # 工單 5 件、每件 X 2 公斤（非倒扣，應領 10）只領 2，完工 4
    wo = owner.work_order(p, "5", materials=[{"item_id": x, "line_qty": "2", "backflush": False}])
    issue(owner, wo, {x: "2"})
    fg = receive_fg(owner, wo, "4", hours="1")
    month = this_month()
    close(owner, month, 500, 300)
    row = wo_cost(prod_engine, wo, month)
    # 標準材料 8 公斤 × 1000 超過可用的 2000：轉出等於 2 公斤的成本
    assert cols(row, "in") == (2000, 500, 300, 0)
    assert cols(row, "out") == (2000, 500, 300, 0)
    assert cols(row, "end") == (0, 0, 0, 0)
    assert all(v >= 0 for v in cols(row, "end"))
    assert fg_cost(prod_engine, fg) == [2800]


def test_conversion_costs_required_and_default_hook(
    owner: ErpUser, prod_engine: Engine, conversion_hook: None
):
    # 零售公司：帶工費 422，檢查頁沒有製造部分
    owner.ready("retail", TAX_IDS[1])
    month = this_month()
    res = _close_raw(owner, month, labor_minor=1000, overhead_minor=0)
    assert res.status_code == 422, res.text
    assert "manufacturing" not in owner.ok(owner.get(f"{PERIODS}/{month}/checks"))
    assert owner.get(f"{PERIODS}/{month}/preview?labor_minor=1000").status_code == 422
    assert _close_raw(owner, month, labor_minor=0).status_code == 200
    # 製造公司：省略或不是 0 以上的整數都 422
    mfg_company(owner)
    for body in (
        {},
        {"labor_minor": 1000},
        {"labor_minor": -1, "overhead_minor": 0},
        {"labor_minor": "1000", "overhead_minor": 0},
        {"labor_minor": 1.5, "overhead_minor": 0},
        {"labor_minor": True, "overhead_minor": 0},
    ):
        res = _close_raw(owner, month, **body)
        assert error(res) == (422, "conversion_costs_required"), body
    checks = owner.ok(owner.get(f"{PERIODS}/{month}/checks"))
    assert checks["manufacturing"] == {
        "enabled": True,
        "conversion_defaults": {"labor_minor": 12300, "overhead_minor": 4500},
        "wip_open": [],
        "subcontract_fee_missing": [],
    }
    assert owner.get(f"{PERIODS}/{month}/preview?labor_minor=abc").status_code == 422


def test_wip_open_listed(owner: ErpUser):
    mfg_company(owner)
    x, p = _simple(owner)
    wo = owner.work_order(p, "5")
    issue(owner, wo, {x: "3"})
    done = owner.work_order(p, "1")
    issue(owner, done, {x: "1"})
    receive_fg(owner, done, "1")
    # 領了又全部退回：在製品為 0，不列
    returned = owner.work_order(p, "3")
    issue(owner, returned, {x: "3"})
    material_return(owner, returned, {x: "3"})
    checks = owner.ok(owner.get(f"{PERIODS}/{this_month()}/checks"))
    no = owner.doc("/api/v1/manufacturing/work-orders", wo)["doc_no"]
    assert checks["manufacturing"]["wip_open"] == [
        {"work_order_id": wo, "doc_no": no, "item_name": "成品 P"}
    ]


def test_subcontract_fee_precondition(owner: ErpUser, prod_engine: Engine):
    mfg_company(owner)
    supplier = owner.supplier("精工電鍍")
    x = owner.item("鋼料 X", code="X", item_type="material", stock_unit="公斤")
    p = owner.item("電鍍件 P", code="P", item_type="semi", replenish="subcontract")
    owner.bom(p, [{"component_item_id": x, "qty": "1"}])
    owner.receive(supplier, x, "10", 5000)
    wo = owner.work_order(
        p, "4", subcontract=True, supplier_id=supplier, subcontract_unit_price_minor=12500
    )
    issue(owner, wo, {x: "4"})
    fg = receive_fg(owner, wo, "4")
    month = this_month()
    reasons = _reasons(_close_raw(owner, month, labor_minor=0, overhead_minor=0))
    wo_no = owner.doc("/api/v1/manufacturing/work-orders", wo)["doc_no"]
    fg_no = owner.doc(FG_RECEIPTS, fg)["doc_no"]
    assert f"委外工單 {wo_no} 的完工入庫 {fg_no} 還沒填加工費" in reasons
    checks = owner.ok(owner.get(f"{PERIODS}/{month}/checks"))
    assert checks["manufacturing"]["subcontract_fee_missing"] == [
        {"fg_receipt_id": fg, "doc_no": fg_no, "work_order_no": wo_no}
    ]
    assert [c["code"] for c in checks["preconditions"]] == ["subcontract_fee_filled"]
    res = owner.verb(
        FG_RECEIPTS, fg, "set_subcontract_fee", {"fee_net": 300, "fee_tax_type": "taxable"}
    )
    assert res.status_code == 200, res.text
    payload = close(owner, month)
    assert payload["subcontract_minor"] == 30000
    assert fg_cost(prod_engine, fg) == [20000 + 30000]


def test_wo_graph_cycle_blocks(owner: ErpUser):
    mfg_company(owner)
    s = owner.item("半成品 S", code="S", item_type="semi")
    t = owner.item("半成品 T", code="T", item_type="semi")
    owner.bom(s, [{"component_item_id": t, "qty": "1"}])
    owner.stock(s, owner.main_warehouse(), "5", unit_cost_minor=100)
    # T 的工單用 S 當材料，與「S = T」合併後形成循環
    wo = owner.work_order(t, "1", materials=[{"item_id": s, "line_qty": "1", "backflush": False}])
    issue(owner, wo, {s: "1"})
    month = this_month()
    reasons = _reasons(_close_raw(owner, month, labor_minor=0, overhead_minor=0))
    cycle = [r for r in reasons if r.startswith("工單用料形成循環：")]
    assert cycle and "半成品 S" in cycle[0] and "半成品 T" in cycle[0]
    checks = owner.ok(owner.get(f"{PERIODS}/{month}/checks"))
    assert "wo_graph_acyclic" in [c["code"] for c in checks["preconditions"]]


def test_reopen_clears_wo_cost(owner: ErpUser, prod_engine: Engine):
    mfg_company(owner)
    x, p = _simple(owner)
    wo = owner.work_order(p, "5")
    issue(owner, wo, {x: "5"})
    fg = receive_fg(owner, wo, "2", hours="1")
    month = this_month()
    first = close(owner, month, 700, 100)
    before = wo_cost(prod_engine, wo, month)
    assert fg_cost(prod_engine, fg) == [2000 + 700 + 100]
    assert owner.post(f"{PERIODS}/{month}/reopen", {}).status_code == 200
    assert rows(prod_engine, "SELECT 1 FROM cst_wo_cost WHERE yyyymm = :m", m=month) == []
    assert fg_cost(prod_engine, fg) == [None]
    assert rows(
        prod_engine,
        "SELECT count(*) AS n FROM inv_move WHERE cost_minor IS NOT NULL",
    ) == [{"n": 0}]
    period = rows(
        prod_engine,
        "SELECT labor_minor, overhead_minor, allocation_basis FROM cst_period WHERE yyyymm = :m",
        m=month,
    )
    assert period == [{"labor_minor": None, "overhead_minor": None, "allocation_basis": None}]
    second = close(owner, month, 700, 100)
    assert wo_cost(prod_engine, wo, month) == before
    assert fg_cost(prod_engine, fg) == [2800]
    for key in ("issue_minor", "fg_receipt_minor", "wip_ending_minor", "labor_minor"):
        assert first[key] == second[key]


def test_void_fg_receipt_in_month_excluded(owner: ErpUser, prod_engine: Engine):
    mfg_company(owner)
    x, p = _simple(owner)
    wo = owner.work_order(p, "5")
    issue(owner, wo, {x: "5"})
    gone = receive_fg(owner, wo, "2", hours="3")
    assert owner.verb(FG_RECEIPTS, gone, "void", {"reason": "數量錯"}).status_code == 200
    month = this_month()
    pv = preview(owner, month, 900)
    [row] = pv["work_orders"]
    assert (row["fg_qty"], row["hours"]) == ("0", "0")
    # 沒有工時（作廢的入庫單不算）→ 依材料成本分攤，全部留在在製品
    assert pv["allocation"]["basis"] == "material"
    payload = close(owner, month, 900)
    assert fg_cost(prod_engine, gone) == [0, 0]
    assert cols(wo_cost(prod_engine, wo, month), "out") == (0, 0, 0, 0)
    assert cols(wo_cost(prod_engine, wo, month), "end") == (5000, 900, 0, 0)
    assert payload["fg_receipt_minor"] == 0
    p_cost = rows(
        prod_engine,
        "SELECT end_qty, end_value FROM cst_item_cost WHERE item_id = CAST(:i AS uuid)",
        i=p,
    )
    assert p_cost == [{"end_qty": 0, "end_value": 0}]


def test_negative_available_goes_to_loss(owner: ErpUser, prod_engine: Engine):
    """退料以較高的當月平均成本入帳，部分完工工單的材料「可用」為負：不轉進完工入庫成本，
    轉入生產損失沖減；結案而沒有入庫時的說明不顯示負數金額。"""
    first, prior, this = months()
    mfg_company(owner, first)
    day = first.isoformat()
    supplier = owner.supplier("原料行")
    x = owner.item("原料 X", code="X", item_type="material", stock_unit="公斤")
    p = owner.item("成品 P", code="P", item_type="finished")
    owner.bom(p, [{"component_item_id": x, "qty": "1"}])
    owner.receive(supplier, x, "20", 1000, doc_date=day)
    # 上個月：兩張工單各領 10 公斤（每公斤 1000），都還沒完工
    partial = owner.work_order(p, "10", doc_date=day)
    scrapped = owner.work_order(p, "10", doc_date=day)
    issue(owner, partial, {x: "10"}, day)
    issue(owner, scrapped, {x: "10"}, day)
    close(owner, prior)
    # 本月：進價 3000，平均成本 3000；兩張都全部退回（各 −30000）
    owner.receive(supplier, x, "10", 3000)
    material_return(owner, partial, {x: "10"})
    material_return(owner, scrapped, {x: "10"})
    # 部分完工 1 件（倒扣 X 1 公斤 3000）：材料可用 10000 − 30000 + 3000 = −17000
    fg = receive_fg(owner, partial, "1")
    assert owner.verb(WORK_ORDERS, scrapped, "close").status_code == 200
    pv = preview(owner, this)
    by_wo = {r["work_order_id"]: r for r in pv["work_orders"]}
    assert by_wo[partial]["out"]["material"] == 0
    assert by_wo[partial]["loss_minor"] == -17000 and by_wo[partial]["notice"] is None
    no = owner.doc(WORK_ORDERS, scrapped)["doc_no"]
    assert by_wo[scrapped]["loss_minor"] == -20000
    assert by_wo[scrapped]["notice"] == (
        f"工單 {no} 本月沒有完工入庫，剩餘在製成本為負 200 元（退料估價高於領料），轉入生產損失沖減"
    )
    payload = close(owner, this)
    assert fg_cost(prod_engine, fg) == [0]
    for wo in (partial, scrapped):
        assert cols(wo_cost(prod_engine, wo, this), "end") == (0, 0, 0, 0)
        assert all(v >= 0 for v in cols(wo_cost(prod_engine, wo, this), "out"))
    assert payload["production_loss_minor"] == -37000 and payload["wip_ending_minor"] == 0


def test_completed_negative_column_goes_to_loss(owner: ErpUser, prod_engine: Engine):
    """完工的工單有入庫、但材料「可用」為負（退料估價高於領料）：材料轉出 0，負數轉入生產損失；
    其他欄照樣全部轉出。"""
    first, prior, this = months()
    mfg_company(owner, first)
    day = first.isoformat()
    supplier = owner.supplier("原料行")
    x = owner.item("原料 X", code="X", item_type="material", stock_unit="公斤")
    p = owner.item("成品 P", code="P", item_type="finished")
    owner.bom(p, [{"component_item_id": x, "qty": "1"}])
    owner.receive(supplier, x, "10", 1000, doc_date=day)
    wo = owner.work_order(p, "2", materials=[{"item_id": x, "line_qty": "5", "backflush": False}])
    issue(owner, wo, {x: "10"}, day)
    close(owner, prior)
    # 本月進價 3000：退回 8 公斤（−24000），材料可用 10000 − 24000 = −14000；完工 2 件、工時 1
    owner.receive(supplier, x, "10", 3000)
    material_return(owner, wo, {x: "8"})
    fg = receive_fg(owner, wo, "2", hours="1")
    payload = close(owner, this, 600, 0)
    row = wo_cost(prod_engine, wo, this)
    assert cols(row, "out") == (0, 600, 0, 0)
    assert cols(row, "end") == (0, 0, 0, 0)
    assert row["loss_minor"] == -14000
    assert fg_cost(prod_engine, fg) == [600]
    assert payload["production_loss_minor"] == -14000 and payload["fg_receipt_minor"] == 600


# --- 工單的單據日期檢查與已結算月份的完工日 ---------------------------------------------


def _material_and_product(owner: ErpUser, day: str) -> tuple[str, str]:
    supplier = owner.supplier("原料行")
    x = owner.item("原料 X", code="X", item_type="material", stock_unit="公斤")
    p = owner.item("成品 P", code="P", item_type="finished")
    owner.bom(p, [{"component_item_id": x, "qty": "1"}])
    owner.receive(supplier, x, "20", 100, doc_date=day)
    return x, p


def test_work_order_create_update_void_ignore_cost_close(owner: ErpUser):
    """工單不寫庫存也不寫會計：建立、修改、作廢只檢查開帳日，已結算月份的工單草稿與沒有下游的
    已下達工單都能作廢；完工、結案的日期仍做完整檢查（審查 I3）。"""
    first, prior, _this = months()
    mfg_company(owner, first)
    day = first.isoformat()
    _x, p = _material_and_product(owner, day)
    draft = owner.work_order(p, "5", release=False, doc_date=day)
    released = owner.work_order(p, "5", doc_date=day)
    close(owner, prior)
    assert owner.verb(WORK_ORDERS, draft, "void", {"reason": "不做了"}).status_code == 200
    assert owner.verb(WORK_ORDERS, released, "void", {"reason": "不做了"}).status_code == 200
    # 已結算月份仍可開工單、改日期
    late = owner.work_order(p, "3", release=False, doc_date=day)
    res = owner.update_doc(WORK_ORDERS, late, {"doc_date": day, "notes": "補開"})
    assert res.status_code == 200, res.text
    # 開帳日之前仍擋
    before = (first - timedelta(days=1)).isoformat()
    res = owner.post(WORK_ORDERS, {"item_id": p, "planned_qty": "1", "doc_date": before})
    assert error(res) == (409, "before_opening")
    # 完工日、結案日是成本結算的輸入：落在已結算月份 409
    assert owner.verb(WORK_ORDERS, late, "release").status_code == 200
    res = owner.verb(WORK_ORDERS, late, "complete", {"date": day, "reason": "訂單取消"})
    assert error(res) == (409, "period_closed")
    assert error(owner.verb(WORK_ORDERS, late, "close", {"date": day})) == (409, "period_closed")


def test_void_fg_receipt_cannot_reopen_completed_in_closed_month(owner: ErpUser):
    """本月過帳 FG-A 6 件，再補登上月 FG-B 4 件，工單在上月完工；上月結算後作廢 FG-A 會清掉
    上月的完工日（409 period_closed）；重新開啟上月後才可以（審查 M1）。"""
    first, prior, _this = months()
    mfg_company(owner, first)
    day = first.isoformat()
    _x, p = _material_and_product(owner, day)
    wo = owner.work_order(p, "10", doc_date=day)
    fg_a = receive_fg(owner, wo, "6")
    fg_b = receive_fg(owner, wo, "4", day)
    doc = owner.doc(WORK_ORDERS, wo)
    assert (doc["status"], doc["completed_on"]) == ("completed", day)
    close(owner, prior)
    res = owner.verb(FG_RECEIPTS, fg_a, "void", {"reason": "數量填錯"})
    assert error(res) == (409, "period_closed")
    assert res.json()["error"]["detail"]["yyyymm"] == prior
    doc = owner.doc(WORK_ORDERS, wo)
    assert (doc["status"], doc["completed_on"], doc["completed_qty"]) == ("completed", day, "10")
    assert owner.doc(FG_RECEIPTS, fg_a)["status"] == "posted"
    assert owner.doc(FG_RECEIPTS, fg_b)["status"] == "posted"
    # 重新開啟上月後可以作廢，工單改回生產中
    assert owner.reopen_month(prior).status_code == 200
    assert owner.verb(FG_RECEIPTS, fg_a, "void", {"reason": "數量填錯"}).status_code == 200
    doc = owner.doc(WORK_ORDERS, wo)
    assert (doc["status"], doc["completed_on"], doc["completed_qty"]) == ("in_progress", None, "4")
