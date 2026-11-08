"""未沖項目與沖帳配對（Task 4）：沖帳與事件、超沖、並行沖帳、沖回已部分收款的應收。"""

import threading
import uuid
from datetime import date
from typing import Any

import pytest
from sqlalchemy import Engine, text

from src.core.problem import Problem
from src.modules.erp.accounting.voucher import open_items
from tests.erp.accounting.helpers import VOUCHERS, AccUser
from tests.erp.helpers import erp_ctx

NOV = "2026-11-05"


def _rows(engine: Engine, sql: str, **params: object) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def _item(engine: Engine, voucher_id: str) -> dict[str, Any]:
    [row] = _rows(
        engine,
        "SELECT i.* FROM acc_open_item i JOIN acc_voucher_line l"
        " ON l.company_id = i.company_id AND l.id = i.origin_voucher_line_id"
        " WHERE l.voucher_id = :v",
        v=voucher_id,
    )
    return row


def _receivable(owner: AccUser, customer: str, amount: int) -> str:
    return owner.post_voucher(NOV, [("ar", amount, 0, customer), ("sales_revenue", 0, amount)])


def _receipt(owner: AccUser, customer: str, amount: int) -> str:
    return owner.post_voucher(NOV, [("cash", amount, 0), ("ar", 0, amount, customer)])


def _events(engine: Engine, kind: str) -> list[dict[str, Any]]:
    return _rows(
        engine, "SELECT * FROM evt_business_event WHERE event_type = :k ORDER BY id", k=kind
    )


def test_match_and_events(acc_owner: AccUser, prod_engine: Engine, prod_settings):
    company = acc_owner.books()
    customer = acc_owner.create_customer("好客商行")
    debit = _item(prod_engine, _receivable(acc_owner, customer, 10500))
    credit = _item(prod_engine, _receipt(acc_owner, customer, 10500))
    assert (debit["dc"], credit["dc"], credit["side"]) == ("debit", "credit", "receivable")
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        match_id = open_items.match(
            ctx, debit["id"], credit["id"], 10500, source_kind="test", source_id="m1"
        )
    statuses = {
        r["id"]: (r["status"], r["settled_amount"])
        for r in _rows(prod_engine, "SELECT id, status, settled_amount FROM acc_open_item")
    }
    assert statuses == {debit["id"]: ("settled", 10500), credit["id"]: ("settled", 10500)}
    settled = _events(prod_engine, "arap.open_item_settled")
    assert len(settled) == 2
    payload = settled[0]["payload"]
    assert set(payload) == {
        "schema",
        "open_item_id",
        "side",
        "party_kind",
        "party_id",
        "doc_kind",
        "doc_id",
        "doc_no",
        "channel_order_no",
        "amount",
        "settled_at",
    }
    assert (payload["side"], payload["party_id"], payload["amount"]) == (
        "receivable",
        customer,
        10500,
    )
    assert settled[0]["doc_kind"] == "acc_voucher"

    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        open_items.unmatch(ctx, match_id)
    rows = _rows(prod_engine, "SELECT status, settled_amount FROM acc_open_item")
    assert all((r["status"], r["settled_amount"]) == ("open", 0) for r in rows)
    reopened = _events(prod_engine, "arap.open_item_reopened")
    assert len(reopened) == 2 and reopened[0]["payload"]["settled_at"] is None
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        with pytest.raises(Problem) as exc:
            open_items.unmatch(ctx, match_id)
    assert exc.value.code == "doc_status"

    # 沖帳日不是命令時間：事件的 occurred_on 是沖帳日
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        open_items.match(
            ctx,
            debit["id"],
            credit["id"],
            10500,
            source_kind="test",
            source_id="m2",
            matched_on=date(2026, 11, 20),
        )
    settled = _events(prod_engine, "arap.open_item_settled")
    assert len(settled) == 4
    assert [e["occurred_on"] for e in settled[2:]] == [date(2026, 11, 20)] * 2
    assert settled[3]["payload"]["settled_at"] == "2026-11-20"


def test_match_rejects_mismatched_items(acc_owner: AccUser, prod_engine: Engine, prod_settings):
    company = acc_owner.books()
    a = acc_owner.create_customer("甲")
    b = acc_owner.create_customer("乙")
    debit = _item(prod_engine, _receivable(acc_owner, a, 100))
    credit = _item(prod_engine, _receipt(acc_owner, b, 100))
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        with pytest.raises(Problem) as exc:
            open_items.match(ctx, debit["id"], credit["id"], 100, source_kind="t", source_id="1")
        assert exc.value.code == "payload_invalid"
        with pytest.raises(Problem) as exc:
            open_items.match(ctx, credit["id"], debit["id"], 100, source_kind="t", source_id="1")
        assert exc.value.code == "payload_invalid"
        with pytest.raises(Problem) as exc:
            open_items.match(ctx, debit["id"], uuid.uuid4(), 100, source_kind="t", source_id="1")
        assert exc.value.code == "record_missing"


def test_match_exceeds_open(acc_owner: AccUser, prod_engine: Engine, prod_settings):
    company = acc_owner.books()
    customer = acc_owner.create_customer("好客商行")
    debit = _item(prod_engine, _receivable(acc_owner, customer, 10500))
    first = _item(prod_engine, _receipt(acc_owner, customer, 7500))
    second = _item(prod_engine, _receipt(acc_owner, customer, 5000))
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        open_items.match(ctx, debit["id"], first["id"], 7500, source_kind="t", source_id="1")
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        with pytest.raises(Problem) as exc:
            open_items.match(ctx, debit["id"], second["id"], 5000, source_kind="t", source_id="2")
    assert (exc.value.status, exc.value.code) == (409, "settlement_exceeds_open")
    assert exc.value.message == (
        "這筆收款要沖 5,000 元，但這張應收只剩 3,000 元沒收。"
        "多收的 2,000 元可以記為預收，下次出貨時抵用。"
    )
    [row] = _rows(
        prod_engine, "SELECT settled_amount FROM acc_open_item WHERE id = :i", i=debit["id"]
    )
    assert row["settled_amount"] == 7500


def test_concurrent_matches_cannot_exceed(acc_owner: AccUser, prod_engine: Engine, prod_settings):
    company = acc_owner.books()
    customer = acc_owner.create_customer("好客商行")
    debit = _item(prod_engine, _receivable(acc_owner, customer, 3000))
    credits = [_item(prod_engine, _receipt(acc_owner, customer, 3000)) for _ in range(2)]
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def run(credit_id: uuid.UUID) -> None:
        try:
            with erp_ctx(prod_engine, prod_settings, company) as ctx:
                barrier.wait()
                open_items.match(
                    ctx, debit["id"], credit_id, 3000, source_kind="t", source_id=str(credit_id)
                )
            outcomes.append("ok")
        except Problem as exc:
            outcomes.append(exc.code)

    threads = [threading.Thread(target=run, args=(c["id"],)) for c in credits]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(outcomes) == ["ok", "settlement_exceeds_open"]
    [row] = _rows(
        prod_engine, "SELECT settled_amount FROM acc_open_item WHERE id = :i", i=debit["id"]
    )
    assert row["settled_amount"] == 3000


def test_reverse_after_partial_receipt_leaves_credit_item(
    acc_owner: AccUser, prod_engine: Engine, prod_settings
):
    """應收 10,500 已收 4,000 後沖回：原項目剩下的 6,500 被沖掉，多出的 4,000 成為客戶的
    貸方項目。"""
    company = acc_owner.books()
    customer = acc_owner.create_customer("好客商行")
    sale = _receivable(acc_owner, customer, 10500)
    debit = _item(prod_engine, sale)
    receipt = _item(prod_engine, _receipt(acc_owner, customer, 4000))
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        open_items.match(ctx, debit["id"], receipt["id"], 4000, source_kind="t", source_id="1")
    version = acc_owner.voucher(sale)["row_version"]
    res = acc_owner.post(
        f"{VOUCHERS}/{sale}/reverse", {"reason": "出貨取消"}, record_version=version
    )
    assert res.status_code == 200, res.text
    reversal = _item(prod_engine, res.json()["result"])
    assert (reversal["dc"], reversal["amount"], reversal["settled_amount"]) == (
        "credit",
        10500,
        6500,
    )
    assert reversal["status"] == "open"
    [orig] = _rows(prod_engine, "SELECT * FROM acc_open_item WHERE id = :i", i=debit["id"])
    assert (orig["settled_amount"], orig["status"]) == (10500, "settled")
    # 沖回造成的結清不是收款：不寫 arap.open_item_settled，改寫 arap.open_item_reversed
    # （唯一的 settled 是收款 4,000 元被用完的那一筆）
    settled = _events(prod_engine, "arap.open_item_settled")
    assert [e["payload"]["open_item_id"] for e in settled] == [str(receipt["id"])]
    [event] = _events(prod_engine, "arap.open_item_reversed")
    assert event["payload"] == {
        "schema": 1,
        "open_item_id": str(debit["id"]),
        "source_doc_kind": "acc_voucher",
        "source_doc_id": sale,
        "voucher_id": res.json()["result"],
    }
    # 沖回產生的配對不能取消
    [match] = _rows(prod_engine, "SELECT id FROM acc_item_match WHERE source_kind = 'reversal'")
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        with pytest.raises(Problem) as exc:
            open_items.unmatch(ctx, match["id"])
    assert exc.value.code == "doc_status"


def test_settled_and_reversed_events_differ(acc_owner: AccUser, prod_engine: Engine, prod_settings):
    """收款結清寫 settled；沖回整張未收的應收時，兩個項目都結清但只寫 reversed。"""
    company = acc_owner.books()
    customer = acc_owner.create_customer("好客商行")
    paid = _item(prod_engine, _receivable(acc_owner, customer, 1000))
    receipt = _item(prod_engine, _receipt(acc_owner, customer, 1000))
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        open_items.match(ctx, paid["id"], receipt["id"], 1000, source_kind="t", source_id="1")
        with pytest.raises(ValueError):
            open_items.match(
                ctx, paid["id"], receipt["id"], 1, source_kind="reversal", source_id="x"
            )
    assert len(_events(prod_engine, "arap.open_item_settled")) == 2
    sale = _receivable(acc_owner, customer, 2000)
    version = acc_owner.voucher(sale)["row_version"]
    res = acc_owner.post(f"{VOUCHERS}/{sale}/reverse", {"reason": "開錯"}, record_version=version)
    assert res.status_code == 200, res.text
    assert len(_events(prod_engine, "arap.open_item_settled")) == 2
    reversed_events = _events(prod_engine, "arap.open_item_reversed")
    assert len(reversed_events) == 2
    assert {e["payload"]["voucher_id"] for e in reversed_events} == {res.json()["result"]}
