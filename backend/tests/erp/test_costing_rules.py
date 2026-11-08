"""成本結算的規則（子專案 2 §5.6）：依序結算與前置條件、已結算月份擋住補單、重新開啟、
只有結算與重新開啟會寫 `cost_minor`、月份狀態。"""

import uuid
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.modules.erp.costing import api as costing_api
from src.modules.erp.costing import hooks
from src.modules.erp.inventory import ledger
from src.modules.erp.sales import api as sales_api
from src.modules.erp.sales.api import ChannelOrder, ChannelOrderLine
from src.platform.events import TAIPEI
from tests.erp.helpers import (
    ADJUSTMENTS,
    PERIODS,
    RECEIPTS,
    SALES_ORDERS,
    TRANSFERS,
    ErpUser,
    erp_ctx,
)
from tests.prod_helpers import error


def _rows(engine: Engine, sql: str, **params: object) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def _months() -> tuple[date, str, str]:
    """(上個月 1 號, 上個月 YYYYMM, 本月 YYYYMM)。"""
    this = datetime.now(TAIPEI).date().replace(day=1)
    prior = (this - timedelta(days=1)).replace(day=1)
    return prior, prior.strftime("%Y%m"), this.strftime("%Y%m")


def _reasons(res: Any) -> list[str]:
    assert error(res) == (409, "period_not_ready"), res.text
    return res.json()["error"]["detail"]["reasons"]


def _adjust(owner: ErpUser, item: str, house: str, direction: str, day: str | None = None) -> str:
    body: dict[str, Any] = {
        "reason": "other",
        "lines": [{"item_id": item, "warehouse_id": house, "direction": direction, "qty": "1"}],
    }
    if day is not None:
        body["doc_date"] = day
    return owner.post_doc(ADJUSTMENTS, body)


@pytest.fixture
def blocking() -> Iterator[None]:
    costing_api.close_preconditions.register("test_block", lambda db, c, m: ["測試條件不通過"])
    yield
    costing_api.close_preconditions.unregister("test_block")


def test_order_and_preconditions(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings, blocking: None
):
    first, prior, this = _months()
    company = owner.ready()
    owner.set_opening(first.isoformat())
    main = owner.main_warehouse()
    store = owner.warehouse("中山店", kind="store")
    item = owner.item("茉莉綠茶")
    # 跳過上個月
    assert "上個月份尚未結算" in _reasons(owner.close_month(this))
    checks = owner.ok(owner.get(f"{PERIODS}/{this}/checks"))
    assert {"code": "prior_month_open", "message": "上個月份尚未結算"} in checks["preconditions"]
    # 以 close_preconditions.register 加入的條件會擋
    assert "測試條件不通過" in _reasons(owner.close_month(prior))
    checks = owner.ok(owner.get(f"{PERIODS}/{prior}/checks"))
    assert checks["preconditions"] == [{"code": "test_block", "message": "測試條件不通過"}]
    costing_api.close_preconditions.unregister("test_block")
    # 月底任何倉庫為負不能結算
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        ledger.post_moves(
            ctx,
            [
                ledger.MoveIn(
                    item_id=uuid.UUID(item),
                    warehouse_id=uuid.UUID(store),
                    qty=Decimal(-2),
                    move_kind="adjust_out",
                    reason="other",
                    doc_kind="inv_adjust",
                    doc_id=uuid.uuid4(),
                    doc_line_id=None,
                    doc_date=first,
                )
            ],
            allow_negative=True,
        )
    reasons = _reasons(owner.close_month(prior))
    assert any("中山店" in r and "茉莉綠茶" in r and "-2" in r for r in reasons)
    checks = owner.ok(owner.get(f"{PERIODS}/{prior}/checks"))
    assert checks["negative"] == [
        {"item_id": item, "item_name": "茉莉綠茶", "warehouse_name": "中山店", "on_hand": "-2"}
    ]
    assert checks["preconditions"] == []
    owner.stock(item, store, "2")
    # 有草稿而未勾選不能結算；勾選後可以
    owner.create_doc(
        TRANSFERS,
        {
            "doc_date": first.isoformat(),
            "from_warehouse_id": main,
            "to_warehouse_id": store,
            "lines": [{"item_id": item, "qty": "1"}],
        },
    )
    checks = owner.ok(owner.get(f"{PERIODS}/{prior}/checks"))
    assert checks == {
        "drafts": [{"doc_kind": "inv_transfer", "label": "調撥單", "count": 1}],
        "negative": [],
        "preconditions": [],
    }
    [reason] = _reasons(owner.close_month(prior))
    assert "調撥單 1 張" in reason
    res = owner.close_month(prior, acknowledge_drafts=True)
    assert res.status_code == 200, res.text
    # 已結算的月份不能再結算；上個月已結算之後本月可以
    assert "已經結算過了" in _reasons(owner.close_month(prior, acknowledge_drafts=True))[0]
    assert owner.ok(owner.get(f"{PERIODS}/{this}/checks"))["preconditions"] == []
    assert owner.close_month(this).status_code == 200
    # 稽核：命令本身的「成本結算」一筆，記下月份
    audits = _rows(
        prod_engine, "SELECT * FROM audit_log WHERE event = 'cost.close' ORDER BY at, id"
    )
    assert [a["changes"]["yyyymm"]["to"] for a in audits] == [prior, this]


def test_future_month_and_invalid_month(owner: ErpUser):
    owner.ready()
    _first, _prior, this = _months()
    later = (datetime.now(TAIPEI).date().replace(day=28) + timedelta(days=10)).strftime("%Y%m")
    assert "還沒到" in _reasons(owner.close_month(later))[0]
    assert error(owner.close_month("2026-1")) == (422, "month_invalid")
    assert error(owner.post(f"{PERIODS}/{this}/close", {"x": 1})) == (422, "payload_invalid")


def test_closed_month_blocks_create_post_void_and_redate(owner: ErpUser):
    first, prior, this = _months()
    owner.ready()
    owner.set_opening(first.isoformat())
    main = owner.main_warehouse()
    store = owner.warehouse("中山店", kind="store")
    item = owner.item("茉莉綠茶")
    supplier = owner.supplier()
    receipt = owner.receive(supplier, item, "10", 1000, first.isoformat(), main)
    transfer = {
        "from_warehouse_id": main,
        "to_warehouse_id": store,
        "lines": [{"item_id": item, "qty": "1"}],
    }
    old_draft = owner.create_doc(TRANSFERS, {**transfer, "doc_date": first.isoformat()})
    new_draft = owner.create_doc(TRANSFERS, transfer)
    assert owner.close_month(prior, acknowledge_drafts=True).status_code == 200
    m = first.month
    message = f"{m} 月的成本已經結算。要補 {m} 月的單據，請先請會計重新開啟 {m} 月成本"
    results = [
        owner.post(TRANSFERS, {**transfer, "doc_date": first.isoformat()}),
        owner.verb(TRANSFERS, old_draft, "post"),
        owner.verb(RECEIPTS, receipt, "void", {"reason": "打錯"}),
        owner.update_doc(TRANSFERS, new_draft, {"doc_date": first.isoformat()}),
    ]
    for res in results:
        assert error(res) == (409, "period_closed"), res.text
        assert res.json()["error"]["message"] == message
    # 本月照常
    assert owner.verb(TRANSFERS, new_draft, "post").status_code == 200


def test_closed_month_does_not_block_orders(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    """訂單不寫庫存也不寫會計：已結算月份的訂單仍可建立、確認、作廢，通路訂單也能建立與取消；
    開帳日之前的訂單照樣擋下。"""
    first, prior, _this = _months()
    company = owner.ready()
    owner.set_opening(first.isoformat())
    owner.item("茉莉綠茶", code="TEA-1", sale_price_minor=30000)
    item = owner.item("烏龍茶")
    customer = owner.create_customer("客戶甲")
    channel = owner.channel()
    lines = [{"item_id": item, "qty": "1", "unit_price_minor": 1000}]
    old_day = first.isoformat()
    draft = owner.create_doc(
        SALES_ORDERS, {"customer_id": customer, "lines": lines, "doc_date": old_day}
    )
    confirmed = owner.confirmed_order(customer, lines, doc_date=old_day)

    def _channel(no: str) -> ChannelOrder:
        return ChannelOrder(
            channel_account_id=uuid.UUID(channel),
            channel_order_no=no,
            placed_at=datetime(first.year, first.month, 1, 12, tzinfo=TAIPEI),
            lines=[ChannelOrderLine(qty=Decimal(1), unit_price_minor=30000, item_code="TEA-1")],
            order_total=300,
            buyer={"name": "王小明", "phone": "0912345678", "email": None, "address": "台北市"},
        )

    assert owner.close_month(prior, acknowledge_drafts=True).status_code == 200
    # 已結算月份：建立、確認、作廢都照常
    assert owner.verb(SALES_ORDERS, draft, "confirm").status_code == 200
    res = owner.verb(SALES_ORDERS, confirmed, "void", {"reason": "客戶取消"})
    assert res.status_code == 200, res.text
    created = owner.post(
        SALES_ORDERS, {"customer_id": customer, "lines": lines, "doc_date": old_day}
    )
    assert created.status_code == 200, created.text
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        result = sales_api.create_channel_order(ctx, _channel("W-OLD"))
    assert result.created is True and result.order_id is not None
    assert owner.doc(SALES_ORDERS, str(result.order_id))["doc_date"] == old_day
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        cancelled = sales_api.cancel_channel_order(ctx, uuid.UUID(channel), "W-OLD", "買家取消")
    assert cancelled == result.order_id
    assert owner.doc(SALES_ORDERS, str(result.order_id))["status"] == "voided"
    # 開帳日仍然擋
    before = (first - timedelta(days=1)).isoformat()
    res = owner.post(SALES_ORDERS, {"customer_id": customer, "lines": lines, "doc_date": before})
    assert error(res) == (409, "before_opening"), res.text


def test_backdated_outflow_warns_month_end_negative(owner: ErpUser):
    """補登上個月的出庫：目前的庫存夠就照常過帳，但上個月底的庫存變成負數時，
    寫入回應帶 `month_end_negative` 提醒（code + label）。"""
    first, prior, _this = _months()
    owner.ready()
    owner.set_opening(first.isoformat())
    main = owner.main_warehouse()
    item = owner.item("茉莉綠茶")
    supplier = owner.supplier()
    owner.receive(supplier, item, "2", 1000, first.isoformat())
    owner.receive(supplier, item, "10", 1000)

    def _post_out(qty: str, day: str | None) -> Any:
        body: dict[str, Any] = {
            "reason": "other",
            "lines": [{"item_id": item, "warehouse_id": main, "direction": "out", "qty": qty}],
        }
        if day is not None:
            body["doc_date"] = day
        doc = owner.create_doc(ADJUSTMENTS, body)
        res = owner.verb(ADJUSTMENTS, doc, "post")
        assert res.status_code == 200, res.text
        return res.json()["warnings"]

    # 上個月底還有 1 件：不提醒
    assert _post_out("1", first.isoformat()) == []
    # 上個月底變成 −2：照常過帳，帶提醒
    [warning] = _post_out("3", first.isoformat())
    assert warning["code"] == "month_end_negative"
    m = first.month
    assert warning["label"].startswith(f"總倉的『茉莉綠茶』在 {m} 月底的庫存會是 -2 個。")
    assert "作廢這張單據" in warning["label"]
    assert warning["detail"]["yyyymm"] == prior
    assert (warning["detail"]["item_id"], warning["detail"]["qty"]) == (item, "-2")
    assert owner.balances(main)[(item, main)] == "8"
    # 本月的出庫不檢查月底
    assert _post_out("1", None) == []


def test_reopen(owner: ErpUser, prod_engine: Engine):
    first, prior, this = _months()
    owner.ready()
    owner.set_opening(first.isoformat())
    main = owner.main_warehouse()
    item = owner.item("茉莉綠茶")
    supplier = owner.supplier()
    owner.receive(supplier, item, "10", 1000, doc_date=first.isoformat())
    old = _adjust(owner, item, main, "out", first.isoformat())
    assert owner.close_month(prior).status_code == 200
    new = _adjust(owner, item, main, "out")
    assert owner.close_month(this).status_code == 200
    # 只能重開最近一個月
    assert _reasons(owner.reopen_month(prior)) == ["只能重新開啟最近一個已結算的月份"]
    # 總帳已鎖定
    # 暫時改成「已鎖定」，結束後還原成原本登記的掛鉤（會計模組的 period_locked），不是 None
    previous = hooks._period_locked
    hooks.set_period_locked(lambda db, c, m: True)
    try:
        res = owner.reopen_month(this)
        assert error(res) == (409, "period_locked")
        assert "鎖定" in res.json()["error"]["message"]
    finally:
        hooks.set_period_locked(previous)
    res = owner.reopen_month(this)
    assert res.status_code == 200, res.text
    cost = "SELECT cost_minor FROM inv_move WHERE doc_id = CAST(:d AS uuid)"
    assert [r["cost_minor"] for r in _rows(prod_engine, cost, d=new)] == [None]
    assert [r["cost_minor"] for r in _rows(prod_engine, cost, d=old)] == [1000]
    assert _rows(prod_engine, "SELECT 1 FROM cst_item_cost WHERE yyyymm = :m", m=this) == []
    closed = _rows(
        prod_engine,
        "SELECT id FROM evt_business_event WHERE event_type = 'cost.period_closed' "
        "AND payload->>'yyyymm' = :m",
        m=this,
    )
    [reopened] = _rows(
        prod_engine,
        "SELECT * FROM evt_business_event WHERE event_type = 'cost.period_reopened'",
    )
    assert reopened["reverses_event_id"] == closed[0]["id"]
    assert reopened["payload"] == {
        "schema": 1,
        "yyyymm": this,
        "reverses_event_id": closed[0]["id"],
    }
    periods = owner.ok(owner.get(PERIODS))
    assert [(p["yyyymm"], p["status"]) for p in periods] == [(prior, "closed"), (this, "open")]
    # 可以再結算
    assert owner.close_month(this).status_code == 200
    assert [r["cost_minor"] for r in _rows(prod_engine, cost, d=new)] == [1000]


def test_only_close_and_reopen_write_cost(owner: ErpUser, prod_engine: Engine):
    """R-F12：過帳、作廢都不寫 cost_minor；只有結算寫入、重新開啟清除。"""
    _first, _prior, this = _months()
    owner.ready()
    main = owner.main_warehouse()
    item = owner.item("茉莉綠茶")
    owner.receive(owner.supplier(), item, "10", 1000)
    out = _adjust(owner, item, main, "out")
    voided = _adjust(owner, item, main, "out")
    assert owner.verb(ADJUSTMENTS, voided, "void", {"reason": "打錯"}).status_code == 200
    _adjust(owner, item, main, "in")
    every = "SELECT cost_minor FROM inv_move ORDER BY id"
    assert {r["cost_minor"] for r in _rows(prod_engine, every)} == {None}
    assert owner.close_month(this).status_code == 200
    costs = [r["cost_minor"] for r in _rows(prod_engine, every)]
    # 進貨（有估價的取得）不寫；調整出、作廢的原異動與反向異動、調整入都以平均成本寫入
    assert costs == [None, 1000, 1000, 1000, 1000]
    assert owner.doc(ADJUSTMENTS, out)["status"] == "posted"
    assert owner.reopen_month(this).status_code == 200
    assert {r["cost_minor"] for r in _rows(prod_engine, every)} == {None}


def test_period_status(owner: ErpUser, prod_engine: Engine):
    first, prior, this = _months()
    company = owner.ready()
    owner.set_opening(first.isoformat())
    before = (first - timedelta(days=1)).strftime("%Y%m")
    with Session(prod_engine) as db:
        assert costing_api.period_status(db, uuid.UUID(company), before) == "not_applicable"
        assert costing_api.period_status(db, uuid.UUID(company), prior) == "open"
    periods = owner.ok(owner.get(PERIODS))
    assert periods == [
        {
            "yyyymm": prior,
            "status": "open",
            "status_label": "未結算",
            "closed_at": None,
            "closed_by": None,
        },
        {
            "yyyymm": this,
            "status": "open",
            "status_label": "未結算",
            "closed_at": None,
            "closed_by": None,
        },
    ]
    assert owner.close_month(prior).status_code == 200
    with Session(prod_engine) as db:
        assert costing_api.period_status(db, uuid.UUID(company), prior) == "closed"
    [closed, _open] = owner.ok(owner.get(PERIODS))
    assert closed["status"] == "closed" and closed["closed_at"] and closed["closed_by"]
