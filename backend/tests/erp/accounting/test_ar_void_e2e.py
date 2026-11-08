"""端到端（Task 6 入帳＋Task 9 收款，合併點 B 後由 Task 13 補上）：出貨 → 收款 → 出貨單作廢
→ 收款單作廢。最後客戶沒有未沖項目、應收帳款明細帳餘額為 0，帳齡與總帳一致；每一步的帳齡
合計都等於總帳上這位客戶的應收餘額。"""

from typing import Any

from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.core import clock
from tests.erp.accounting.helpers import (
    ACC,
    OPEN_ITEMS,
    PARTY_BALANCE,
    RECEIPTS,
    AccUser,
    consume_all,
)
from tests.erp.helpers import SHIPMENTS


def _ledger(owner: AccUser, engine: Engine, customer: str) -> int:
    """總帳上這位客戶在應收帳款（含細項）的借減貸。"""
    ar = owner.acc_account_id("ar")
    with engine.connect() as conn:
        return int(
            conn.execute(
                text(
                    "WITH RECURSIVE tree AS (SELECT id FROM acc_account WHERE id = :a"
                    " UNION ALL SELECT c.id FROM acc_account c JOIN tree t ON c.parent_id = t.id)"
                    " SELECT COALESCE(SUM(l.debit - l.credit), 0) FROM acc_voucher_line l"
                    " JOIN acc_voucher v ON v.company_id = l.company_id AND v.id = l.voucher_id"
                    " WHERE v.status = 'posted' AND l.party_id = :p"
                    " AND l.account_id IN (SELECT id FROM tree)"
                ),
                {"a": ar, "p": customer},
            ).scalar_one()
        )


def _aging_total(owner: AccUser, customer: str) -> int:
    today = clock.utcnow().astimezone(clock.TAIPEI).date().isoformat()
    data = owner.ok(owner.get(f"{ACC}/ar/aging?as_of={today}&group=party"))
    return sum(r["total"] for r in data["rows"] if r["party_id"] == customer)


def _open(owner: AccUser, customer: str) -> list[dict[str, Any]]:
    query = f"side=receivable&party_kind=customer&party_id={customer}&status=open"
    return owner.ok(owner.get(f"{OPEN_ITEMS}?{query}"))["items"]


def _agree(owner: AccUser, engine: Engine, customer: str) -> int:
    ledger = _ledger(owner, engine, customer)
    assert _aging_total(owner, customer) == ledger
    return ledger


def test_shipment_receipt_then_both_voided(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    owner = acc_owner
    owner.books()
    item = owner.item("茉莉綠茶", sale_price_minor=10000)
    customer = owner.create_customer("好客商行")
    owner.stock(item, owner.main_warehouse(), "10")
    so = owner.confirmed_order(customer, [{"item_id": item, "qty": "2"}])
    shipment = owner.ship(so)
    consume_all(prod_engine, prod_settings)
    [due] = _open(owner, customer)
    total = due["open_amount"]
    assert total > 0 and _agree(owner, prod_engine, customer) == total

    today = clock.utcnow().astimezone(clock.TAIPEI).date().isoformat()
    receipt = owner.create_doc(
        RECEIPTS,
        {
            "party_kind": "customer",
            "party_id": customer,
            "doc_date": today,
            "method": "cash",
            "amount": total,
            "fee": 0,
            "allocations": [{"open_item_id": due["id"], "amount": total}],
        },
    )
    assert owner.verb(RECEIPTS, receipt, "post").status_code == 200
    assert _open(owner, customer) == []
    assert _agree(owner, prod_engine, customer) == 0

    res = owner.verb(SHIPMENTS, shipment, "void", {"reason": "客戶取消"})
    assert res.status_code == 200, res.text
    consume_all(prod_engine, prod_settings)
    # 出貨沖回、錢已收：客戶多付了這筆錢（應收貸方）
    assert _agree(owner, prod_engine, customer) == -total

    res = owner.verb(RECEIPTS, receipt, "void", {"reason": "退款給客戶"})
    assert res.status_code == 200, res.text
    assert _open(owner, customer) == []
    assert _agree(owner, prod_engine, customer) == 0
    balance = owner.ok(owner.get(f"{PARTY_BALANCE}?party_kind=customer&party_id={customer}"))
    assert balance["receivable"] == 0 and balance["overdue"] == 0
    with prod_engine.connect() as conn:
        still_open = conn.execute(
            text("SELECT count(*) FROM acc_open_item WHERE party_id = :p AND status = 'open'"),
            {"p": customer},
        ).scalar_one()
    assert still_open == 0
