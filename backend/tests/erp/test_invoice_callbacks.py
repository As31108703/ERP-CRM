"""發票請求回呼（子專案 2 §5.12）：子專案 4 以系統身分執行 `sales.invoice_issued`、
`sales.invoice_voided`、`sales.invoice_adjusted`。"""

import uuid
from typing import Any

from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.modules.erp.sales import callbacks
from src.platform import pipeline
from src.platform.events import TAIPEI
from tests.erp.helpers import SALES_ORDERS, SALES_RETURNS, SHIPMENTS, ErpUser
from tests.prod_helpers import error


def _rows(engine: Engine, sql: str, **params: object) -> list[dict]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def _run(
    engine: Engine, settings: Settings, company: str, action: str, payload: dict[str, Any]
) -> pipeline.SystemResult:
    handler = {
        "sales.invoice_issued": callbacks.invoice_issued,
        "sales.invoice_voided": callbacks.invoice_voided,
        "sales.invoice_adjusted": callbacks.invoice_adjusted,
    }[action]
    return pipeline.run_system(
        engine,
        settings,
        company_id=uuid.UUID(company),
        action=action,
        handler=handler,
        payload=payload,
        key=f"einvoice.callback:{uuid.uuid4().hex}",
    )


def test_callbacks_via_system_identity(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    company = owner.ready()
    main = owner.main_warehouse()
    item = owner.item("茉莉綠茶", sale_price_minor=10000)
    customer = owner.create_customer("客戶甲")
    owner.stock(item, main, "10")
    so = owner.confirmed_order(customer, [{"item_id": item, "qty": "5"}])
    sh = owner.ship(so)
    [sale] = _rows(prod_engine, "SELECT * FROM evt_invoice_request WHERE kind = 'sale'")
    issued = {"request_id": sale["id"], "invoice_no": "ab12345678", "invoice_date": "2026-11-04"}
    _run(prod_engine, prod_settings, company, "sales.invoice_issued", issued)
    doc = owner.doc(SHIPMENTS, sh)
    assert (doc["invoice_no"], doc["invoice_date"]) == ("AB12345678", "2026-11-04")
    [request] = _rows(prod_engine, "SELECT * FROM evt_invoice_request WHERE kind = 'sale'")
    assert (request["status"], request["invoice_no"]) == ("done", "AB12345678")
    [entry] = _rows(
        prod_engine,
        "SELECT actor_kind, target_kind, target_id FROM audit_log "
        "WHERE event = 'sales.invoice_issued'",
    )
    assert (entry["actor_kind"], entry["target_kind"], entry["target_id"]) == (
        "system",
        "shipment",
        sh,
    )
    # 註銷重開：同一個請求再呼叫一次，以最新的號碼為準
    again = {"request_id": sale["id"], "invoice_no": "AB12345679", "invoice_date": "2026-11-05"}
    _run(prod_engine, prod_settings, company, "sales.invoice_issued", again)
    assert owner.doc(SHIPMENTS, sh)["invoice_no"] == "AB12345679"
    # 號碼格式不對
    bad = {"request_id": sale["id"], "invoice_no": "12345", "invoice_date": "2026-11-05"}
    try:
        _run(prod_engine, prod_settings, company, "sales.invoice_issued", bad)
    except Exception as exc:  # noqa: BLE001
        assert getattr(exc, "code", None) == "invoice_no_invalid"
    else:
        raise AssertionError("號碼格式不對應該失敗")
    # 退回單的 adjustment 請求回填折讓結果
    rid = owner.create_doc(SALES_RETURNS, {"shipment_id": sh})
    assert owner.verb(SALES_RETURNS, rid, "post").status_code == 200
    [adjustment] = _rows(prod_engine, "SELECT * FROM evt_invoice_request WHERE kind = 'adjustment'")
    payload = {
        "request_id": adjustment["id"],
        "result": "allowance",
        "number": "AL-202611-0001",
        "date": "2026-11-06",
    }
    _run(prod_engine, prod_settings, company, "sales.invoice_adjusted", payload)
    doc = owner.doc(SALES_RETURNS, rid)
    assert doc["adjustment_result"] == "allowance"
    assert doc["adjustment_label"] == "已開折讓單 AL-202611-0001"
    assert doc["void"]["allowed"] is False
    assert error(owner.verb(SALES_RETURNS, rid, "void", {"reason": "打錯"})) == (
        409,
        "doc_has_downstream",
    )
    # 不是目前號碼的作廢（註銷重開前的舊號碼）：不做任何事
    stale = {"request_id": sale["id"], "invoice_no": "AB12345678"}
    _run(prod_engine, prod_settings, company, "sales.invoice_voided", stale)
    assert owner.doc(SHIPMENTS, sh)["invoice_voided_at"] is None
    # 原發票作廢（由 adjustment 觸發）：出貨單只記作廢時間，不寫事件
    before = _rows(prod_engine, "SELECT count(*) AS n FROM evt_business_event")[0]["n"]
    voided = {"request_id": sale["id"], "invoice_no": "AB12345679"}
    _run(prod_engine, prod_settings, company, "sales.invoice_voided", voided)
    assert owner.doc(SHIPMENTS, sh)["invoice_voided_at"] is not None
    assert _rows(prod_engine, "SELECT count(*) AS n FROM evt_business_event")[0]["n"] == before


def test_deposit_invoice_events(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    company = owner.ready()
    item = owner.item("茉莉綠茶", sale_price_minor=10000)
    customer = owner.create_customer("客戶甲")
    so = owner.confirmed_order(customer, [{"item_id": item, "qty": "20"}])
    assert owner.verb(SALES_ORDERS, so, "set_deposit", {"total": 1050}).status_code == 200
    [deposit] = owner.doc(SALES_ORDERS, so)["deposits"]
    rid = deposit["request_id"]
    issued = {"request_id": rid, "invoice_no": "AB12345678", "invoice_date": "2026-11-04"}
    _run(prod_engine, prod_settings, company, "sales.invoice_issued", issued)
    [event] = _rows(
        prod_engine,
        "SELECT * FROM evt_business_event WHERE event_type = 'sales.deposit_invoiced'",
    )
    assert event["payload"] == {
        "schema": 1,
        "order_id": so,
        "customer_id": customer,
        "request_id": rid,
        "invoice_no": "AB12345678",
        "invoice_date": "2026-11-04",
        "net": 1000,
        "tax": 50,
        "total": 1050,
    }
    assert event["doc_kind"] == "sal_order" and str(event["doc_id"]) == so
    [deposit] = owner.doc(SALES_ORDERS, so)["deposits"]
    assert (deposit["status"], deposit["invoice_no"]) == ("issued", "AB12345678")
    other = {"request_id": rid, "invoice_no": "ZZ99999999"}
    _run(prod_engine, prod_settings, company, "sales.invoice_voided", other)
    assert owner.doc(SALES_ORDERS, so)["deposits"][0]["invoice_no"] == "AB12345678"
    voided = {"request_id": rid, "invoice_no": "AB12345678"}
    _run(prod_engine, prod_settings, company, "sales.invoice_voided", voided)
    [reversal] = _rows(
        prod_engine,
        "SELECT * FROM evt_business_event WHERE event_type = 'sales.deposit_invoice_voided'",
    )
    assert reversal["reverses_event_id"] == event["id"]
    # 作廢事件的日期是作廢當天（不是原發票日期）
    assert reversal["occurred_on"] == event["created_at"].astimezone(TAIPEI).date()
    assert reversal["payload"]["invoice_no"] == "AB12345678"
    [deposit] = owner.doc(SALES_ORDERS, so)["deposits"]
    assert deposit["invoice_no"] is None and deposit["status"] == "requested"
    # 重新開立後再開一次（註銷重開）：先寫作廢再寫新的開立
    _run(prod_engine, prod_settings, company, "sales.invoice_issued", issued)
    again = {"request_id": rid, "invoice_no": "AB12345679", "invoice_date": "2026-11-05"}
    _run(prod_engine, prod_settings, company, "sales.invoice_issued", again)
    types = [
        r["event_type"]
        for r in _rows(
            prod_engine,
            "SELECT event_type FROM evt_business_event WHERE event_type LIKE 'sales.deposit%' "
            "ORDER BY id",
        )
    ]
    assert types == [
        "sales.deposit_invoiced",
        "sales.deposit_invoice_voided",
        "sales.deposit_invoiced",
        "sales.deposit_invoice_voided",
        "sales.deposit_invoiced",
    ]
    [entry, *_] = _rows(
        prod_engine,
        "SELECT actor_kind, target_kind FROM audit_log WHERE event = 'sales.invoice_voided'",
    )
    assert (entry["actor_kind"], entry["target_kind"]) == ("system", "sales_order")
