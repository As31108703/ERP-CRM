"""庫存帳（子專案 2 §5.3）：只能新增的異動、負庫存、先到期先出、可售量與一致性檢查工作。"""

import uuid
from datetime import date, time
from decimal import Decimal

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError
from sqlmodel import Session

from src.config.settings import Settings
from src.core.problem import Problem
from src.modules.erp import jobs as erp_jobs
from src.modules.erp.inventory import availability, ledger, lots
from src.modules.erp.inventory.api import available
from src.platform import jobs
from tests.erp.helpers import TRANSFERS, ErpUser, erp_ctx
from tests.prod_helpers import error


def _moves(engine: Engine, **where: str) -> list[dict]:
    sql = "SELECT * FROM inv_move"
    if where:
        sql += " WHERE " + " AND ".join(f"{k} = :{k}" for k in where)
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql + " ORDER BY id"), where)]


def test_move_table_append_only(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    item = owner.item("綠茶")
    owner.stock(item, owner.main_warehouse(), "3", unit_cost_minor=100)
    [move] = _moves(prod_engine)
    statements = [
        "UPDATE inv_move SET qty = 5",
        "UPDATE inv_move SET cost_minor = 300",
        "DELETE FROM inv_move",
        "TRUNCATE inv_move",
    ]
    for sql in statements:
        with pytest.raises(DBAPIError, match="只能新增"), prod_engine.begin() as conn:
            conn.execute(text(sql))
    # 成本結算以 SET LOCAL 開啟之後，只改 cost_minor 允許；同時改其他欄位仍拒絕
    with pytest.raises(DBAPIError, match="只能新增"), prod_engine.begin() as conn:
        conn.execute(text("SET LOCAL erp.cost_writer = 'on'"))
        conn.execute(text("UPDATE inv_move SET cost_minor = 300, qty = 4"))
    with prod_engine.begin() as conn:
        conn.execute(text("SET LOCAL erp.cost_writer = 'on'"))
        conn.execute(text("UPDATE inv_move SET cost_minor = 300"))
    [after] = _moves(prod_engine)
    assert after["cost_minor"] == 300 and after["qty"] == move["qty"]
    # SET LOCAL 只在那個交易有效
    with pytest.raises(DBAPIError, match="只能新增"), prod_engine.begin() as conn:
        conn.execute(text("UPDATE inv_move SET cost_minor = NULL"))


def test_negative_stock_rejected_with_plain_message(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    main = owner.main_warehouse()
    store = owner.warehouse("中山店", kind="store")
    tea = owner.item("茉莉綠茶", stock_unit="瓶")
    owner.stock(tea, store, "3")
    before = len(_moves(prod_engine))
    doc = owner.create_doc(
        TRANSFERS,
        {
            "doc_date": owner.opening_date(),
            "from_warehouse_id": store,
            "to_warehouse_id": main,
            "lines": [{"item_id": tea, "qty": "5"}],
        },
    )
    res = owner.verb(TRANSFERS, doc, "post")
    assert error(res) == (409, "stock_insufficient")
    body = res.json()["error"]
    assert "中山店" in body["message"] and "只剩 3 瓶" in body["message"]
    assert "要出 5 瓶" in body["message"]
    assert body["detail"]["on_hand"] == "3" and body["detail"]["requested"] == "5"
    assert body["detail"]["warehouse_name"] == "中山店"
    assert body["detail"]["item_name"] == "茉莉綠茶" and body["detail"]["unit"] == "瓶"
    # 整筆回滾：沒有異動、餘額不變、仍是草稿
    assert len(_moves(prod_engine)) == before
    assert owner.balances() == {(tea, store): "3"}
    assert owner.doc(TRANSFERS, doc)["status"] == "draft"


def test_fefo_lot_pick(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    company = owner.ready()
    main = owner.main_warehouse()
    store = owner.warehouse("中山店", kind="store")
    milk = owner.item("鮮乳", lot_tracked=True)
    year = owner.opening_date()[:4]
    owner.stock(milk, main, "5", lot_no="L-DEC", expiry_date=f"{year}-12-01")
    owner.stock(milk, main, "5", lot_no="L-NOV", expiry_date=f"{year}-11-20")
    with erp_ctx(prod_engine, prod_settings, company, commit=False) as ctx:
        picks = lots.pick_fefo(
            ctx.db, uuid.UUID(company), uuid.UUID(milk), uuid.UUID(main), Decimal(7)
        )
        nov = lots.find_lot(ctx.db, uuid.UUID(company), uuid.UUID(milk), "l-nov")
        dec = lots.find_lot(ctx.db, uuid.UUID(company), uuid.UUID(milk), " L-DEC ")
        assert nov is not None and dec is not None
        assert picks == [(nov.id, Decimal(5)), (dec.id, Decimal(2))]
        with pytest.raises(Problem) as caught:
            lots.pick_fefo(
                ctx.db, uuid.UUID(company), uuid.UUID(milk), uuid.UUID(main), Decimal(11)
            )
        assert caught.value.code == "stock_insufficient"
    # 調撥沒有指定批號：過帳依先到期先出，入庫倉的批號與出庫相同
    owner.post_doc(
        TRANSFERS,
        {
            "doc_date": owner.opening_date(),
            "from_warehouse_id": main,
            "to_warehouse_id": store,
            "lines": [{"item_id": milk, "qty": "7"}],
        },
    )
    out = _moves(prod_engine, move_kind="transfer_out")
    assert [(m["lot_id"], m["qty"]) for m in out] == [(nov.id, Decimal(-5)), (dec.id, Decimal(-2))]
    with Session(prod_engine) as db:
        c, i = uuid.UUID(company), uuid.UUID(milk)
        assert ledger.on_hand(db, c, i, uuid.UUID(store)) == 7
        assert ledger.on_hand(db, c, i, uuid.UUID(main), dec.id) == 3
        assert ledger.on_hand(db, c, i, uuid.UUID(main), nov.id) == 0


def test_available_with_bundle(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings, monkeypatch: pytest.MonkeyPatch
):
    company = owner.ready()
    main = owner.main_warehouse()
    spare = owner.warehouse("委外倉", nettable=False)
    a = owner.item("單品甲")
    b = owner.item("單品乙")
    parts = [{"component_item_id": a, "qty": "2"}, {"component_item_id": b, "qty": "1"}]
    bundle = owner.item("禮盒", item_type="bundle", bundle_lines=parts)
    shipping = next(
        i["id"]
        for i in owner.ok(owner.get("/api/v1/inventory/items"))["items"]
        if i["code"] == "SHIPPING"
    )
    owner.stock(a, main, "10")
    owner.stock(b, main, "3")
    owner.stock(b, spare, "100")
    c = uuid.UUID(company)
    ids = [uuid.UUID(x) for x in (a, b, bundle, shipping)]
    with Session(prod_engine) as db:
        got = available(db, c, ids)
    assert got == {ids[0]: 10, ids[1]: 3, ids[2]: 3}
    res = owner.ok(owner.get(f"/api/v1/inventory/available?item_ids={a},{b},{bundle}"))
    assert res["items"] == [
        {"item_id": a, "available": "10"},
        {"item_id": b, "available": "3"},
        {"item_id": bundle, "available": "3"},
    ]
    # 已承諾量（銷售在 Task 10 登記）只計 nettable 倉庫
    monkeypatch.setattr(availability, "_COMMITTED", dict(availability._COMMITTED))

    def promised(_db, _c, _items, _houses):
        return {(ids[1], uuid.UUID(main)): Decimal(1), (ids[1], uuid.UUID(spare)): Decimal(50)}

    availability.register_committed("test.orders", promised)
    with Session(prod_engine) as db:
        got = available(db, c, ids)
    assert (got[ids[1]], got[ids[2]]) == (2, 2)
    balances = owner.ok(owner.get(f"/api/v1/inventory/balances?warehouse_id={main}"))["items"]
    row = next(r for r in balances if r["item_id"] == b)
    assert (row["on_hand"], row["committed"], row["available"]) == ("3", "1", "2")
    with erp_ctx(prod_engine, prod_settings, company, commit=False) as ctx:
        with pytest.raises(Problem) as caught:
            ledger.post_moves(
                ctx,
                [
                    ledger.MoveIn(
                        uuid.UUID(bundle),
                        uuid.UUID(main),
                        Decimal(1),
                        "adjust_in",
                        "test",
                        uuid.uuid4(),
                        None,
                        date.today(),
                        reason="other",
                    )
                ],
            )
        assert caught.value.code == "bundle_not_stocked"


def test_post_moves_allow_negative_and_change_event(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    company = owner.ready()
    main = owner.main_warehouse()
    a = owner.item("單品甲")
    parts = [{"component_item_id": a, "qty": "1"}]
    bundle = owner.item("單入組", item_type="bundle", bundle_lines=parts)
    doc_id = uuid.uuid4()
    day = date.fromisoformat(owner.opening_date())
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        move = ledger.MoveIn(
            uuid.UUID(a), uuid.UUID(main), Decimal(-2), "store_sale", "test_doc", doc_id, None, day
        )
        with pytest.raises(Problem):
            ledger.post_moves(ctx, [move])
        ctx.db.rollback()
        ctx.db.info.clear()
        [move_id] = ledger.post_moves(ctx, [move], allow_negative=True)
        availability.emit_changed(ctx, None, occurred_on=day)
        availability.emit_changed(ctx, None, occurred_on=day)
        assert ledger.reverse_moves(ctx, "test_doc", doc_id) != []
        assert ledger.reverse_moves(ctx, "test_doc", doc_id) == []
    with prod_engine.connect() as conn:
        rows = conn.execute(
            text("SELECT payload, occurred_on FROM evt_business_event WHERE event_type = :t"),
            {"t": availability.EVENT_TYPE},
        ).all()
        reversal = conn.execute(
            text("SELECT qty, doc_date FROM inv_move WHERE reverses_move_id = :m"), {"m": move_id}
        ).one()
    assert len(rows) == 1
    assert sorted(rows[0][0]["item_ids"]) == sorted([a, bundle]) and rows[0][1] == day
    assert reversal == (Decimal(2), day)


def test_consistency_job(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    assert erp_jobs.CONSISTENCY_KIND in jobs.scheduled_kinds()
    assert jobs._SCHEDULES[erp_jobs.CONSISTENCY_KIND].daily_at == time(3, 0)
    assert jobs._SCHEDULES[erp_jobs.PURGE_KIND].daily_at == time(3, 30)
    owner.ready()
    item = owner.item("綠茶")
    owner.stock(item, owner.main_warehouse(), "3")

    def run() -> tuple[str, str | None]:
        with Session(prod_engine) as db:
            job_id = jobs.insert_job(db, erp_jobs.CONSISTENCY_KIND, {}, company_id=None)
            db.commit()
        assert jobs.run_once(prod_engine, prod_settings, kind=erp_jobs.CONSISTENCY_KIND) == 1
        with prod_engine.connect() as conn:
            return conn.execute(
                text("SELECT status, last_error FROM bg_job WHERE id = :i"), {"i": job_id}
            ).one()

    assert run() == ("done", None)
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE inv_balance SET qty = qty + 1"))
    status, last_error = run()
    assert status == "failed" and "不一致：1 筆" in (last_error or "")
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE inv_balance SET qty = qty - 1"))
    assert jobs.run_once(prod_engine, prod_settings, kind=erp_jobs.PURGE_KIND) == 0


def test_post_moves_lot_invariants(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    company = owner.ready()
    main = uuid.UUID(owner.main_warehouse())
    milk = owner.item("鮮乳", lot_tracked=True)
    juice = owner.item("果汁", lot_tracked=True)
    plain = owner.item("餅乾")
    owner.stock(milk, str(main), "1", lot_no="M1")
    day = date.fromisoformat(owner.opening_date())
    with erp_ctx(prod_engine, prod_settings, company, commit=False) as ctx:
        lot = lots.find_lot(ctx.db, uuid.UUID(company), uuid.UUID(milk), "M1")
        assert lot is not None
        cases = [
            (milk, None, "要管批號"),
            (plain, lot.id, "不管批號"),
            (juice, lot.id, "不是『果汁』的批號"),
        ]
        for item, lot_id, text_part in cases:
            move = ledger.MoveIn(
                uuid.UUID(item),
                main,
                Decimal(1),
                "adjust_in",
                "test",
                uuid.uuid4(),
                None,
                day,
                lot_id=lot_id,
                reason="other",
            )
            with pytest.raises(Problem) as caught:
                ledger.post_moves(ctx, [move])
            assert (caught.value.status, caught.value.code) == (422, "lot_mismatch")
            assert text_part in caught.value.message


def test_item_settings_locked_after_moves(owner: ErpUser):
    owner.ready()
    main = owner.main_warehouse()
    used = owner.item("有異動")
    fresh = owner.item("沒異動")
    doc = owner.stock(used, main, "1")
    path = "/api/v1/inventory/items"
    for field in ("lot_tracked", "allow_fraction"):
        version = owner.doc(path, used)["row_version"]
        res = owner.patch(f"{path}/{used}", {field: True}, record_version=version)
        assert error(res) == (409, "item_has_moves"), field
        assert res.json()["error"]["detail"] == {"fields": [field]}
    # 同樣的值、其他欄位照常可以改
    version = owner.doc(path, used)["row_version"]
    res = owner.patch(
        f"{path}/{used}", {"lot_tracked": False, "name": "改名"}, record_version=version
    )
    assert res.status_code == 200, res.text
    # 作廢沖回之後仍有異動紀錄，一樣不能改
    from tests.erp.helpers import OPENINGS

    assert owner.verb(OPENINGS, doc, "void", {"reason": "打錯"}).status_code == 200
    version = owner.doc(path, used)["row_version"]
    res = owner.patch(f"{path}/{used}", {"allow_fraction": True}, record_version=version)
    assert error(res) == (409, "item_has_moves")
    version = owner.doc(path, fresh)["row_version"]
    res = owner.patch(f"{path}/{fresh}", {"lot_tracked": True}, record_version=version)
    assert res.status_code == 200, res.text
