"""帳齡、對帳單、往來餘額與欠款頁的頁籤（Task 9）。"""

import uuid
from datetime import date
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.modules.erp.accounting import api
from src.modules.erp.accounting.voucher import service
from src.modules.erp.accounting.voucher.service import LineIn, VoucherIn
from tests.erp.accounting.helpers import ACC, PARTY_BALANCE, PAYMENTS, RECEIPTS, AccUser
from tests.erp.helpers import add_member, erp_ctx
from tests.prod_helpers import error

AR_AGING = f"{ACC}/ar/aging"
AP_AGING = f"{ACC}/ap/aging"
AR_STATEMENT = f"{ACC}/ar/statement"
VIEWS = f"{ACC}/balances/views"


def _keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in _keys(v)}
    if isinstance(value, list):
        return {k for v in value for k in _keys(v)}
    return set()


def test_aging_buckets(acc_owner: AccUser):
    acc_owner.books(opening="2026-07-01")
    customer = acc_owner.create_customer("好客商行")
    for due, amount in (
        ("2026-11-30", 100),
        ("2026-11-15", 200),
        ("2026-10-20", 300),
        ("2026-09-10", 400),
        ("2026-08-01", 500),
    ):
        acc_owner.receivable(customer, amount, date=due, due=due)
    # 11/30 之後的單據不算
    acc_owner.receivable(customer, 999, date="2026-12-01")
    aging = acc_owner.ok(acc_owner.get(f"{AR_AGING}?as_of=2026-11-30&group=party"))
    assert aging["rows"] == [
        {
            "party_kind": "customer",
            "party_id": customer,
            "name": "好客商行",
            "current": 100,
            "d1_30": 200,
            "d31_60": 300,
            "d61_90": 400,
            "d90_plus": 500,
            "total": 1500,
        }
    ]
    assert aging["totals"] == {
        "current": 100,
        "d1_30": 200,
        "d31_60": 300,
        "d61_90": 400,
        "d90_plus": 500,
        "total": 1500,
    }
    assert [(c["key"], c["overdue"]) for c in aging["columns"]] == [
        ("current", False),
        ("d1_30", True),
        ("d31_60", True),
        ("d61_90", True),
        ("d90_plus", True),
    ]
    assert aging["columns"][0]["label"] == "還沒到期"
    assert aging["create_actions"] == [
        {"verb": "create", "label": "新增收款", "to": "/erp/money/receipts/new"}
    ]


def test_party_balance_and_sales_view(erp_app: TestClient, prod_engine: Engine, prod_settings):
    owner = AccUser(erp_app.app, prod_engine, "owner@example.com")
    company = owner.books()
    customer = owner.create_customer("好客商行")
    supplier = owner.supplier("大同茶行")
    owner.receivable(customer, 3000, date="2026-10-05", due="2026-10-15")
    owner.receivable(customer, 7000, date="2026-11-01", due="2099-12-31")
    receipt = owner.create_doc(
        RECEIPTS,
        {
            "party_kind": "customer",
            "party_id": customer,
            "doc_date": "2026-11-03",
            "method": "cash",
            "amount": 2000,
            "fee": 0,
            "allocations": [],
        },
    )
    assert owner.verb(RECEIPTS, receipt, "post").status_code == 200
    owner.payable(supplier, 15750)
    payment = owner.create_doc(
        PAYMENTS,
        {
            "party_kind": "supplier",
            "party_id": supplier,
            "doc_date": "2026-11-03",
            "method": "cash",
            "amount": 500,
            "fee": 0,
            "allocations": [],
        },
    )
    assert owner.verb(PAYMENTS, payment, "post").status_code == 200
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        got = api.party_balance(ctx.db, ctx.require_workspace().id, "customer", uuid.UUID(customer))
    assert got == {
        "receivable": 10000,
        "payable": 0,
        "advance": 2000,
        "prepaid": 0,
        "overdue": 3000,
    }
    supplier_balance = owner.ok(
        owner.get(f"{PARTY_BALANCE}?party_kind=supplier&party_id={supplier}")
    )
    assert supplier_balance == {
        "receivable": 0,
        "payable": 15750,
        "advance": 0,
        "prepaid": 500,
        "overdue": 0,
    }
    assert owner.ok(owner.get(VIEWS)) == [
        {"key": "ar", "label": "客戶欠我們"},
        {"key": "ap", "label": "我們欠供應商"},
    ]
    ap = owner.ok(owner.get(AP_AGING))
    assert [r["total"] for r in ap["rows"]] == [15750]

    sales = AccUser(erp_app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, company, "sales")
    aging = sales.ok(sales.get(f"{AR_AGING}?as_of=2026-11-30&group=party"))
    assert [r["total"] for r in aging["rows"]] == [10000]
    assert aging["create_actions"] == []
    assert not {"account", "account_id", "voucher", "voucher_id"} & _keys(aging)
    statement = sales.ok(sales.get(f"{AR_STATEMENT}?party_kind=customer&party_id={customer}"))
    assert not {"account", "account_id", "voucher", "voucher_id"} & _keys(statement)
    assert sales.ok(sales.get(VIEWS)) == [{"key": "ar", "label": "客戶欠我們"}]
    assert error(sales.get(AP_AGING)) == (403, "permission_denied")
    assert error(sales.get(f"{ACC}/ap/forecast?days=30")) == (403, "permission_denied")
    customer_balance = sales.ok(
        sales.get(f"{PARTY_BALANCE}?party_kind=customer&party_id={customer}")
    )
    assert customer_balance["receivable"] == 10000
    warehouse = AccUser(erp_app.app, prod_engine, "wh@example.com")
    add_member(prod_engine, warehouse, company, "warehouse")
    assert error(warehouse.get(AR_AGING)) == (403, "permission_denied")
    forecast = owner.ok(owner.get(f"{ACC}/ap/forecast?days=30"))
    assert forecast["total"] == 15750 and forecast["items"][0]["name"] == "大同茶行"


def _auto(
    owner: AccUser,
    ctx: Any,
    when: date,
    kind: str,
    no: str,
    customer: str,
    lines: list[tuple[str, int, int]],
) -> None:
    party = uuid.UUID(customer)
    service.create_and_post(
        ctx,
        VoucherIn(
            voucher_date=when,
            summary=no,
            lines=[
                LineIn(
                    account_id=uuid.UUID(owner.acc_account_id(role)),
                    debit=debit,
                    credit=credit,
                    party_kind="customer" if role == "ar" else None,
                    party_id=party if role == "ar" else None,
                )
                for role, debit, credit in lines
            ],
            kind="auto",
            source_kind="test",
            source_id=no,
            source_doc_kind=kind,
            source_doc_id=uuid.uuid4(),
            source_doc_no=no,
        ),
    )


def test_statement_rows(acc_owner: AccUser, prod_engine: Engine, prod_settings):
    company = acc_owner.books()
    customer = acc_owner.create_customer("好客商行")
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        ctx.actor_kind = "system"
        ctx.on_behalf_of_account_id = acc_owner.account_id
        _auto(
            acc_owner,
            ctx,
            date(2026, 10, 20),
            "sal_shipment",
            "SH-202610-0001",
            customer,
            [("ar", 1000, 0), ("sales_revenue", 0, 1000)],
        )
        _auto(
            acc_owner,
            ctx,
            date(2026, 11, 2),
            "sal_shipment",
            "SH-202611-0001",
            customer,
            [("ar", 10500, 0), ("sales_revenue", 0, 10500)],
        )
        _auto(
            acc_owner,
            ctx,
            date(2026, 11, 5),
            "sal_return",
            "SR-202611-0001",
            customer,
            [("sales_return", 500, 0), ("ar", 0, 500)],
        )
    items = acc_owner.ok(
        acc_owner.get(
            f"{ACC}/open-items?side=receivable&party_kind=customer&party_id={customer}&status=open"
        )
    )["items"]
    shipment = next(i for i in items if i["doc_no"] == "SH-202611-0001")
    assert shipment["doc_kind"] == "sal_shipment"
    receipt = acc_owner.create_doc(
        RECEIPTS,
        {
            "party_kind": "customer",
            "party_id": customer,
            "doc_date": "2026-11-10",
            "method": "cash",
            "amount": 6000,
            "fee": 0,
            "allocations": [{"open_item_id": shipment["id"], "amount": 6000}],
        },
    )
    assert acc_owner.verb(RECEIPTS, receipt, "post").status_code == 200
    receipt_no = acc_owner.doc(RECEIPTS, receipt)["doc_no"]
    out = acc_owner.ok(
        acc_owner.get(
            f"{AR_STATEMENT}?party_kind=customer&party_id={customer}&from=2026-11-01&to=2026-11-30"
        )
    )
    assert out["opening"] == 1000
    assert out["rows"] == [
        {
            "date": "2026-11-02",
            "doc_no": "SH-202611-0001",
            "kind": "出貨單",
            "amount": 10500,
            "balance": 11500,
        },
        {
            "date": "2026-11-05",
            "doc_no": "SR-202611-0001",
            "kind": "銷貨退回單",
            "amount": -500,
            "balance": 11000,
        },
        {
            "date": "2026-11-10",
            "doc_no": receipt_no,
            "kind": "收款單",
            "amount": -6000,
            "balance": 5000,
        },
    ]
    balance = acc_owner.ok(
        acc_owner.get(f"{PARTY_BALANCE}?party_kind=customer&party_id={customer}")
    )
    assert out["closing"] == balance["receivable"] == 5000


def test_aging_as_of_matches_ledger_after_void(acc_owner: AccUser):
    """應收 10,500（10/20），10/25 收 4,000，11/03 沖回出貨，之後作廢收款單：作廢的收款
    沖回傳票記在 10/25，所以 11/01 當天總帳的應收是 10,500，帳齡也要是 10,500（已取消的沖帳
    不算；再配對記在較晚的 11/03）；11/05 起兩邊都是 0。"""
    acc_owner.books()
    customer = acc_owner.create_customer("好客商行")
    sale = acc_owner.post_entry(
        "2026-10-20",
        [
            {"role": "ar", "debit": 10500, "party": customer},
            {"role": "sales_revenue", "credit": 10500},
        ],
    )
    item = acc_owner.voucher_item(sale)
    receipt = acc_owner.create_doc(
        RECEIPTS,
        {
            "party_kind": "customer",
            "party_id": customer,
            "doc_date": "2026-10-25",
            "method": "cash",
            "amount": 4000,
            "fee": 0,
            "allocations": [{"open_item_id": item, "amount": 4000}],
        },
    )
    assert acc_owner.verb(RECEIPTS, receipt, "post").status_code == 200
    version = acc_owner.voucher(sale)["row_version"]
    res = acc_owner.post(
        f"{ACC}/vouchers/{sale}/reverse",
        {"reason": "出貨取消", "voucher_date": "2026-11-03"},
        record_version=version,
    )
    assert res.status_code == 200, res.text
    assert acc_owner.verb(RECEIPTS, receipt, "void", {"reason": "收錯"}).status_code == 200

    def aging_total(as_of: str) -> int:
        return acc_owner.ok(acc_owner.get(f"{AR_AGING}?as_of={as_of}"))["totals"]["total"]

    def ledger(as_of: str) -> int:
        return acc_owner.ok(
            acc_owner.get(
                f"{AR_STATEMENT}?party_kind=customer&party_id={customer}&from=2026-10-01&to={as_of}"
            )
        )["closing"]

    assert aging_total("2026-10-31") == ledger("2026-10-31") == 10500
    assert aging_total("2026-11-01") == ledger("2026-11-01") == 10500
    assert aging_total("2026-11-05") == ledger("2026-11-05") == 0
    with acc_owner.engine.connect() as conn:
        rematch = (
            conn.execute(
                text(
                    "SELECT matched_on FROM acc_item_match WHERE source_kind = 'reversal'"
                    " AND voided_at IS NULL AND (debit_item_id = :i OR credit_item_id = :i)"
                    " ORDER BY id"
                ),
                {"i": item},
            )
            .scalars()
            .all()
        )
    assert [d.isoformat() for d in rematch] == ["2026-11-03", "2026-11-03"]
