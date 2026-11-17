"""自動入帳引擎（Task 6）：每個事件恰好入帳一次、系統身分與降級、失敗不卡游標、入帳待處理、
反向事件、訂金扣抵、手動完成。"""

import re
import threading
import uuid
from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.modules.erp.accounting.posting import consumer
from src.modules.erp.accounting.voucher import open_items
from src.platform import events
from tests.erp.accounting.helpers import (
    POSTING,
    VOUCHERS,
    AccUser,
    consume_all,
    emit_test_event,
    posting_logs,
)
from tests.erp.helpers import add_member, erp_ctx
from tests.prod_helpers import error

NOV5 = date(2026, 11, 5)
SHIP = "sales.shipment_posted"


def _rows(engine: Engine, sql: str, **params: object) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def _shipment_payload(customer: str, **over: Any) -> dict[str, Any]:
    return {
        "order_id": None,
        "customer_id": customer,
        "channel_account_id": None,
        "channel_order_no": None,
        "payment_status": "unpaid",
        "due_date": "2026-12-31",
        "net_by_tax": {"taxable": 10000, "zero_rated": 0, "exempt": 0},
        "tax": 500,
        "total": 10500,
        "deposit_applied": {"net": 0, "tax": 0},
        "lines": [],
        "reversal": False,
        **over,
    }


def _negated(payload: dict[str, Any]) -> dict[str, Any]:
    out = dict(payload)
    out["net_by_tax"] = {k: -v for k, v in payload["net_by_tax"].items()}
    out["tax"], out["total"] = -payload["tax"], -payload["total"]
    out["deposit_applied"] = {k: -v for k, v in payload["deposit_applied"].items()}
    out["reversal"] = True
    return out


class Books:
    """一家已開帳（2026-10-01）的公司與一位客戶「好客商行」。"""

    def __init__(self, owner: AccUser, engine: Engine, settings: Settings) -> None:
        self.owner, self.engine, self.settings = owner, engine, settings
        self.company = owner.books()
        self.customer = owner.create_customer("好客商行")

    def emit(self, event_type: str, payload: dict[str, Any], **kw: Any) -> int:
        return emit_test_event(self.engine, self.settings, self.company, event_type, payload, **kw)

    def ship(self, no: str = "SH-202611-0012", **kw: Any) -> tuple[int, str, dict[str, Any]]:
        """寫一筆出貨事件，回傳（事件 id, 出貨單 id, payload）。"""
        doc_id = str(uuid.uuid4())
        payload = _shipment_payload(self.customer, **kw.pop("payload", {}))
        event_id = self.emit(
            SHIP, payload, doc=("sal_shipment", doc_id, no), occurred_on=NOV5, **kw
        )
        return event_id, doc_id, payload

    def void(self, event_id: int, doc_id: str, payload: dict[str, Any]) -> int:
        return self.emit(
            SHIP,
            _negated(payload),
            doc=("sal_shipment", doc_id, "SH-202611-0012"),
            occurred_on=NOV5,
            reverses_event_id=event_id,
        )

    def consume(self) -> int:
        return consume_all(self.engine, self.settings)

    def drop_role(self, role: str) -> str:
        with self.engine.begin() as conn:
            return str(
                conn.execute(
                    text(
                        "DELETE FROM acc_account_role WHERE company_id = :c AND role = :r"
                        " RETURNING account_id"
                    ),
                    {"c": self.company, "r": role},
                ).scalar_one()
            )

    def restore_role(self, role: str, account_id: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO acc_account_role (company_id, role, account_id, updated_at)"
                    " VALUES (:c, :r, :a, now())"
                ),
                {"c": self.company, "r": role, "a": account_id},
            )

    def vouchers(self, event_id: int | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM acc_voucher WHERE source_kind = 'business_event'"
        if event_id is not None:
            sql += " AND source_id = :e"
        return _rows(self.engine, sql + " ORDER BY seq", e=str(event_id))

    def items(self, **where: object) -> list[dict[str, Any]]:
        sql = "SELECT * FROM acc_open_item WHERE company_id = :c"
        for key in where:
            sql += f" AND {key} = :{key}"
        return _rows(self.engine, sql + " ORDER BY created_at, id", c=self.company, **where)


@pytest.fixture
def books(acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings) -> Books:
    return Books(acc_owner, prod_engine, prod_settings)


def _name(engine: Engine, account_id: object) -> str:
    [row] = _rows(engine, "SELECT display_name FROM account WHERE id = :a", a=account_id)
    return row["display_name"]


def test_each_event_posts_once(books: Books, prod_engine: Engine):
    owner = books.owner
    event_id, doc_id, _payload = books.ship(actor_account_id=owner.account_id)
    skipped = [
        books.emit("invoice.issued", {"invoice_no": "AB12345678"}),
        books.emit("sales.order_voided", {"order_id": str(uuid.uuid4())}),
        books.emit("foo.bar", {}),
    ]
    assert books.consume() == 4
    assert books.consume() == 0
    [voucher] = books.vouchers()
    assert (voucher["kind"], voucher["source_id"], voucher["source_doc_id"]) == (
        "auto",
        str(event_id),
        uuid.UUID(doc_id),
    )
    assert (voucher["source_event_type"], voucher["voucher_date"]) == (SHIP, NOV5)
    [log] = posting_logs(prod_engine, event_id)
    assert (log["status"], log["voucher_id"], log["attempts"]) == ("posted", voucher["id"], 0)
    doc = owner.voucher(str(voucher["id"]))
    name = _name(prod_engine, owner.account_id)
    assert doc["prepared_by"]["name"] == f"系統（代表 {name}）"
    assert doc["summary"].startswith("出貨單 SH-202611-0012 出貨給好客商行，還沒收錢")
    assert doc["source_link"]["kind"] == "sal_shipment"
    assert [log["status"] for e in skipped for log in posting_logs(prod_engine, e)] == [
        "skipped"
    ] * 3
    # 過帳時的 arap 事件（例如沖帳）記為 skipped，不會變成待處理
    assert owner.posting_pending() == []
    # 傳票清單依來源單據可查到
    listing = owner.ok(owner.get(f"{VOUCHERS}?source_doc_kind=sal_shipment&source_doc_id={doc_id}"))
    assert [i["id"] for i in listing["items"]] == [str(voucher["id"])]
    # 入帳紀錄
    logs = owner.ok(owner.get(f"{POSTING}/log?event_id={event_id}"))["items"]
    assert [(i["status"], i["status_label"], i["event_type_label"]) for i in logs] == [
        ("posted", "已入帳", "出貨")
    ]


def test_concurrent_consume_and_retry_single_voucher(books: Books, prod_engine: Engine):
    owner = books.owner
    ar = books.drop_role("ar")
    event_id, _doc, _payload = books.ship()
    books.consume()
    [log] = posting_logs(prod_engine, event_id)
    assert (log["status"], log["code"], log["attempts"]) == ("failed", "account_role_missing", 1)
    books.restore_role("ar", ar)
    # 系統收據過期、游標退回：背景讀取方會再處理一次同一個事件
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE receipt SET created_at = now() - interval '25 hours'"
                " WHERE system_scope AND key = :k"
            ),
            {"k": consumer.key_of(event_id)},
        )
        conn.execute(
            text(
                "UPDATE evt_consumer_cursor SET last_seq = :s - 1"
                " WHERE consumer = 'accounting.posting' AND company_id = :c"
            ),
            {"s": log["seq"], "c": books.company},
        )
    barrier = threading.Barrier(2)
    results: list[Any] = []

    def run_consume() -> None:
        barrier.wait()
        results.append(books.consume())

    def run_retry() -> None:
        barrier.wait()
        try:
            results.append(
                owner.post(f"{POSTING}/retry", {"event_id": event_id, "post_to": "original"})
            )
        except Exception as exc:  # 讓斷言看得到執行緒內的錯誤
            results.append(exc)

    threads = [threading.Thread(target=run_consume), threading.Thread(target=run_retry)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 2 and not [r for r in results if isinstance(r, Exception)], results
    [res] = [r for r in results if not isinstance(r, int)]
    assert res.status_code == 200 or error(res) == (409, "posting_not_failed"), res.text
    [voucher] = books.vouchers(event_id)
    [log] = posting_logs(prod_engine, event_id)
    assert (log["status"], log["voucher_id"]) == ("posted", voucher["id"])
    [balance] = _rows(
        prod_engine,
        "SELECT SUM(debit_total) AS d FROM acc_balance WHERE account_id = :a",
        a=ar,
    )
    assert balance["d"] == 10500
    assert owner.posting_pending() == []
    # 已入帳的事件再按重新入帳：409
    res = owner.post(f"{POSTING}/retry", {"event_id": event_id, "post_to": "original"})
    assert error(res) == (409, "posting_not_failed")


def _second_owner(
    books: Books, erp_app: TestClient, prod_engine: Engine, name: str = "王小明"
) -> AccUser:
    boss = AccUser(erp_app.app, prod_engine, "boss2@example.com")
    add_member(prod_engine, boss, books.company, "owner")
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE account SET display_name = :n WHERE id = :a"),
            {"n": name, "a": boss.account_id},
        )
    return boss


def _remove(engine: Engine, company: str, account_id: object) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE membership SET status = 'removed', removed_at = now()"
                " WHERE company_id = :c AND account_id = :a"
            ),
            {"c": company, "a": account_id},
        )


def test_removed_actor_falls_back_to_pure_system(
    books: Books, erp_app: TestClient, prod_engine: Engine
):
    boss = _second_owner(books, erp_app, prod_engine)
    event_id, _doc, _payload = books.ship(actor_account_id=boss.account_id)
    [event] = _rows(
        prod_engine, "SELECT actor_account_id FROM evt_business_event WHERE id = :e", e=event_id
    )
    assert event["actor_account_id"] == boss.account_id
    _remove(prod_engine, books.company, boss.account_id)
    books.consume()
    [voucher] = books.vouchers(event_id)
    [log] = posting_logs(prod_engine, event_id)
    assert (log["status"], log["attempts"]) == ("posted", 0)
    assert log["detail"] == {
        "original_actor_account_id": str(boss.account_id),
        "actor_unavailable": True,
    }
    assert voucher["prepared_by_kind"] == "system"
    assert voucher["on_behalf_of_account_id"] is None
    assert voucher["original_actor_account_id"] == boss.account_id
    doc = books.owner.voucher(str(voucher["id"]))
    assert doc["prepared_by"] == {
        "kind": "system",
        "name": "系統（原操作人 王小明，已不在公司）",
        "on_behalf_of_name": None,
        "original_actor_name": "王小明",
    }
    audits = _rows(
        prod_engine,
        "SELECT changes FROM audit_log WHERE target_kind = 'voucher' AND target_id = :v",
        v=str(voucher["id"]),
    )
    assert [a["changes"]["on_behalf_dropped"] for a in audits] == [True]
    # 游標退回再跑一次：收據冪等，不產生第二張傳票
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE evt_consumer_cursor SET last_seq = 0 WHERE consumer = 'accounting.posting'"
            )
        )
    books.consume()
    assert len(books.vouchers(event_id)) == 1


def test_actor_fallback_only_on_403(
    books: Books,
    erp_app: TestClient,
    prod_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[object] = []
    real = events.run_system

    def counting(*args: Any, **kw: Any) -> Any:
        calls.append(kw.get("on_behalf_of_account_id"))
        return real(*args, **kw)

    monkeypatch.setattr(events, "run_system", counting)
    boss = _second_owner(books, erp_app, prod_engine)
    # 觸發者仍在公司：代表他入帳，沒有降級紀錄
    event_id, _doc, _payload = books.ship(actor_account_id=boss.account_id)
    books.consume()
    [voucher] = books.vouchers(event_id)
    assert voucher["on_behalf_of_account_id"] == voucher["original_actor_account_id"]
    assert voucher["on_behalf_of_account_id"] == boss.account_id
    assert posting_logs(prod_engine, event_id)[0]["detail"] == {}
    assert calls == [boss.account_id]
    # 沒有觸發者、角色缺少：直接 failed，只呼叫一次
    calls.clear()
    ar = books.drop_role("ar")
    event_id, _doc, _payload = books.ship(no="SH-202611-0013")
    books.consume()
    [log] = posting_logs(prod_engine, event_id)
    assert (log["status"], log["code"]) == ("failed", "account_role_missing")
    assert calls == [None]
    # 觸發者已移除且角色缺少：降級重試後仍 failed，游標照常前進
    calls.clear()
    _remove(prod_engine, books.company, boss.account_id)
    event_id, _doc, _payload = books.ship(no="SH-202611-0014", actor_account_id=boss.account_id)
    after = books.emit("foo.bar", {})
    books.consume()
    [log] = posting_logs(prod_engine, event_id)
    assert (log["status"], log["code"]) == ("failed", "account_role_missing")
    assert log["detail"]["actor_unavailable"] is True
    assert calls == [boss.account_id, None, None]
    assert posting_logs(prod_engine, after)[0]["status"] == "skipped"
    books.restore_role("ar", ar)


def test_system_keys_within_100_chars():
    pattern = re.compile(r"[A-Za-z0-9_.:-]{1,100}")
    for key in (
        consumer.key_of(9_223_372_036_854_775_807),
        f"recurring:{uuid.uuid4()}:202611",
    ):
        assert len(key) <= 100 and pattern.fullmatch(key), key


def test_failure_does_not_block_cursor(books: Books, prod_engine: Engine):
    owner = books.owner
    supplier = owner.supplier("大同茶行")
    goods = books.drop_role("inventory_goods")
    receipt = books.emit(
        "purchasing.receipt_posted",
        {
            "supplier_id": supplier,
            "payment_terms": {"kind": "cash", "terms_days": 0},
            "net_by_tax": {"taxable": 1000, "zero_rated": 0, "exempt": 0},
            "tax": 50,
            "total": 1050,
            "supplier_invoice_no": None,
            "lines": [{"item_type": "goods", "net": 1000}],
        },
        doc=("pur_receipt", str(uuid.uuid4()), "GR-202611-0001"),
        occurred_on=NOV5,
    )
    shipped, _doc, _payload = books.ship()
    books.consume()
    assert posting_logs(prod_engine, shipped)[0]["status"] == "posted"
    [item] = owner.posting_pending()
    assert (item["event_id"], item["code"], item["event_type_label"]) == (
        receipt,
        "account_role_missing",
        "進貨",
    )
    assert (item["doc_kind"], item["doc_no"], item["occurred_on"]) == (
        "pur_receipt",
        "GR-202611-0001",
        "2026-11-05",
    )
    assert "商品存貨" in item["message"] or "存貨" in item["message"]
    assert item["attempts"] == 1 and item["age_days"] >= 0
    assert [(a["verb"], a.get("to")) for a in item["actions"]] == [
        ("chart", "/erp/accounting/accounts"),
        ("retry", None),
    ]
    # 修好科目後重新入帳
    books.restore_role("inventory_goods", goods)
    res = owner.post(f"{POSTING}/retry", {"event_id": receipt, "post_to": "original"})
    assert res.status_code == 200, res.text
    assert owner.posting_pending() == []
    [ap] = books.items(side="payable")
    assert (ap["party_id"], ap["amount"], ap["doc_no"]) == (
        uuid.UUID(supplier),
        1050,
        "GR-202611-0001",
    )


def test_period_locked_goes_pending_then_first_open(books: Books, prod_engine: Engine):
    owner = books.owner
    owner.lock_period("202611")
    event_id, _doc, _payload = books.ship()
    books.consume()
    [item] = owner.posting_pending()
    assert item["code"] == "period_locked"
    assert "11 月已經結帳" in item["message"]
    assert [(a["verb"], a["label"], a.get("to")) for a in item["actions"]] == [
        ("first_open", "改記在 12 月", None),
        ("reopen_month", "重新開啟 11 月", "/erp/accounting/closing/202611"),
        ("retry", "重新入帳", None),
    ]
    res = owner.post(f"{POSTING}/retry", {"event_id": event_id, "post_to": "original"})
    assert error(res) == (409, "period_locked")
    # 重新入帳的回應與待處理清單同一句話
    assert res.json()["error"]["message"] == item["message"]
    res = owner.post(f"{POSTING}/retry", {"event_id": event_id, "post_to": "first_open"})
    assert res.status_code == 200, res.text
    doc = owner.voucher(res.json()["result"])
    assert doc["voucher_date"] == "2026-12-01"
    assert doc["summary"].endswith("（原日期 11/5，因 11 月已結帳改記在 12 月）")
    assert [w["code"] for w in doc["warnings"]] == ["posting_moved_period"]
    assert owner.posting_pending() == []


def test_reversal_event_mirrors(books: Books, prod_engine: Engine):
    owner = books.owner
    event_id, doc_id, payload = books.ship()
    books.consume()
    void = books.void(event_id, doc_id, payload)
    books.consume()
    [original, mirror] = books.vouchers()
    assert mirror["source_id"] == str(void) and mirror["kind"] == "reversal"
    assert mirror["reverses_voucher_id"] == original["id"]
    assert posting_logs(prod_engine, void)[0]["voucher_id"] == mirror["id"]
    ar = books.items(account_id=owner.acc_account_id("ar"))
    assert [(i["dc"], i["status"]) for i in ar] == [("debit", "settled"), ("credit", "settled")]
    # 原事件入帳失敗時，作廢事件到達：兩筆都不需要入帳，待處理清單清空
    role = books.drop_role("ar")
    event_id, doc_id, payload = books.ship(no="SH-202611-0013")
    books.consume()
    assert len(owner.posting_pending()) == 1
    void = books.void(event_id, doc_id, payload)
    books.consume()
    for e in (event_id, void):
        [log] = posting_logs(prod_engine, e)
        assert (log["status"], log["message"]) == ("skipped", "原事件已被作廢，不需要入帳")
    assert owner.posting_pending() == []
    books.restore_role("ar", role)


def test_void_after_partial_receipt_leaves_credit_item(
    books: Books, prod_engine: Engine, prod_settings: Settings
):
    owner = books.owner
    event_id, doc_id, payload = books.ship()
    books.consume()
    receipt = owner.post_voucher(
        "2026-11-06", [("cash", 4000, 0), ("ar", 0, 4000, books.customer)], summary="收款"
    )
    [shipped] = books.items(doc_id=doc_id)
    [paid] = books.items(doc_id=receipt)
    with erp_ctx(prod_engine, prod_settings, books.company) as ctx:
        open_items.match(
            ctx,
            shipped["id"],
            paid["id"],
            4000,
            source_kind="test",
            source_id="1",
            matched_on=date(2026, 11, 6),
        )
    books.void(event_id, doc_id, payload)
    books.consume()
    items = books.items(account_id=owner.acc_account_id("ar"))
    original = next(i for i in items if i["id"] == shipped["id"])
    assert (original["status"], original["settled_amount"]) == ("settled", 10500)
    credits = [i for i in items if i["dc"] == "credit" and i["status"] == "open"]
    assert [(c["party_id"], c["amount"] - c["settled_amount"]) for c in credits] == [
        (uuid.UUID(books.customer), 4000)
    ]


def test_deposit_auto_match(books: Books, prod_engine: Engine):
    owner = books.owner
    order = str(uuid.uuid4())
    deposit_payload = {
        "order_id": order,
        "customer_id": books.customer,
        "request_id": 1,
        "invoice_no": "AB12345678",
        "invoice_date": "2026-11-03",
        "net": 1000,
        "tax": 50,
        "total": 1050,
    }
    deposit = books.emit(
        "sales.deposit_invoiced",
        deposit_payload,
        doc=("sal_order", order, "SO-202611-0001"),
        occurred_on=date(2026, 11, 3),
    )
    books.consume()
    [advance] = books.items(account_id=owner.acc_account_id("advance_receipts"))
    assert (advance["dc"], advance["amount"], advance["doc_kind"]) == ("credit", 1000, "sal_order")
    assert advance["doc_id"] == uuid.UUID(order)
    books.ship(payload={"order_id": order, "deposit_applied": {"net": 1000, "tax": 50}})
    books.consume()
    advance_items = books.items(account_id=owner.acc_account_id("advance_receipts"))
    assert [(i["dc"], i["status"]) for i in advance_items] == [
        ("credit", "settled"),
        ("debit", "settled"),
    ]
    [ar] = [
        i
        for i in books.items(account_id=owner.acc_account_id("ar"))
        if i["doc_kind"] == "sal_shipment"
    ]
    assert ar["amount"] == 9450
    # 訂金發票作廢：鏡像沖回訂金傳票
    voided = books.emit(
        "sales.deposit_invoice_voided",
        deposit_payload,
        doc=("sal_order", order, "SO-202611-0001"),
        occurred_on=date(2026, 11, 7),
        reverses_event_id=deposit,
    )
    books.consume()
    [mirror] = books.vouchers(voided)
    deposit_voucher = books.vouchers(deposit)[0]
    assert mirror["reverses_voucher_id"] == deposit_voucher["id"]
    assert mirror["voucher_date"] == date(2026, 11, 7)
    assert "訂金發票 AB12345678 作廢" in mirror["summary"]


def test_complete_manually(books: Books, prod_engine: Engine):
    owner = books.owner
    event_id, _doc, _payload = books.ship(payload={"total": None})
    books.consume()
    [item] = owner.posting_pending()
    assert item["code"] == "event_incomplete"
    assert [a["verb"] for a in item["actions"]] == ["complete_manually"]
    res = owner.post(f"{POSTING}/complete-manually", {"event_id": event_id})
    assert res.status_code == 200, res.text
    draft = res.json()["result"]
    # 連按兩下：同一張草稿
    again = owner.post(f"{POSTING}/complete-manually", {"event_id": event_id})
    assert again.status_code == 200 and again.json()["result"] == draft
    doc = owner.voucher(draft)
    assert (doc["status"], doc["kind"]) == ("draft", "auto")
    assert {(line["account"]["id"], line["credit"]) for line in doc["lines"]} == {
        (owner.acc_account_id("sales_revenue"), 10000),
        (owner.acc_account_id("output_vat"), 500),
    }
    [item] = owner.posting_pending()
    assert [(a["verb"], a["to"]) for a in item["actions"]] == [
        ("open_draft", f"/erp/accounting/vouchers/{draft}")
    ]
    # 補上應收那一列再過帳：事件改為已入帳
    lines = [
        owner.voucher_line(("ar", 10500, 0, books.customer)),
        owner.voucher_line(("sales_revenue", 0, 10000)),
        owner.voucher_line(("output_vat", 0, 500)),
    ]
    res = owner.update_doc(
        VOUCHERS, draft, {"voucher_date": "2026-11-05", "summary": doc["summary"], "lines": lines}
    )
    assert res.status_code == 200, res.text
    assert owner.verb(VOUCHERS, draft, "post").status_code == 200
    [log] = posting_logs(prod_engine, event_id)
    assert (log["status"], str(log["voucher_id"])) == ("posted", draft)
    assert owner.posting_pending() == []
    # 已入帳的事件不能再手動完成
    res = owner.post(f"{POSTING}/complete-manually", {"event_id": event_id})
    assert error(res) == (409, "posting_not_failed")


def test_complete_manually_lists_missing_role_lines(books: Books, prod_engine: Engine):
    owner = books.owner
    ar = books.drop_role("ar")
    event_id, _doc, _payload = books.ship()
    books.consume()
    res = owner.post(f"{POSTING}/complete-manually", {"event_id": event_id})
    assert res.status_code == 200, res.text
    doc = owner.voucher(res.json()["result"])
    assert "（系統找不到科目、請補上的列：『應收帳款』借 10,500 元）" in doc["summary"]
    assert len(doc["lines"]) == 2
    books.restore_role("ar", ar)


def test_unexpected_error_goes_pending_and_retry(
    books: Books, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    from src.modules.erp.accounting.posting import engine

    owner = books.owner

    def broken(_ctx: Any, _event: Any, _voucher_id: Any) -> None:
        raise RuntimeError("秘密 payload 內容")

    monkeypatch.setitem(engine._AFTER, SHIP, [broken])
    event_id, _doc, _payload = books.ship()
    after = books.emit("foo.bar", {})
    books.consume()
    assert books.vouchers(event_id) == []
    [log] = posting_logs(prod_engine, event_id)
    assert (log["status"], log["code"], log["attempts"]) == ("failed", "posting_error", 1)
    assert log["detail"] == {"error_kind": "RuntimeError"}
    # 游標照常前進；consume 另有診斷紀錄
    assert posting_logs(prod_engine, after)[0]["status"] == "skipped"
    assert _rows(prod_engine, "SELECT event_id FROM evt_consumer_failure") == [
        {"event_id": event_id}
    ]
    [item] = owner.posting_pending()
    assert item["code"] == "posting_error" and "秘密" not in item["message"]
    assert [a["verb"] for a in item["actions"]] == ["retry", "complete_manually"]
    # 修好之後重新入帳
    monkeypatch.setitem(engine._AFTER, SHIP, [])
    res = owner.post(f"{POSTING}/retry", {"event_id": event_id, "post_to": "original"})
    assert res.status_code == 200, res.text
    [voucher] = books.vouchers(event_id)
    assert str(voucher["id"]) == res.json()["result"]
    assert owner.posting_pending() == []


def test_mirror_moved_to_first_open(books: Books, prod_engine: Engine):
    owner = books.owner
    event_id, doc_id, payload = books.ship()
    books.consume()
    owner.lock_period("202611")
    void = books.void(event_id, doc_id, payload)
    books.consume()
    [item] = owner.posting_pending()
    assert (item["event_id"], item["code"], item["event_type_label"]) == (
        void,
        "period_locked",
        "出貨（作廢）",
    )
    assert "complete_manually" not in [a["verb"] for a in item["actions"]]
    res = owner.post(f"{POSTING}/retry", {"event_id": void, "post_to": "first_open"})
    assert res.status_code == 200, res.text
    doc = owner.voucher(res.json()["result"])
    assert doc["voucher_date"] == "2026-12-01"
    assert "（原日期 11/5，因 11 月已結帳改記在 12 月）" in doc["summary"]
    assert [w["code"] for w in doc["warnings"]] == ["posting_moved_period"]


def _sales_return_payload(customer: str, shipment: str, order: str | None, **over: Any) -> dict:
    values: dict[str, Any] = {
        "order_id": order,
        "shipment_id": shipment,
        "net_by_tax": {"taxable": 2000, "zero_rated": 0, "exempt": 0},
        "tax": 100,
        "total": 2100,
        "goods_net": 2000,
        "allowance_net": 0,
    }
    return _shipment_payload(customer, **{**values, **over})


def test_returns_settle_original_items(books: Books, prod_engine: Engine):
    owner = books.owner
    # 銷貨退回沖原出貨的應收
    _event, shipment, _payload = books.ship()
    books.emit(
        "sales.return_posted",
        _sales_return_payload(books.customer, shipment, None),
        doc=("sal_return", str(uuid.uuid4()), "SR-202611-0001"),
        occurred_on=NOV5,
    )
    # 進貨退出沖原進貨的應付
    supplier = owner.supplier("大同茶行")
    receipt = str(uuid.uuid4())
    purchase = {
        "supplier_id": supplier,
        "payment_terms": {"kind": "cash", "terms_days": 0},
        "net_by_tax": {"taxable": 1000, "zero_rated": 0, "exempt": 0},
        "tax": 50,
        "total": 1050,
        "supplier_invoice_no": None,
        "lines": [{"item_type": "goods", "net": 1000}],
    }
    books.emit(
        "purchasing.receipt_posted",
        purchase,
        doc=("pur_receipt", receipt, "GR-202611-0001"),
        occurred_on=NOV5,
    )
    books.emit(
        "purchasing.return_posted",
        {
            **purchase,
            "receipt_id": receipt,
            "net_by_tax": {"taxable": 400, "zero_rated": 0, "exempt": 0},
            "tax": 20,
            "total": 420,
            "lines": [{"item_type": "goods", "net": 400}],
        },
        doc=("pur_return", str(uuid.uuid4()), "PR-202611-0001"),
        occurred_on=NOV5,
    )
    books.consume()
    assert owner.posting_pending() == []
    [ar] = books.items(doc_id=shipment)
    assert (ar["settled_amount"], ar["status"]) == (2100, "open")
    [ap] = books.items(doc_id=receipt)
    assert (ap["settled_amount"], ap["status"]) == (420, "open")


def test_returned_deposit_reapplied_on_next_shipment(books: Books, prod_engine: Engine):
    owner = books.owner
    order = str(uuid.uuid4())
    books.emit(
        "sales.deposit_invoiced",
        {
            "order_id": order,
            "customer_id": books.customer,
            "request_id": 1,
            "invoice_no": "AB12345678",
            "invoice_date": "2026-11-03",
            "net": 1000,
            "tax": 50,
            "total": 1050,
        },
        doc=("sal_order", order, "SO-202611-0001"),
        occurred_on=date(2026, 11, 3),
    )
    _event, shipment, _payload = books.ship(
        payload={"order_id": order, "deposit_applied": {"net": 1000, "tax": 50}}
    )
    # 退回整張：扣抵的訂金回到訂單的預收
    books.emit(
        "sales.return_posted",
        _sales_return_payload(
            books.customer,
            shipment,
            order,
            net_by_tax={"taxable": 10000, "zero_rated": 0, "exempt": 0},
            tax=500,
            total=10500,
            goods_net=10000,
            deposit_applied={"net": 1000, "tax": 50},
        ),
        doc=("sal_return", str(uuid.uuid4()), "SR-202611-0001"),
        occurred_on=NOV5,
    )
    books.consume()
    advance = owner.acc_account_id("advance_receipts")
    returned = [i for i in books.items(account_id=advance) if i["status"] == "open"]
    assert [(i["dc"], i["amount"], i["doc_kind"], str(i["doc_id"])) for i in returned] == [
        ("credit", 1000, "sal_order", order)
    ]
    # 再出貨扣抵：自動沖掉退回的那一筆
    books.ship(
        no="SH-202611-0020",
        payload={"order_id": order, "deposit_applied": {"net": 1000, "tax": 50}},
    )
    books.consume()
    assert [i for i in books.items(account_id=advance) if i["status"] == "open"] == []
    assert owner.posting_pending() == []


def test_manual_completion_auto_matches_deposit(books: Books, prod_engine: Engine):
    """（Task 6 審查 R-M1）有訂金扣抵的出貨事件不完整 → 手動完成並過帳 → 過帳掛鉤照規則的
    `auto_match` 把訂單的預收項目沖掉。"""
    owner = books.owner
    order = str(uuid.uuid4())
    books.emit(
        "sales.deposit_invoiced",
        {
            "order_id": order,
            "customer_id": books.customer,
            "request_id": 1,
            "invoice_no": "AB12345679",
            "invoice_date": "2026-11-03",
            "net": 1000,
            "tax": 50,
            "total": 1050,
        },
        doc=("sal_order", order, "SO-202611-0002"),
        occurred_on=date(2026, 11, 3),
    )
    books.consume()
    event_id, _doc, _payload = books.ship(
        payload={"order_id": order, "deposit_applied": {"net": 1000, "tax": 50}, "total": None}
    )
    books.consume()
    [item] = owner.posting_pending()
    assert (item["event_id"], item["code"]) == (event_id, "event_incomplete")
    res = owner.post(f"{POSTING}/complete-manually", {"event_id": event_id})
    assert res.status_code == 200, res.text
    draft = res.json()["result"]
    doc = owner.voucher(draft)
    # 補上應收（10,500 − 訂金 1,050）再過帳
    lines = [
        owner.voucher_line(("ar", 9450, 0, books.customer)),
        owner.voucher_line(("advance_receipts", 1000, 0, books.customer)),
        owner.voucher_line(("output_vat", 50, 0)),
        owner.voucher_line(("sales_revenue", 0, 10000)),
        owner.voucher_line(("output_vat", 0, 500)),
    ]
    res = owner.update_doc(
        VOUCHERS, draft, {"voucher_date": "2026-11-05", "summary": doc["summary"], "lines": lines}
    )
    assert res.status_code == 200, res.text
    assert owner.verb(VOUCHERS, draft, "post").status_code == 200
    [log] = posting_logs(prod_engine, event_id)
    assert log["status"] == "posted"
    advance_items = books.items(account_id=owner.acc_account_id("advance_receipts"))
    assert [(i["dc"], i["doc_kind"], i["status"]) for i in advance_items] == [
        ("credit", "sal_order", "settled"),
        ("debit", "sal_shipment", "settled"),
    ]
