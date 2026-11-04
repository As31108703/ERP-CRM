"""正式模式開放商機（子專案 2 §5.8）：建立、修改、封存、跟進、分頁讀取與失單原因。"""

import uuid

from sqlalchemy import Engine, event, text
from sqlmodel import Session

from src.core.problem import Problem
from src.modules.crm import invariants
from src.platform import records
from tests.erp.helpers import DEALS, ErpUser
from tests.prod_helpers import error

AUDIT = "/api/v1/company/audit"


def test_deals_open_in_production(owner: ErpUser):
    owner.ready()
    customer = owner.create_customer("客戶甲")
    deal = owner.deal(customer, amount_minor=100000)
    assert (
        owner.patch(f"{DEALS}/{deal}", {"name": "年度合約（改）"}, record_version=1).status_code
        == 200
    )
    res = owner.post(f"{DEALS}/{deal}/followups", {"note": "打電話確認需求"})
    assert res.status_code == 200, res.text
    page = owner.ok(owner.get("/api/v1/crm/records?collection=deals"))
    assert [i["id"] for i in page["items"]] == [deal]
    assert page["next_cursor"] is None
    item = page["items"][0]
    assert (item["name"], item["row_version"], item["suggest_deal_lost"]) == (
        "年度合約（改）",
        2,
        False,
    )
    # 失單一定要有原因
    res = owner.patch(f"{DEALS}/{deal}", {"status": "lost"}, record_version=2)
    assert error(res) == (422, "lost_reason_required")
    res = owner.patch(
        f"{DEALS}/{deal}", {"status": "lost", "lost_reason": "預算刪減"}, record_version=2
    )
    assert res.status_code == 200, res.text
    assert owner.post(f"{DEALS}/{deal}/archive", record_version=3).status_code == 200
    assert owner.post(f"{DEALS}/{deal}/restore", record_version=4).status_code == 200
    items = owner.ok(owner.get(AUDIT))["items"]
    labels = {i["event"]: i["event_label"] for i in items}
    assert (labels["deal.archive"], labels["deal.restore"]) == ("封存商機", "還原商機")
    target = next(i for i in items if i["event"] == "deal.archive")
    assert target["target_label"] == "商機"


def test_check_deals_loads_only_touched(owner: ErpUser, prod_engine: Engine):
    """正式模式的失單原因檢查只載入本次寫入的商機（不掃整家公司）。"""
    company = owner.ready()
    customer = owner.create_customer("客戶甲")
    good = owner.deal(customer, name="好商機")
    bad = owner.deal(customer, name="壞商機")
    # 繞過命令直接寫出不合規的資料：沒有被寫入的商機不應被檢查
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE crm_record SET status = 'lost', lost_reason = NULL WHERE id = :i"),
            {"i": bad},
        )
    c = uuid.UUID(company)
    statements: list[tuple[str, object]] = []

    def capture(_conn, _cursor, statement, parameters, _context, _many):  # type: ignore[no-untyped-def]
        statements.append((statement, parameters))

    with Session(prod_engine) as db:
        db.info[records.MODE_KEY] = records.PRODUCTION
        db.info[invariants.TOUCHED_KEY] = {(c, uuid.UUID(good))}
        event.listen(prod_engine, "before_cursor_execute", capture)
        try:
            invariants.check_deals(db, company)
        finally:
            event.remove(prod_engine, "before_cursor_execute", capture)
        crm_reads = [(s, p) for s, p in statements if "crm_record" in s]
        assert len(crm_reads) == 1
        statement, params = crm_reads[0]
        assert "crm_record.status" not in statement.split("WHERE", 1)[-1]
        assert uuid.UUID(good) in dict(params).values()  # type: ignore[arg-type]
        # 本次寫入的商機不合規時照樣擋下
        db.info[invariants.TOUCHED_KEY] = {(c, uuid.UUID(bad))}
        try:
            invariants.check_deals(db, company)
        except Problem as exc:
            assert (exc.status, exc.code) == (422, "lost_reason_required")
        else:
            raise AssertionError("沒有擋下失單原因空白的商機")
