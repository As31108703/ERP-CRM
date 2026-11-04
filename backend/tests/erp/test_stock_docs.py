"""庫存單據（子專案 2 §5.4）：期初開帳、調撥、調整的過帳與作廢、重送、數量、跨公司與日期檢查。"""

import uuid
from datetime import date, timedelta
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.modules.erp.inventory import ledger, opening
from src.modules.erp.inventory.api import opening_value
from src.modules.erp.inventory.ledger_entity import OpeningRow
from tests.erp.helpers import ADJUSTMENTS, COUNTS, OPENINGS, TRANSFERS, ErpUser, add_member, erp_ctx
from tests.prod_helpers import TAX_IDS, error


def _events(engine: Engine, event_type: str | None = None) -> list[dict]:
    sql = "SELECT * FROM evt_business_event"
    params = {}
    if event_type is not None:
        sql += " WHERE event_type = :t"
        params["t"] = event_type
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql + " ORDER BY id"), params)]


def _count(engine: Engine, sql: str, **params: object) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text(sql), params).scalar_one())


def test_opening_post_and_value(owner: ErpUser, prod_engine: Engine):
    company = owner.ready()
    main = owner.main_warehouse()
    item = owner.item("茉莉綠茶")
    opening_day = owner.opening_date()
    body = {
        "doc_date": "2030-05-05",
        "lines": [{"item_id": item, "warehouse_id": main, "qty": "4", "unit_cost_minor": 1250}],
    }
    doc_id = owner.create_doc(OPENINGS, body)
    doc = owner.doc(OPENINGS, doc_id)
    assert doc["doc_date"] == opening_day and doc["doc_no"].startswith("OB-")
    assert doc["lines"][0]["unit_cost_minor"] == 1250
    assert (doc["lines"][0]["cost_minor"], doc["total_cost_minor"]) == (5000, 5000)
    assert owner.verb(OPENINGS, doc_id, "post").status_code == 200
    doc = owner.doc(OPENINGS, doc_id)
    assert (doc["status"], doc["doc_date"], doc["next_action"]) == ("posted", opening_day, None)
    assert doc["void"]["allowed"] is True
    c = uuid.UUID(company)
    with Session(prod_engine) as db:
        assert ledger.on_hand(db, c, uuid.UUID(item), uuid.UUID(main)) == 4
        assert opening_value(db, c) == {"goods": 5000}
    assert [e["event_type"] for e in _events(prod_engine)] == ["inventory.available_changed"]
    [event] = _events(prod_engine)
    assert event["occurred_on"].isoformat() == opening_day and event["doc_kind"] == "inv_opening"
    # 作廢：反向異動讓期初金額歸零
    assert owner.verb(OPENINGS, doc_id, "void", {"reason": "數量打錯"}).status_code == 200
    with Session(prod_engine) as db:
        assert opening_value(db, c) == {}
        assert ledger.on_hand(db, c, uuid.UUID(item), uuid.UUID(main)) == 0
    items = owner.ok(owner.get("/api/v1/company/audit?event=opening.post"))["items"]
    assert (items[0]["event_label"], items[0]["target_label"]) == ("過帳期初開帳單", "期初開帳單")


def test_opening_service_for_migration(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    """子專案 6 搬遷以系統身分呼叫服務函式：來源為搬遷批次，建立與過帳的人記代表的帳號。"""
    company = owner.ready()
    main = owner.main_warehouse()
    item = owner.item("茉莉綠茶", lot_tracked=True, shelf_life_days=30)
    batch = uuid.uuid4()
    body = {
        "lines": [
            {
                "item_id": item,
                "warehouse_id": main,
                "qty": "6",
                "unit_cost_minor": 101,
                "lot_no": "A1",
            }
        ]
    }
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        ctx.actor_kind = "system"
        ctx.on_behalf_of_account_id = owner.account_id
        doc_id = opening.create_opening(ctx, body, source_kind="migration_batch", source_id=batch)
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        ctx.actor_kind = "system"
        ctx.on_behalf_of_account_id = owner.account_id
        opening.post_opening(ctx, doc_id, 1)
    with Session(prod_engine) as db:
        doc = db.get(OpeningRow, {"workspace_id": uuid.UUID(company), "id": doc_id})
        assert doc is not None
        assert (doc.status, doc.source_kind, doc.source_id) == ("posted", "migration_batch", batch)
        assert doc.created_by == owner.account_id and doc.posted_by == owner.account_id
        assert ledger.on_hand(db, uuid.UUID(company), uuid.UUID(item), uuid.UUID(main)) == 6
        assert opening_value(db, uuid.UUID(company)) == {"goods": 606}
        expiry = db.execute(text("SELECT expiry_date FROM inv_lot")).scalar_one()
    assert expiry == doc.doc_date + timedelta(days=30)
    [event] = _events(prod_engine)
    assert (event["actor_kind"], event["actor_account_id"]) == ("system", owner.account_id)


def test_transfer_post_void(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    main = owner.main_warehouse()
    store = owner.warehouse("中山店", kind="store")
    item = owner.item("茉莉綠茶")
    owner.stock(item, main, "5")
    doc_id = owner.post_doc(
        TRANSFERS,
        {
            "doc_date": owner.opening_date(),
            "from_warehouse_id": main,
            "to_warehouse_id": store,
            "lines": [{"item_id": item, "qty": "2"}],
        },
    )
    doc = owner.doc(TRANSFERS, doc_id)
    assert (doc["from_warehouse_name"], doc["to_warehouse_name"]) == ("總倉", "中山店")
    assert owner.balances() == {(item, main): "3", (item, store): "2"}
    summary = owner.ok(owner.get(TRANSFERS))["items"][0]
    assert summary["party_name"] == "總倉 → 中山店"
    assert owner.verb(TRANSFERS, doc_id, "void", {"reason": "調錯倉"}).status_code == 200
    assert owner.balances() == {(item, main): "5"}
    reversed_rows = _count(
        prod_engine,
        "SELECT count(*) FROM inv_move WHERE doc_kind = 'inv_transfer' "
        "AND reverses_move_id IS NOT NULL",
    )
    assert reversed_rows == 2
    # 作廢只限已過帳：已作廢的再作廢 409
    assert error(owner.verb(TRANSFERS, doc_id, "void", {"reason": "再一次"})) == (409, "doc_status")
    same = {
        "doc_date": owner.opening_date(),
        "from_warehouse_id": main,
        "to_warehouse_id": main,
        "lines": [{"item_id": item, "qty": "1"}],
    }
    assert error(owner.post(TRANSFERS, same)) == (422, "payload_invalid")


def test_adjust_reason_rules(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    main = owner.main_warehouse()
    item = owner.item("茉莉綠茶")
    owner.stock(item, main, "5")
    base = {"doc_date": owner.opening_date(), "warehouse_id": main}
    bad = {**base, "reason": "scrap", "lines": [{"item_id": item, "direction": "in", "qty": "1"}]}
    assert error(owner.post(ADJUSTMENTS, bad)) == (422, "payload_invalid")
    missing = {**base, "lines": [{"item_id": item, "direction": "out", "qty": "1"}]}
    assert error(owner.post(ADJUSTMENTS, missing)) == (422, "payload_invalid")
    doc_id = owner.post_doc(
        ADJUSTMENTS,
        {**base, "reason": "scrap", "lines": [{"item_id": item, "direction": "out", "qty": "2"}]},
    )
    assert owner.balances() == {(item, main): "3"}
    [posted] = _events(prod_engine, "inventory.adjustment_posted")
    assert posted["payload"] == {
        "schema": 1,
        "warehouse_id": main,
        "reason": "scrap",
        "lines": [
            {
                "item_id": item,
                "item_type": "goods",
                "warehouse_id": main,
                "qty": "-2",
                "reason": "scrap",
            }
        ],
        "reversal": False,
    }
    with prod_engine.connect() as conn:
        move = conn.execute(text("SELECT * FROM inv_move WHERE move_kind = 'adjust_out'")).one()
    assert (move.reason, move.inflow_value_minor, move.qty) == ("scrap", None, Decimal(-2))
    assert owner.verb(ADJUSTMENTS, doc_id, "void", {"reason": "報錯"}).status_code == 200
    events = _events(prod_engine, "inventory.adjustment_posted")
    assert len(events) == 2
    reversal = events[1]
    assert reversal["payload"]["reversal"] is True
    assert reversal["reverses_event_id"] == posted["id"]
    assert reversal["payload"]["lines"][0]["qty"] == "2"
    assert owner.balances() == {(item, main): "5"}


def test_double_post_writes_once(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    main = owner.main_warehouse()
    item = owner.item("茉莉綠茶")
    owner.stock(item, main, "5")
    doc_id = owner.create_doc(
        ADJUSTMENTS,
        {
            "doc_date": owner.opening_date(),
            "warehouse_id": main,
            "reason": "other",
            "lines": [{"item_id": item, "direction": "out", "qty": "1"}],
        },
    )
    version = owner.doc(ADJUSTMENTS, doc_id)["row_version"]
    key = uuid.uuid4().hex
    path = f"{ADJUSTMENTS}/{doc_id}/post"
    first = owner.post(path, key=key, record_version=version)
    assert first.status_code == 200 and first.json()["replayed"] is False
    again = owner.post(path, key=key, record_version=version)
    assert again.status_code == 200 and again.json()["replayed"] is True
    other = owner.post(path, record_version=version + 1)
    assert error(other) == (409, "doc_status")
    where = "doc_id = :d"
    assert _count(prod_engine, f"SELECT count(*) FROM inv_move WHERE {where}", d=doc_id) == 1
    for event_type in ("inventory.adjustment_posted", "inventory.available_changed"):
        n = _count(
            prod_engine,
            f"SELECT count(*) FROM evt_business_event WHERE {where} AND event_type = :t",
            d=doc_id,
            t=event_type,
        )
        assert n == 1, event_type
    assert owner.balances() == {(item, main): "4"}


def test_quantity_rules(owner: ErpUser):
    owner.ready()
    main = owner.main_warehouse()
    whole = owner.item("瓶裝茶")
    loose = owner.item("散裝茶葉", stock_unit="公斤", allow_fraction=True)

    def line(item: str, qty: object) -> dict:
        return {
            "lines": [{"item_id": item, "warehouse_id": main, "qty": qty, "unit_cost_minor": 1}]
        }

    assert error(owner.post(OPENINGS, line(whole, "1.5"))) == (422, "quantity_fraction")
    assert error(owner.post(OPENINGS, line(whole, "1.00001"))) == (422, "quantity_invalid")
    assert error(owner.post(OPENINGS, line(whole, 1.5))) == (422, "quantity_invalid")
    assert error(owner.post(OPENINGS, line(whole, "0"))) == (422, "quantity_invalid")
    assert error(owner.post(OPENINGS, line(loose, 1.5))) == (422, "quantity_invalid")
    doc_id = owner.post_doc(OPENINGS, line(loose, "0.0001"))
    assert owner.doc(OPENINGS, doc_id)["lines"][0]["qty"] == "0.0001"
    assert owner.post_doc(OPENINGS, line(whole, 2))
    assert owner.balances() == {(loose, main): "0.0001", (whole, main): "2"}


def test_cross_company_ids_in_lines_hidden(
    erp_app: TestClient, prod_engine: Engine, owner: ErpUser
):
    owner.ready()
    main = owner.main_warehouse()
    mine = owner.item("我的商品", lot_tracked=True)
    other = ErpUser(erp_app.app, prod_engine, "other@example.com")
    other.create_company(TAX_IDS[1], name="乙公司")
    their_house = other.main_warehouse()
    their_item = other.item("乙公司的商品", lot_tracked=True)
    their_doc = other.stock(their_item, their_house, "3", lot_no="B1")
    with prod_engine.connect() as conn:
        their_lot = str(conn.execute(text("SELECT id FROM inv_lot")).scalar_one())
    store = owner.warehouse("中山店")

    def transfer(source: str, item: str, lot: str | None = None):
        line = {"item_id": item, "qty": "1"}
        if lot is not None:
            line["lot_id"] = lot
        body = {"from_warehouse_id": source, "to_warehouse_id": store, "lines": [line]}
        return owner.post(TRANSFERS, {"doc_date": owner.opening_date(), **body})

    cases = [
        (transfer(main, their_item), "item_missing"),
        (transfer(their_house, mine), "warehouse_missing"),
        (transfer(main, mine, their_lot), "lot_missing"),
    ]
    for res, code in cases:
        assert error(res) == (404, code)
        assert "乙公司" not in res.text
    assert error(owner.get(f"{OPENINGS}/{their_doc}")) == (404, "doc_missing")
    res = owner.post(f"{OPENINGS}/{their_doc}/void", {"reason": "x"}, record_version=2)
    assert error(res) == (404, "doc_missing")


def test_bundle_and_service_rejected_in_stock_docs(owner: ErpUser):
    owner.ready()
    main = owner.main_warehouse()
    store = owner.warehouse("中山店")
    single = owner.item("單品")
    bundle = owner.item(
        "禮盒", item_type="bundle", bundle_lines=[{"component_item_id": single, "qty": "2"}]
    )
    shipping = next(
        i["id"]
        for i in owner.ok(owner.get("/api/v1/inventory/items"))["items"]
        if i["code"] == "SHIPPING"
    )
    day = owner.opening_date()
    for item, code in ((bundle, "bundle_not_stocked"), (shipping, "item_not_stocked")):
        bodies = [
            (
                OPENINGS,
                {
                    "lines": [
                        {"item_id": item, "warehouse_id": main, "qty": "1", "unit_cost_minor": 1}
                    ]
                },
            ),
            (
                TRANSFERS,
                {
                    "doc_date": day,
                    "from_warehouse_id": main,
                    "to_warehouse_id": store,
                    "lines": [{"item_id": item, "qty": "1"}],
                },
            ),
            (
                ADJUSTMENTS,
                {
                    "doc_date": day,
                    "warehouse_id": main,
                    "reason": "other",
                    "lines": [{"item_id": item, "direction": "in", "qty": "1"}],
                },
            ),
        ]
        for base, body in bodies:
            res = owner.post(base, body)
            assert error(res) == (409, code), base
    res = owner.post(
        TRANSFERS,
        {
            "doc_date": day,
            "from_warehouse_id": main,
            "to_warehouse_id": store,
            "lines": [{"item_id": bundle, "qty": "1"}],
        },
    )
    assert res.json()["error"]["message"] == "組合商品沒有自己的庫存，請改用組成的單品"


def test_stale_draft_update(owner: ErpUser):
    owner.ready()
    main = owner.main_warehouse()
    store = owner.warehouse("中山店")
    item = owner.item("茉莉綠茶")
    body = {
        "doc_date": owner.opening_date(),
        "from_warehouse_id": main,
        "to_warehouse_id": store,
        "lines": [{"item_id": item, "qty": "1"}],
    }
    doc_id = owner.create_doc(TRANSFERS, body)
    first = owner.patch(f"{TRANSFERS}/{doc_id}", {"notes": "甲改的"}, record_version=1)
    assert first.status_code == 200
    second = owner.patch(f"{TRANSFERS}/{doc_id}", {"notes": "乙改的"}, record_version=1)
    assert error(second) == (409, "record_stale")
    assert second.json()["error"]["detail"]["current_version"] == 2
    assert owner.doc(TRANSFERS, doc_id)["notes"] == "甲改的"


def test_before_opening_rejected(owner: ErpUser):
    owner.ready()
    main = owner.main_warehouse()
    store = owner.warehouse("中山店")
    item = owner.item("茉莉綠茶")
    day = date.fromisoformat(owner.opening_date()) - timedelta(days=1)
    body = {
        "doc_date": day.isoformat(),
        "from_warehouse_id": main,
        "to_warehouse_id": store,
        "lines": [{"item_id": item, "qty": "1"}],
    }
    assert error(owner.post(TRANSFERS, body)) == (409, "before_opening")
    doc_id = owner.create_doc(TRANSFERS, {**body, "doc_date": owner.opening_date()})
    res = owner.patch(f"{TRANSFERS}/{doc_id}", {"doc_date": day.isoformat()}, record_version=1)
    assert error(res) == (409, "before_opening")


def test_opening_cost_hidden_without_cost_read(
    erp_app: TestClient, prod_engine: Engine, owner: ErpUser
):
    company = owner.ready()
    item = owner.item("茉莉綠茶")
    doc_id = owner.stock(item, owner.main_warehouse(), "2", unit_cost_minor=300)
    keeper = ErpUser(erp_app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, company, "warehouse")
    doc = keeper.doc(OPENINGS, doc_id)
    assert "total_cost_minor" not in doc
    assert not {"unit_cost_minor", "cost_minor"} & set(doc["lines"][0])
    assert owner.doc(OPENINGS, doc_id)["total_cost_minor"] == 600
    # 期初開帳需要 inventory:manage
    res = keeper.post(OPENINGS, {"lines": []})
    assert error(res) == (403, "permission_denied")


# --- 修正回合 1：前端送出的明細形狀、草稿作廢 --------------------------------------------


def _lot_moves(engine: Engine, doc_id: str) -> list[tuple[str, Decimal]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT l.lot_no, m.qty FROM inv_move m JOIN inv_lot l ON l.id = m.lot_id "
                "WHERE m.doc_id = :d AND m.qty < 0 ORDER BY m.id"
            ),
            {"d": doc_id},
        ).all()
    return [(lot_no, qty) for lot_no, qty in rows]


def test_opening_single_warehouse_without_line_warehouse(owner: ErpUser):
    owner.ready()
    main = owner.main_warehouse()
    item = owner.item("茉莉綠茶")
    line = {"item_id": item, "qty": "3", "unit_cost_minor": 100}
    doc_id = owner.post_doc(OPENINGS, {"lines": [line]})
    assert owner.doc(OPENINGS, doc_id)["lines"][0]["warehouse_id"] == main
    assert owner.balances() == {(item, main): "3"}
    owner.warehouse("中山店")
    res = owner.post(OPENINGS, {"lines": [line]})
    assert error(res) == (422, "warehouse_required")
    res = owner.post(OPENINGS, {"lines": [{**line, "warehouse_id": ""}]})
    assert error(res) == (422, "warehouse_required")


def test_adjust_with_only_line_warehouses(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    main = owner.main_warehouse()
    store = owner.warehouse("中山店", kind="store")
    item = owner.item("茉莉綠茶")
    owner.stock(item, main, "5")
    body = {
        "doc_date": owner.opening_date(),
        "reason": "other",
        "lines": [
            {"item_id": item, "warehouse_id": main, "direction": "out", "qty": "2"},
            {"item_id": item, "warehouse_id": store, "direction": "in", "qty": "4"},
        ],
    }
    doc_id = owner.post_doc(ADJUSTMENTS, body)
    doc = owner.doc(ADJUSTMENTS, doc_id)
    assert doc["warehouse_id"] is None
    assert [line["warehouse_name"] for line in doc["lines"]] == ["總倉", "中山店"]
    assert owner.balances() == {(item, main): "3", (item, store): "4"}
    [event] = _events(prod_engine, "inventory.adjustment_posted")
    assert event["payload"]["warehouse_id"] is None
    assert [line["warehouse_id"] for line in event["payload"]["lines"]] == [main, store]
    # 多個倉庫而明細與表頭都沒有倉庫
    missing = {**body, "lines": [{"item_id": item, "direction": "in", "qty": "1"}]}
    assert error(owner.post(ADJUSTMENTS, missing)) == (422, "warehouse_required")
    # 表頭倉庫是明細的預設值
    headed = {**missing, "warehouse_id": store}
    doc_id = owner.post_doc(ADJUSTMENTS, headed)
    assert owner.doc(ADJUSTMENTS, doc_id)["lines"][0]["warehouse_id"] == store


def test_transfer_and_adjust_out_with_lot_no(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    main = owner.main_warehouse()
    store = owner.warehouse("中山店", kind="store")
    milk = owner.item("鮮乳", lot_tracked=True)
    year = owner.opening_date()[:4]
    owner.stock(milk, main, "5", lot_no="EARLY", expiry_date=f"{year}-11-20")
    owner.stock(milk, main, "5", lot_no="LATE", expiry_date=f"{year}-12-31")
    day = owner.opening_date()
    transfer = owner.post_doc(
        TRANSFERS,
        {
            "doc_date": day,
            "from_warehouse_id": main,
            "to_warehouse_id": store,
            "lines": [{"item_id": milk, "qty": "2", "lot_no": " late ", "warehouse_id": main}],
        },
    )
    assert _lot_moves(prod_engine, transfer) == [("LATE", Decimal(-2))]
    adjust = owner.post_doc(
        ADJUSTMENTS,
        {
            "doc_date": day,
            "reason": "scrap",
            "lines": [
                {
                    "item_id": milk,
                    "warehouse_id": main,
                    "direction": "out",
                    "qty": "1",
                    "lot_no": "LATE",
                }
            ],
        },
    )
    assert _lot_moves(prod_engine, adjust) == [("LATE", Decimal(-1))]
    assert owner.doc(ADJUSTMENTS, adjust)["lines"][0]["lot_no"] == "LATE"
    unknown = {
        "doc_date": day,
        "from_warehouse_id": main,
        "to_warehouse_id": store,
        "lines": [{"item_id": milk, "qty": "1", "lot_no": "NOPE"}],
    }
    assert error(owner.post(TRANSFERS, unknown)) == (404, "lot_missing")
    # 入庫的新批號文字照常建立
    owner.post_doc(
        ADJUSTMENTS,
        {
            "doc_date": day,
            "reason": "other",
            "lines": [
                {
                    "item_id": milk,
                    "warehouse_id": store,
                    "direction": "in",
                    "qty": "1",
                    "lot_no": "NEW",
                }
            ],
        },
    )
    with prod_engine.connect() as conn:
        lots_now = set(conn.execute(text("SELECT lot_no FROM inv_lot")).scalars())
    assert lots_now == {"EARLY", "LATE", "NEW"}


def test_void_draft_documents(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    main = owner.main_warehouse()
    store = owner.warehouse("中山店")
    item = owner.item("茉莉綠茶")
    day = owner.opening_date()
    drafts = [
        (
            OPENINGS,
            {"lines": [{"item_id": item, "warehouse_id": main, "qty": "1", "unit_cost_minor": 1}]},
        ),
        (
            TRANSFERS,
            {
                "doc_date": day,
                "from_warehouse_id": main,
                "to_warehouse_id": store,
                "lines": [{"item_id": item, "qty": "1"}],
            },
        ),
        (
            ADJUSTMENTS,
            {
                "doc_date": day,
                "warehouse_id": main,
                "reason": "other",
                "lines": [{"item_id": item, "direction": "in", "qty": "1"}],
            },
        ),
        (COUNTS, {"doc_date": day, "warehouse_id": main}),
    ]
    for base, body in drafts:
        doc_id = owner.create_doc(base, body)
        assert owner.doc(base, doc_id)["void"] == {
            "allowed": True,
            "reason": None,
            "alternative": None,
        }
        assert owner.verb(base, doc_id, "void", {"reason": "不要了"}).status_code == 200, base
        doc = owner.doc(base, doc_id)
        assert (doc["status"], doc["void_reason"]) == ("voided", "不要了")
        assert doc["void"]["allowed"] is False
        assert error(owner.verb(base, doc_id, "post")) == (409, "doc_status")
    assert _count(prod_engine, "SELECT count(*) FROM inv_move") == 0
    assert _events(prod_engine) == []
