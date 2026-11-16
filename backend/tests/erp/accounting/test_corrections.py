"""更正已過帳的傳票（Task 4）：沖回、調整（三張互相連結）、自動傳票的限制、沖回記到第一個
未鎖定的月份。"""

import uuid
from datetime import date
from typing import Any

from sqlalchemy import Engine, text

from src.modules.erp.accounting.voucher import corrections, service
from src.modules.erp.accounting.voucher.service import LineIn, VoucherIn
from tests.erp.accounting.helpers import VOUCHERS, AccUser
from tests.erp.helpers import erp_ctx
from tests.prod_helpers import error


def _rows(engine: Engine, sql: str, **params: object) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def _net(engine: Engine, code: str) -> int:
    [row] = _rows(
        engine,
        "SELECT COALESCE(SUM(b.debit_total - b.credit_total), 0) AS net FROM acc_balance b"
        " JOIN acc_account a ON a.company_id = b.company_id AND a.id = b.account_id"
        " WHERE a.code = :code",
        code=code,
    )
    return int(row["net"])


def test_reverse_and_adjust_keep_trail(acc_owner: AccUser, prod_engine: Engine):
    acc_owner.books()
    bank = acc_owner.bank_account_code(acc_owner.bank_account())
    original = acc_owner.post_voucher(
        "2026-11-10", [("6112", 20000, 0), (bank, 0, 20000)], summary="11 月房租"
    )
    doc = acc_owner.voucher(original)
    url = f"{VOUCHERS}/{original}/adjust"
    fixed = [
        acc_owner.voucher_line(("6117", 20000, 0)),
        acc_owner.voucher_line((bank, 0, 20000)),
    ]
    res = acc_owner.post(url, {"reason": "  ", "lines": fixed}, record_version=doc["row_version"])
    assert error(res) == (422, "reason_required")
    assert error(acc_owner.post(url, {"reason": "x", "lines": fixed})) == (
        428,
        "record_version_required",
    )
    reason = "科目記錯（房租不是修繕費）"
    res = acc_owner.post(url, {"reason": reason, "lines": fixed}, record_version=doc["row_version"])
    assert res.status_code == 200, res.text
    correction_id = res.json()["result"]

    doc = acc_owner.voucher(original)
    assert doc["reversed_by"] is not None
    assert doc["adjusted"]["reason"] == reason and doc["adjusted"]["by_name"]
    assert [a for a in doc["secondary_actions"] if a["verb"] != "recurring"] == [] and doc[
        "next_action"
    ] is None
    reversal = acc_owner.voucher(doc["reversed_by"]["id"])
    assert (reversal["kind"], reversal["kind_label"]) == ("reversal", "沖回傳票")
    assert reversal["reverses"] == {"id": original, "doc_no": doc["doc_no"]}
    assert reversal["summary"] == f"沖回 {doc['doc_no']}（2026/11/10）：{reason}"
    assert (
        reversal["voucher_date"] == "2026-11-10"
        and [a for a in reversal["secondary_actions"] if a["verb"] != "recurring"] == []
    )
    assert [(line["debit"], line["credit"]) for line in reversal["lines"]] == [
        (0, 20000),
        (20000, 0),
    ]
    correction = acc_owner.voucher(correction_id)
    assert correction["correction_of"] == {"id": original, "doc_no": doc["doc_no"]}
    assert correction["summary"] == "11 月房租" and correction["kind"] == "manual"
    assert correction["lines"][0]["account"]["code"] == "6117"
    # 帳：租金淨額 0、修繕費 20,000、銀行只扣一次
    assert _net(prod_engine, "6112") == 0
    assert _net(prod_engine, "6117") == 20000
    assert _net(prod_engine, bank) == -20000
    # 已經調整過的傳票不能再沖回或調整
    res = acc_owner.post(
        f"{VOUCHERS}/{original}/reverse", {"reason": "再一次"}, record_version=doc["row_version"]
    )
    assert error(res) == (409, "doc_status")
    # 沖回傳票不能再沖回
    res = acc_owner.post(
        f"{VOUCHERS}/{reversal['id']}/reverse",
        {"reason": "x"},
        record_version=reversal["row_version"],
    )
    assert error(res) == (409, "doc_status")
    # 一般的沖回：日期預設與原傳票相同
    other = acc_owner.post_voucher("2026-11-12", [("cash", 300, 0), ("sales_revenue", 0, 300)])
    version = acc_owner.voucher(other)["row_version"]
    res = acc_owner.post(
        f"{VOUCHERS}/{other}/reverse", {"reason": "重複入帳"}, record_version=version
    )
    assert res.status_code == 200, res.text
    back = acc_owner.voucher(res.json()["result"])
    assert back["voucher_date"] == "2026-11-12" and back["reverses"]["id"] == other
    assert _net(prod_engine, acc_owner.role_account("sales_revenue")["code"]) == 0
    # 三張傳票共用原傳票的來源，source_seq 依序
    seqs = _rows(
        prod_engine,
        "SELECT source_seq FROM acc_voucher WHERE source_id = :s ORDER BY source_seq",
        s=original,
    )
    assert [r["source_seq"] for r in seqs] == [1, 2, 3]


def _auto(
    owner: AccUser, engine: Engine, settings, company: str, customer: str, source_id: str
) -> str:
    ar = uuid.UUID(owner.acc_account_id("ar"))
    revenue = uuid.UUID(owner.acc_account_id("sales_revenue"))
    tax = uuid.UUID(owner.acc_account_id("output_vat"))
    party = uuid.UUID(customer)
    with erp_ctx(engine, settings, company) as ctx:
        ctx.actor_kind = "system"
        ctx.on_behalf_of_account_id = owner.account_id
        voucher_id = service.create_and_post(
            ctx,
            VoucherIn(
                voucher_date=date(2026, 11, 15),
                summary="出貨 SH-202611-0012",
                lines=[
                    LineIn(account_id=ar, debit=10500, party_kind="customer", party_id=party),
                    LineIn(account_id=revenue, credit=10000),
                    LineIn(account_id=tax, credit=500),
                ],
                kind="auto",
                source_kind="business_event",
                source_id=source_id,
                source_doc_kind="sal_shipment",
                source_doc_id=uuid.uuid4(),
                source_doc_no="SH-202611-0012",
                source_event_type="sales.shipment_posted",
            ),
        )
    return str(voucher_id)


def test_auto_voucher_rules(acc_owner: AccUser, prod_engine: Engine, prod_settings):
    company = acc_owner.books()
    customer = acc_owner.create_customer("好客商行")
    other = acc_owner.create_customer("好客商行（新店）")
    voucher_id = _auto(acc_owner, prod_engine, prod_settings, company, customer, "11")
    doc = acc_owner.voucher(voucher_id)
    # 自動傳票不提供沖回；調整的說明告訴使用者金額要到單據處理
    assert [a["verb"] for a in doc["secondary_actions"]] == ["adjust", "recurring"]
    assert "出貨單 SH-202611-0012" in doc["secondary_actions"][0]["hint"]
    version = doc["row_version"]
    res = acc_owner.post(
        f"{VOUCHERS}/{voucher_id}/reverse", {"reason": "錯了"}, record_version=version
    )
    assert error(res) == (409, "auto_voucher_reverse_blocked")
    body = res.json()["error"]
    assert body["message"] == (
        "這張傳票是 SH-202611-0012 自動產生的。要取消，請到出貨單 SH-202611-0012 作廢或開反向單據"
    )
    link = body["detail"]["links"][0]
    assert "SH-202611-0012" in link["label"] and link["kind"] == "sal_shipment"

    lines = [
        acc_owner.voucher_line(("ar", 10000, 0, customer)),
        acc_owner.voucher_line(("sales_revenue", 0, 9500)),
        acc_owner.voucher_line(("output_vat", 0, 500)),
    ]
    url = f"{VOUCHERS}/{voucher_id}/adjust"
    res = acc_owner.post(url, {"reason": "金額錯", "lines": lines}, record_version=version)
    assert error(res) == (409, "auto_voucher_amount_locked")
    assert res.json()["error"]["detail"]["links"][0]["label"] == "出貨單 SH-202611-0012"
    # 只改往來對象：成功；原客戶的應收被沖掉，新客戶有一筆應收
    lines = [
        acc_owner.voucher_line(("ar", 10500, 0, other)),
        acc_owner.voucher_line(("sales_revenue", 0, 10000)),
        acc_owner.voucher_line(("output_vat", 0, 500)),
    ]
    res = acc_owner.post(url, {"reason": "客戶選錯", "lines": lines}, record_version=version)
    assert res.status_code == 200, res.text
    correction = acc_owner.voucher(res.json()["result"])
    assert correction["kind"] == "auto" and correction["source_doc_no"] == "SH-202611-0012"
    items = _rows(
        prod_engine,
        "SELECT party_id, dc, amount, settled_amount, status FROM acc_open_item",
    )
    assert sorted((str(i["party_id"]), i["dc"], i["status"]) for i in items) == sorted(
        [
            (customer, "debit", "settled"),
            (customer, "credit", "settled"),
            (other, "debit", "open"),
        ]
    )

    # 入帳引擎（給來源）可以沖回自動傳票，例如出貨單作廢的反向事件
    second = _auto(acc_owner, prod_engine, prod_settings, company, customer, "12")
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        ctx.actor_kind = "system"
        reversal = corrections.reverse(
            ctx, second, reason="出貨單作廢", source_kind="business_event", source_id="13"
        )
    [row] = _rows(
        prod_engine,
        "SELECT source_kind, source_id, source_seq, kind FROM acc_voucher WHERE id = :v",
        v=reversal,
    )
    assert row == {
        "source_kind": "business_event",
        "source_id": "13",
        "source_seq": 1,
        "kind": "reversal",
    }


def test_reverse_into_first_open_month(acc_owner: AccUser, prod_engine: Engine):
    acc_owner.books()
    original = acc_owner.post_voucher("2026-10-15", [("cash", 800, 0), ("sales_revenue", 0, 800)])
    doc = acc_owner.voucher(original)
    assert doc["doc_no"] == "JV-202610-0001"
    acc_owner.lock_period("202610", at=None)
    doc = acc_owner.voucher(original)
    reverse = next(a for a in doc["secondary_actions"] if a["verb"] == "reverse")
    assert "10 月已經結帳" in reverse["hint"] and "2026/11/1" in reverse["hint"]
    # 指定鎖定月份的日期：409 period_locked
    res = acc_owner.post(
        f"{VOUCHERS}/{original}/reverse",
        {"reason": "重複", "voucher_date": "2026-10-20"},
        record_version=doc["row_version"],
    )
    assert error(res) == (409, "period_locked")
    res = acc_owner.post(
        f"{VOUCHERS}/{original}/reverse", {"reason": "重複"}, record_version=doc["row_version"]
    )
    assert res.status_code == 200, res.text
    reversal = acc_owner.voucher(res.json()["result"])
    assert reversal["voucher_date"] == "2026-11-01" and reversal["period"] == "202611"
    assert "沖回" in reversal["summary"] and "JV-202610-0001" in reversal["summary"]
    assert reversal["doc_no"] == "JV-202611-0001"


def test_adjustment_period_voucher_reversible_after_december_locked(
    acc_owner: AccUser, prod_engine: Engine
):
    """決算調整期（202613）的傳票有應收明細：12 月鎖定、13 期未鎖定時，沖回與調整都記在 13 期，
    未沖項目的配對也檢查 13 期（不是日期所在的 12 月）。"""
    acc_owner.books()
    customer = acc_owner.create_customer("好客商行")
    lines = [("ar", 5000, 0, customer), ("sales_revenue", 0, 5000)]
    first = acc_owner.post_voucher("2026-12-31", lines, summary="年底補記應收", period="202613")
    second = acc_owner.post_voucher("2026-12-31", lines, summary="年底補記應收", period="202613")
    assert acc_owner.voucher(first)["period"] == "202613"
    acc_owner.lock_period("202612")

    doc = acc_owner.voucher(first)
    res = acc_owner.post(
        f"{VOUCHERS}/{first}/reverse", {"reason": "重複"}, record_version=doc["row_version"]
    )
    assert res.status_code == 200, res.text
    reversal = acc_owner.voucher(res.json()["result"])
    assert (reversal["voucher_date"], reversal["period"]) == ("2026-12-31", "202613")

    doc = acc_owner.voucher(second)
    fixed = [
        acc_owner.voucher_line(("ar", 5000, 0, customer)),
        acc_owner.voucher_line(("6117", 0, 5000)),
    ]
    res = acc_owner.post(
        f"{VOUCHERS}/{second}/adjust",
        {"reason": "科目記錯", "lines": fixed},
        record_version=doc["row_version"],
    )
    assert res.status_code == 200, res.text
    assert acc_owner.voucher(res.json()["result"])["period"] == "202613"
    matches = _rows(prod_engine, "SELECT period, source_kind FROM acc_item_match")
    assert matches and all(m["period"] == "202613" for m in matches)
    # 13 期也鎖定後就不行了
    acc_owner.lock_period("202613")
    third = acc_owner.voucher(res.json()["result"])
    res = acc_owner.post(
        f"{VOUCHERS}/{third['id']}/reverse",
        {"reason": "x", "voucher_date": "2026-12-31"},
        record_version=third["row_version"],
    )
    assert error(res) == (409, "period_locked")
