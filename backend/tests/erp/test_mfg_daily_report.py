"""正式模式的生產日報表（子專案 2 §5.9）：依日期分組的領料、倒扣、退料與完工，作廢的單據不算，
XLSX 下載，區間上限。"""

import io
from datetime import date, timedelta
from typing import Any

from openpyxl import load_workbook

from tests.erp.helpers import (
    DAILY_REPORT,
    FG_RECEIPTS,
    ISSUES,
    MAT_RETURNS,
    WORK_ORDERS,
    ErpUser,
)
from tests.prod_helpers import error

SOURCE = "mfg_work_order"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _line(item: str, qty: str = "1", **fields: Any) -> dict[str, Any]:
    return {"component_item_id": item, "qty": qty, **fields}


def _material(user: ErpUser, wo: str, item: str) -> str:
    return next(m["id"] for m in user.doc(WORK_ORDERS, wo)["materials"] if m["item_id"] == item)


def _post(user: ErpUser, base: str, body: dict[str, Any]) -> str:
    doc_id = user.create_doc(base, body)
    res = user.verb(base, doc_id, "post")
    assert res.status_code == 200, res.text
    return doc_id


def test_daily_rows_and_xlsx(owner: ErpUser):
    owner.ready("manufacturing")
    # 開帳日改到上個月 1 號，單據日期用上個月的兩天（不受今天是幾號影響）
    first = (date.today().replace(day=1) - timedelta(days=1)).replace(day=1)
    owner.set_opening(first.isoformat())
    day1, day2 = first + timedelta(days=9), first + timedelta(days=10)
    main = owner.main_warehouse()
    f = owner.item("成品", code="F1", item_type="finished")
    s = owner.item("半成品", code="S1", item_type="semi", stock_unit="個")
    x = owner.item("鋼料", code="X1", item_type="material", stock_unit="公斤")
    owner.bom(f, [_line(s, "1"), _line(x, "2", backflush=False)])
    _post(
        owner,
        "/api/v1/inventory/openings",
        {
            "doc_date": first.isoformat(),
            "lines": [
                {"item_id": s, "warehouse_id": main, "qty": "50", "unit_cost_minor": 0},
                {"item_id": x, "warehouse_id": main, "qty": "50", "unit_cost_minor": 0},
            ],
        },
    )
    wo = owner.work_order(f, "10", doc_date=day1.isoformat())
    mx = _material(owner, wo, x)
    # 第 1 天：領鋼料 20 公斤；另一張領料單作廢，不出現
    _post(
        owner,
        ISSUES,
        {
            "work_order_id": wo,
            "doc_date": day1.isoformat(),
            "lines": [{"wo_material_id": mx, "qty": "20"}],
        },
    )
    voided = _post(
        owner,
        ISSUES,
        {
            "work_order_id": wo,
            "doc_date": day1.isoformat(),
            "over_issue_reason": "試做",
            "lines": [{"wo_material_id": mx, "qty": "3"}],
        },
    )
    assert owner.verb(ISSUES, voided, "void", {"reason": "領錯"}).status_code == 200
    # 第 2 天：退鋼料 1.5、完工 4（倒扣半成品 4）工時 6；作廢的完工入庫不出現
    _post(
        owner,
        MAT_RETURNS,
        {
            "work_order_id": wo,
            "doc_date": day2.isoformat(),
            "lines": [{"wo_material_id": mx, "qty": "1"}],
        },
    )
    owner.fg_receipt(wo, "4", hours="6", doc_date=day2.isoformat())
    gone = owner.fg_receipt(wo, "2", hours="1", doc_date=day2.isoformat())
    assert owner.verb(FG_RECEIPTS, gone, "void", {"reason": "填錯"}).status_code == 200
    wo_no = owner.doc(WORK_ORDERS, wo)["doc_no"]

    q = f"from={first.isoformat()}&to={(first + timedelta(days=20)).isoformat()}"
    data = owner.ok(owner.get(f"{DAILY_REPORT}?{q}"))
    assert data["footnote"] == "本報表欄位依一般實務設計，法定格式未查到明確規定。"
    assert data["days"] == [
        {
            "date": day1.isoformat(),
            "rows": [
                {
                    "work_order_id": wo,
                    "doc_no": wo_no,
                    "item_id": f,
                    "item_name": "成品",
                    "issued": [{"item_id": x, "name": "鋼料", "qty": "20", "unit": "公斤"}],
                    "sent": [],
                    "returned": [],
                    "fg_qty": "0",
                    "labor_hours": None,
                }
            ],
        },
        {
            "date": day2.isoformat(),
            "rows": [
                {
                    "work_order_id": wo,
                    "doc_no": wo_no,
                    "item_id": f,
                    "item_name": "成品",
                    "issued": [{"item_id": s, "name": "半成品", "qty": "4", "unit": "個"}],
                    "sent": [],
                    "returned": [{"item_id": x, "name": "鋼料", "qty": "1", "unit": "公斤"}],
                    "fg_qty": "4",
                    "labor_hours": "6",
                }
            ],
        },
    ]

    res = owner.get(f"{DAILY_REPORT}?{q}&format=xlsx")
    assert res.status_code == 200, res.text
    assert res.headers["content-type"] == XLSX
    assert "attachment" in res.headers["content-disposition"]
    sheet = load_workbook(io.BytesIO(res.content)).active
    cells = [[c for c in row if c is not None] for row in sheet.iter_rows(values_only=True)]
    assert [f"日期 {day1.isoformat()}"] in cells
    assert [f"日期 {day2.isoformat()}"] in cells
    assert [wo_no, "成品", "半成品 4 個", "鋼料 1 公斤", 4, 6] in cells
    assert cells[-1] == ["本報表欄位依一般實務設計，法定格式未查到明確規定。"]

    # 區間 93 天 422；92 天可以
    start = date(2026, 1, 1)
    res = owner.get(f"{DAILY_REPORT}?from={start}&to={start + timedelta(days=92)}")
    assert error(res) == (422, "payload_invalid")
    assert "92 天" in res.json()["error"]["message"]
    assert (
        owner.get(f"{DAILY_REPORT}?from={start}&to={start + timedelta(days=91)}").status_code == 200
    )
    assert error(owner.get(f"{DAILY_REPORT}?from=2026-02-01&to=2026-01-01")) == (
        422,
        "payload_invalid",
    )
    assert error(owner.get(f"{DAILY_REPORT}?to=2026-01-01")) == (422, "query_invalid")
    assert error(owner.get(f"{DAILY_REPORT}?{q}&format=pdf")) == (422, "query_invalid")


def test_daily_report_permissions(make_prod_client, prod_engine):
    from tests.erp.helpers import add_member

    app = make_prod_client()
    owner = ErpUser(app.app, prod_engine, "owner@example.com")
    company = owner.ready("manufacturing")
    sales = ErpUser(app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, company, "sales")
    q = "from=2026-11-01&to=2026-11-02"
    assert sales.get(f"{DAILY_REPORT}?{q}").status_code == 403
    keeper = ErpUser(app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, company, "warehouse")
    assert keeper.ok(keeper.get(f"{DAILY_REPORT}?{q}")) == {
        "from": "2026-11-01",
        "to": "2026-11-02",
        "days": [],
        "footnote": "本報表欄位依一般實務設計，法定格式未查到明確規定。",
    }
