"""成本結算加入製造（子專案 2 §5.6、§5.10、§5.17「多階成本」）：低階碼逐階、工單成本、工費分攤
（工時與材料成本比例）、部分完工、跨月結轉在製、生產損失、委外加工費，以及
`cost.period_closed` 的在製品恆等式。金額全部是分，逐分比對。"""

from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import Engine, text

from src.platform.events import TAIPEI
from tests.erp.helpers import (
    FG_RECEIPTS,
    ISSUES,
    MAT_RETURNS,
    PERIODS,
    WORK_ORDERS,
    ErpUser,
)

CLOSED_EVENT = "cost.period_closed"
MATERIAL_NOTICE = "本月沒有工時資料，改用材料成本比例分攤"


# --- 共用 ---------------------------------------------------------------------------------


def rows(engine: Engine, sql: str, **params: object) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def months() -> tuple[date, str, str]:
    """(上個月 1 號, 上個月 YYYYMM, 本月 YYYYMM)。"""
    this = datetime.now(TAIPEI).date().replace(day=1)
    prior = (this - timedelta(days=1)).replace(day=1)
    return prior, prior.strftime("%Y%m"), this.strftime("%Y%m")


def this_month() -> str:
    return datetime.now(TAIPEI).strftime("%Y%m")


def close(owner: ErpUser, yyyymm: str, labor: int = 0, overhead: int = 0) -> dict[str, Any]:
    """結算並回傳 `cost.period_closed` 的 payload。"""
    body = {"acknowledge_drafts": True, "labor_minor": labor, "overhead_minor": overhead}
    res = owner.post(f"{PERIODS}/{yyyymm}/close", body)
    assert res.status_code == 200, res.text
    [event] = rows(
        owner.engine,
        "SELECT payload FROM evt_business_event WHERE event_type = :k "
        "AND payload->>'yyyymm' = :m ORDER BY id DESC LIMIT 1",
        k=CLOSED_EVENT,
        m=yyyymm,
    )
    payload = event["payload"]
    assert_identity(payload)
    return payload


def preview(owner: ErpUser, yyyymm: str, labor: int = 0, overhead: int = 0) -> dict[str, Any]:
    return owner.ok(
        owner.get(f"{PERIODS}/{yyyymm}/preview?labor_minor={labor}&overhead_minor={overhead}")
    )


def assert_identity(payload: dict[str, Any]) -> None:
    """`wip_opening + issue + labor + overhead + subcontract − fg_receipt − loss == wip_ending`。"""
    left = (
        payload["wip_opening_minor"]
        + payload["issue_minor"]
        + payload["labor_minor"]
        + payload["overhead_minor"]
        + payload["subcontract_minor"]
        - payload["fg_receipt_minor"]
        - payload["production_loss_minor"]
    )
    assert left == payload["wip_ending_minor"], payload
    assert sum(payload["issue_by_type"].values()) == payload["issue_minor"]
    assert sum(payload["fg_receipt_by_type"].values()) == payload["fg_receipt_minor"]


def nonzero(by_type: dict[str, int]) -> dict[str, int]:
    return {k: v for k, v in by_type.items() if v}


def material_id(owner: ErpUser, wo: str, item: str) -> str:
    return next(m["id"] for m in owner.doc(WORK_ORDERS, wo)["materials"] if m["item_id"] == item)


def issue(owner: ErpUser, wo: str, qty: dict[str, str], day: str | None = None) -> str:
    """過帳一張領料單（`qty` 是「材料商品 id → 數量」），回傳單據 id。"""
    lines = [{"wo_material_id": material_id(owner, wo, i), "qty": q} for i, q in qty.items()]
    body: dict[str, Any] = {"work_order_id": wo, "lines": lines}
    if day is not None:
        body["doc_date"] = day
    return owner.post_doc(ISSUES, body)


def material_return(owner: ErpUser, wo: str, qty: dict[str, str], day: str | None = None) -> str:
    lines = [{"wo_material_id": material_id(owner, wo, i), "qty": q} for i, q in qty.items()]
    body: dict[str, Any] = {"work_order_id": wo, "lines": lines}
    if day is not None:
        body["doc_date"] = day
    return owner.post_doc(MAT_RETURNS, body)


def receive_fg(
    owner: ErpUser, wo: str, qty: str, day: str | None = None, hours: str | None = None, **f: Any
) -> str:
    if day is not None:
        f["doc_date"] = day
    return owner.fg_receipt(wo, qty, hours=hours, **f)


def wo_cost(engine: Engine, wo: str, yyyymm: str) -> dict[str, Any]:
    [row] = rows(
        engine,
        "SELECT * FROM cst_wo_cost WHERE work_order_id = CAST(:w AS uuid) AND yyyymm = :m",
        w=wo,
        m=yyyymm,
    )
    return row


def fg_cost(engine: Engine, doc: str) -> list[int | None]:
    return [
        r["cost_minor"]
        for r in rows(
            engine,
            "SELECT cost_minor FROM inv_move WHERE doc_id = CAST(:d AS uuid) "
            "AND move_kind = 'fg_receipt' ORDER BY id",
            d=doc,
        )
    ]


def item_cost(engine: Engine, item: str, yyyymm: str) -> dict[str, Any]:
    [row] = rows(
        engine,
        "SELECT * FROM cst_item_cost WHERE item_id = CAST(:i AS uuid) AND yyyymm = :m",
        i=item,
        m=yyyymm,
    )
    return row


def cols(row: dict[str, Any], prefix: str) -> tuple[int, int, int, int]:
    return tuple(row[f"{prefix}_{p}"] for p in ("material", "labor", "overhead", "subcontract"))  # type: ignore[return-value]


def mfg_company(owner: ErpUser, opening: date | None = None) -> str:
    company = owner.ready("manufacturing")
    if opening is not None:
        owner.set_opening(opening.isoformat())
    return company


# --- §5.17 多階成本 ----------------------------------------------------------------------


def test_two_level_month_by_month(owner: ErpUser, prod_engine: Engine):
    first, prior, this = months()
    mfg_company(owner, first)
    day = first.isoformat()
    supplier = owner.supplier("原料行")
    x = owner.item("原料 X", code="X", item_type="material", stock_unit="公斤")
    s = owner.item("半成品 S", code="S", item_type="semi")
    f = owner.item("成品 F", code="F", item_type="finished")
    owner.bom(s, [{"component_item_id": x, "qty": "2"}])
    owner.bom(f, [{"component_item_id": s, "qty": "1"}, {"component_item_id": x, "qty": "1"}])
    owner.receive(supplier, x, "100", 5000, doc_date=day)
    # S 工單 10 件：手動領 X 20，完工 10、工時 6
    wo_s = owner.work_order(s, "10", doc_date=day)
    issue(owner, wo_s, {x: "20"}, day)
    fg_s = receive_fg(owner, wo_s, "10", day, hours="6")
    # F 工單 10 件：手動領 S 6，完工 4、工時 2（倒扣 S 0、X 4）
    wo_f = owner.work_order(f, "10", doc_date=day)
    issue(owner, wo_f, {s: "6"}, day)
    fg_f = receive_fg(owner, wo_f, "4", day, hours="2")

    pv = preview(owner, prior, 80000, 40000)
    assert pv["allocation"] == {"basis": "hours", "notice": None}
    by_wo = {r["work_order_id"]: r for r in pv["work_orders"]}
    assert by_wo[wo_s]["in"] == {
        "material": 100000,
        "labor": 60000,
        "overhead": 30000,
        "subcontract": 0,
    }
    assert by_wo[wo_s]["out"]["material"] == 100000 and by_wo[wo_s]["fg_qty"] == "10"
    assert by_wo[wo_f]["in"] == {
        "material": 134000,
        "labor": 20000,
        "overhead": 10000,
        "subcontract": 0,
    }
    assert by_wo[wo_f]["out"] == {
        "material": 96000,
        "labor": 20000,
        "overhead": 10000,
        "subcontract": 0,
    }
    assert by_wo[wo_f]["end"] == {"material": 38000, "labor": 0, "overhead": 0, "subcontract": 0}
    assert by_wo[wo_f]["hours"] == "2" and by_wo[wo_f]["notice"] is None

    payload = close(owner, prior, 80000, 40000)
    # S：材料 100000、人工 60000、製造費用 30000，完工轉出 190000，平均成本 19000
    row_s = wo_cost(prod_engine, wo_s, prior)
    assert cols(row_s, "in") == (100000, 60000, 30000, 0)
    assert cols(row_s, "out") == (100000, 60000, 30000, 0)
    assert cols(row_s, "end") == (0, 0, 0, 0)
    assert fg_cost(prod_engine, fg_s) == [190000]
    assert item_cost(prod_engine, s, prior)["avg_unit_cost"] == 19000
    # F：材料 114000 + 20000，部分完工轉出材料 4 × (19000 + 5000) = 96000，合計 126000
    row_f = wo_cost(prod_engine, wo_f, prior)
    assert cols(row_f, "open") == (0, 0, 0, 0)
    assert cols(row_f, "in") == (134000, 20000, 10000, 0)
    assert cols(row_f, "out") == (96000, 20000, 10000, 0)
    assert cols(row_f, "end") == (38000, 0, 0, 0)
    assert (row_f["fg_qty"], row_f["hours"], row_f["loss_minor"]) == (4, 2, 0)
    assert fg_cost(prod_engine, fg_f) == [126000]
    assert payload["issue_minor"] == 234000
    assert nonzero(payload["issue_by_type"]) == {"material": 120000, "semi": 114000}
    assert payload["labor_minor"] == 80000 and payload["overhead_minor"] == 40000
    assert payload["fg_receipt_minor"] == 316000
    assert nonzero(payload["fg_receipt_by_type"]) == {"semi": 190000, "finished": 126000}
    assert payload["wip_opening_minor"] == 0 and payload["wip_ending_minor"] == 38000
    assert payload["subcontract_minor"] == 0 and payload["production_loss_minor"] == 0
    period = rows(
        prod_engine,
        "SELECT labor_minor, overhead_minor, allocation_basis FROM cst_period WHERE yyyymm = :m",
        m=prior,
    )
    assert period == [{"labor_minor": 80000, "overhead_minor": 40000, "allocation_basis": "hours"}]

    # 12 月：F 完工 6（倒扣 S 4、X 6），沒有工時，人工 10000
    fg_f2 = receive_fg(owner, wo_f, "6")
    pv = preview(owner, this, 10000, 0)
    assert pv["allocation"] == {"basis": "material", "notice": MATERIAL_NOTICE}
    [row] = pv["work_orders"]
    assert row["open"] == {"material": 38000, "labor": 0, "overhead": 0, "subcontract": 0}
    assert row["in"] == {"material": 106000, "labor": 10000, "overhead": 0, "subcontract": 0}
    payload = close(owner, this, 10000, 0)
    row_f = wo_cost(prod_engine, wo_f, this)
    assert cols(row_f, "open") == (38000, 0, 0, 0)
    assert cols(row_f, "out") == (144000, 10000, 0, 0)
    assert cols(row_f, "end") == (0, 0, 0, 0)
    assert fg_cost(prod_engine, fg_f2) == [154000]
    f_cost = item_cost(prod_engine, f, this)
    assert (f_cost["end_qty"], f_cost["end_value"], f_cost["avg_unit_cost"]) == (10, 280000, 28000)
    assert payload["wip_opening_minor"] == 38000 and payload["issue_minor"] == 106000
    assert payload["fg_receipt_minor"] == 154000 and payload["wip_ending_minor"] == 0
    assert payload["labor_minor"] == 10000 and payload["overhead_minor"] == 0
    # S 在 12 月沒有成本，不寫列
    assert (
        rows(
            prod_engine,
            "SELECT 1 FROM cst_wo_cost WHERE work_order_id = CAST(:w AS uuid) AND yyyymm = :m",
            w=wo_s,
            m=this,
        )
        == []
    )
    # 已結算月份的工單組成：取自結算結果
    moves = owner.ok(owner.get(f"{PERIODS}/{this}/work-orders/{wo_f}"))["moves"]
    assert sum(m["value_minor"] for m in moves) == 0
    labels = [m["label"] for m in moves]
    assert labels[0] == "上月結轉在製" and moves[0]["value_minor"] == 38000
    assert "領料 半成品 S" in labels and "分攤直接人工" in labels
    out = next(m for m in moves if m["label"] == "完工轉出")
    assert (out["doc_id"], out["qty"], out["value_minor"]) == (fg_f2, "6", -154000)
    # F 的存貨明細鑽取：完工入庫的金額
    drill = owner.ok(owner.get(f"{PERIODS}/{prior}/items/{f}"))["moves"]
    assert [(m["move_kind"], m["value_minor"]) for m in drill] == [("fg_receipt", 126000)]


def test_preview_drilldowns_match_close(owner: ErpUser, prod_engine: Engine):
    """未結算月份的工單組成與商品鑽取即時試算，結果與結算後相同。"""
    mfg_company(owner)
    supplier = owner.supplier("原料行")
    x = owner.item("原料 X", code="X", item_type="material", stock_unit="公斤")
    p = owner.item("成品 P", code="P", item_type="finished")
    owner.bom(p, [{"component_item_id": x, "qty": "1"}])
    owner.receive(supplier, x, "3", 1000)
    owner.receive(supplier, x, "4", 1500)
    wo = owner.work_order(p, "7")
    issue(owner, wo, {x: "7"})
    material_return(owner, wo, {x: "1"})
    fg = receive_fg(owner, wo, "2", hours="1")
    month = this_month()
    qs = "?labor_minor=3000&overhead_minor=1001"
    before = owner.ok(owner.get(f"{PERIODS}/{month}/work-orders/{wo}{qs}"))["moves"]
    item_before = owner.ok(owner.get(f"{PERIODS}/{month}/items/{p}{qs}"))["moves"]
    close(owner, month, 3000, 1001)
    after = owner.ok(owner.get(f"{PERIODS}/{month}/work-orders/{wo}"))["moves"]
    item_after = owner.ok(owner.get(f"{PERIODS}/{month}/items/{p}"))["moves"]
    assert before == after and item_before == item_after
    # avg = 9000 ÷ 7；領 7、退 1 → 材料 9000 − 1286 = 7714；部分完工 2 件 × 1285.71… = 2571
    row = wo_cost(prod_engine, wo, month)
    assert cols(row, "in") == (7714, 3000, 1001, 0)
    assert cols(row, "out") == (2571, 3000, 1001, 0)
    assert fg_cost(prod_engine, fg) == [2571 + 3000 + 1001]


# --- 工費分攤 ---------------------------------------------------------------------------


def _two_products(owner: ErpUser) -> tuple[str, str, str]:
    supplier = owner.supplier("原料行")
    x = owner.item("原料 X", code="X", item_type="material", stock_unit="公斤")
    p1 = owner.item("成品 P1", code="P1", item_type="finished")
    p2 = owner.item("成品 P2", code="P2", item_type="finished")
    for p in (p1, p2):
        owner.bom(p, [{"component_item_id": x, "qty": "1"}])
    owner.receive(supplier, x, "20", 5000)
    return x, p1, p2


def test_allocation_fallback_material_ratio(owner: ErpUser, prod_engine: Engine):
    mfg_company(owner)
    x, p1, p2 = _two_products(owner)
    a = owner.work_order(p1, "10")
    b = owner.work_order(p2, "10")
    issue(owner, a, {x: "6"})
    issue(owner, b, {x: "2"})
    month = this_month()
    pv = preview(owner, month, 1000)
    assert pv["allocation"] == {"basis": "material", "notice": MATERIAL_NOTICE}
    by_wo = {r["work_order_id"]: r["in"] for r in pv["work_orders"]}
    assert (by_wo[a]["material"], by_wo[a]["labor"]) == (30000, 750)
    assert (by_wo[b]["material"], by_wo[b]["labor"]) == (10000, 250)
    payload = close(owner, month, 1000)
    assert cols(wo_cost(prod_engine, a, month), "end") == (30000, 750, 0, 0)
    assert cols(wo_cost(prod_engine, b, month), "end") == (10000, 250, 0, 0)
    assert payload["labor_minor"] == 1000 and payload["wip_ending_minor"] == 41000


def test_hours_basis_per_receipt(owner: ErpUser, prod_engine: Engine):
    mfg_company(owner)
    x, p1, p2 = _two_products(owner)
    a = owner.work_order(p1, "10")
    b = owner.work_order(p2, "10")
    issue(owner, a, {x: "5"})
    issue(owner, b, {x: "5"})
    a1 = receive_fg(owner, a, "1", hours="1.5")
    a2 = receive_fg(owner, a, "1", hours="0.5")
    b1 = receive_fg(owner, b, "1", hours="2")
    month = this_month()
    pv = preview(owner, month, 4000)
    assert pv["allocation"] == {"basis": "hours", "notice": None}
    by_wo = {r["work_order_id"]: r for r in pv["work_orders"]}
    assert by_wo[a]["in"]["labor"] == 2000 and by_wo[a]["hours"] == "2"
    assert by_wo[b]["in"]["labor"] == 2000
    close(owner, month, 4000)
    # 部分完工：每張入庫單材料 1 公斤 5000 ＋ 分到的人工 1500、500、2000
    assert fg_cost(prod_engine, a1) == [5000 + 1500]
    assert fg_cost(prod_engine, a2) == [5000 + 500]
    assert fg_cost(prod_engine, b1) == [5000 + 2000]
    assert cols(wo_cost(prod_engine, a, month), "end") == (15000, 0, 0, 0)


# --- 生產損失 ---------------------------------------------------------------------------


def test_production_loss(owner: ErpUser, prod_engine: Engine):
    first, prior, this = months()
    mfg_company(owner, first)
    day = first.isoformat()
    supplier = owner.supplier("原料行")
    x = owner.item("原料 X", code="X", item_type="material", stock_unit="公斤")
    p = owner.item("成品 P", code="P", item_type="finished")
    owner.bom(p, [{"component_item_id": x, "qty": "1"}])
    owner.receive(supplier, x, "100", 100, doc_date=day)
    # 領料 5000 後結案、從未完工入庫
    scrapped = owner.work_order(p, "50", doc_date=day)
    issue(owner, scrapped, {x: "50"}, day)
    assert owner.verb(WORK_ORDERS, scrapped, "close", {"date": day}).status_code == 200
    # 部分完工：領 5 公斤（500），完工 2 件轉出 200，剩 300
    partial = owner.work_order(p, "5", doc_date=day)
    issue(owner, partial, {x: "5"}, day)
    receive_fg(owner, partial, "2", day)
    pv = preview(owner, prior)
    by_wo = {r["work_order_id"]: r for r in pv["work_orders"]}
    no = owner.doc(WORK_ORDERS, scrapped)["doc_no"]
    assert by_wo[scrapped]["loss_minor"] == 5000
    assert by_wo[scrapped]["notice"] == (
        f"工單 {no} 本月沒有完工入庫，剩餘在製成本 50 元轉為生產損失"
    )
    payload = close(owner, prior)
    assert wo_cost(prod_engine, scrapped, prior)["loss_minor"] == 5000
    assert cols(wo_cost(prod_engine, scrapped, prior), "end") == (0, 0, 0, 0)
    assert payload["production_loss_minor"] == 5000 and payload["wip_ending_minor"] == 300
    # 已完工過但本月沒有入庫而結案：剩 300 也轉損失，預覽列出說明
    assert owner.verb(WORK_ORDERS, partial, "close").status_code == 200
    pv = preview(owner, this)
    [row] = pv["work_orders"]
    no = owner.doc(WORK_ORDERS, partial)["doc_no"]
    assert row["loss_minor"] == 300
    assert row["notice"] == f"工單 {no} 本月沒有完工入庫，剩餘在製成本 3 元轉為生產損失"
    payload = close(owner, this)
    assert wo_cost(prod_engine, partial, this)["loss_minor"] == 300
    assert payload["production_loss_minor"] == 300
    assert payload["wip_opening_minor"] == 300 and payload["wip_ending_minor"] == 0


# --- 委外 -------------------------------------------------------------------------------


def test_subcontract_cost_column(owner: ErpUser, prod_engine: Engine):
    mfg_company(owner)
    supplier = owner.supplier("精工電鍍")
    x = owner.item("鋼料 X", code="X", item_type="material", stock_unit="公斤")
    p = owner.item(
        "電鍍件 P",
        code="P",
        item_type="semi",
        replenish="subcontract",
        default_supplier_id=supplier,
    )
    owner.bom(p, [{"component_item_id": x, "qty": "1"}])
    owner.receive(supplier, x, "10", 5000)
    wo = owner.work_order(
        p, "4", subcontract=True, supplier_id=supplier, subcontract_unit_price_minor=12500
    )
    # 發料 5 公斤到協力廠，完工 4（協力廠倉倒扣 4 公斤 20000）＋加工費 500 元
    issue(owner, wo, {x: "5"})
    fg = receive_fg(owner, wo, "4", fee_net=500, fee_tax_type="taxable")
    month = this_month()
    payload = close(owner, month)
    assert fg_cost(prod_engine, fg) == [70000]
    row = wo_cost(prod_engine, wo, month)
    assert cols(row, "in") == (20000, 0, 0, 50000)
    assert cols(row, "out") == (20000, 0, 0, 50000)
    assert payload["subcontract_minor"] == 50000 and payload["fg_receipt_minor"] == 70000
    assert payload["issue_minor"] == 20000
    # 協力廠倉剩 1 公斤、總倉 5 公斤
    assert payload["ending_inventory"]["material"] == {
        "warehouse": 25000,
        "store": 0,
        "subcontractor": 5000,
    }
    assert payload["ending_inventory"]["semi"]["warehouse"] == 70000
    moves = owner.ok(owner.get(f"{PERIODS}/{month}/work-orders/{wo}"))["moves"]
    fee = next(m for m in moves if m["label"] == "委外加工費")
    assert (fee["doc_id"], fee["value_minor"]) == (fg, 50000)
    assert sum(m["value_minor"] for m in moves) == 0


# --- 恆等式 -------------------------------------------------------------------------------


def test_wip_identity(owner: ErpUser, prod_engine: Engine):
    """退料、作廢的領料與完工入庫、損失、部分完工、跨月結轉：每個月份的 payload 都滿足恆等式。"""
    first, prior, this = months()
    mfg_company(owner, first)
    day = first.isoformat()
    supplier = owner.supplier("原料行")
    x = owner.item("原料 X", code="X", item_type="material", stock_unit="公斤")
    y = owner.item("原料 Y", code="Y", item_type="material", stock_unit="公斤")
    p1 = owner.item("成品 P1", code="P1", item_type="finished")
    p2 = owner.item("成品 P2", code="P2", item_type="finished")
    owner.bom(p1, [{"component_item_id": x, "qty": "3"}, {"component_item_id": y, "qty": "1"}])
    owner.bom(p2, [{"component_item_id": x, "qty": "1"}])
    owner.receive(supplier, x, "40", 333, doc_date=day)
    owner.receive(supplier, y, "9", 777, doc_date=day)
    a = owner.work_order(p1, "7", doc_date=day)
    b = owner.work_order(p2, "5", doc_date=day)
    issue(owner, a, {x: "10", y: "3"}, day)
    voided = issue(owner, a, {y: "1"}, day)
    assert owner.verb(ISSUES, voided, "void", {"reason": "領錯"}).status_code == 200
    material_return(owner, a, {x: "1"}, day)
    receive_fg(owner, a, "3", day, hours="1.25")
    gone = receive_fg(owner, b, "2", day, hours="0.75")
    assert owner.verb(FG_RECEIPTS, gone, "void", {"reason": "數量錯"}).status_code == 200
    assert fg_cost(prod_engine, gone) == [None, None]
    issue(owner, b, {x: "3"}, day)
    close(owner, prior, 12345, 6789)
    assert fg_cost(prod_engine, gone) == [0, 0]
    # 本月：A 完工剩下的 4，B 結案（沒有入庫 → 損失）
    receive_fg(owner, a, "4")
    assert owner.verb(WORK_ORDERS, b, "close").status_code == 200
    payload = close(owner, this, 1001, 333)
    assert payload["wip_ending_minor"] == 0
    for wo in (a, b):
        assert cols(wo_cost(prod_engine, wo, this), "end") == (0, 0, 0, 0)
