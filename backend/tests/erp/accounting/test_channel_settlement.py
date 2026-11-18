"""通路結算單據（Task 16，藍圖 #41）：月結對帳單確認後寫入 platform_periodic 發票請求、
「產生上月彙總發票請求」，以及月結第 4、5 步。"""

import uuid
from datetime import date
from typing import Any

import pytest
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.modules.erp.accounting.recon import channel_settlement, payouts
from tests.erp.accounting.closing_helpers import NOV, month, pin_clock, setup_books, step
from tests.erp.accounting.helpers import CHANNEL_SETTLEMENTS, AccUser, channel_shipments
from tests.erp.helpers import CHANNELS, erp_ctx
from tests.prod_helpers import error

NOV10 = date(2026, 11, 10)


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_clock(monkeypatch)


def _channel(owner: AccUser, kind: str, name: str) -> str:
    body = {"kind": kind, "display_name": name, "external_shop_id": name}
    return owner.create_doc(CHANNELS, body)


def _monthly(
    channel: str,
    key: str,
    lines: list[dict[str, Any]],
    split: list[tuple[str, int, str]] | None = None,
) -> dict[str, Any]:
    return {
        "channel_account_id": channel,
        "kind": "monthly_settlement",
        "statement_key": key,
        "period_from": "2026-11-01",
        "period_to": "2026-11-30",
        "net_amount": sum(line["net"] for line in lines),
        "lines": lines,
        "invoice_split": [
            {"label": label, "amount": amount, "issue_via": via}
            for label, amount, via in (split or [])
        ],
    }


def _order(seq: int, no: str, gross: int) -> dict[str, Any]:
    return {
        "line_seq": seq,
        "line_kind": "order",
        "gross": gross,
        "fees": [],
        "net": gross,
        "channel_order_no": no,
    }


def _requests(engine: Engine) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT * FROM evt_invoice_request ORDER BY id"))
        return [dict(r._mapping) for r in rows]


def _settlements(engine: Engine) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT * FROM acc_channel_settlement ORDER BY created_at"))
        return [dict(r._mapping) for r in rows]


def _voucher_count(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("SELECT count(*) FROM acc_voucher")).scalar_one())


@pytest.mark.usefixtures("without_einvoice_hooks")
def test_monthly_settlement_writes_invoice_request(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    owner = acc_owner
    company = setup_books(owner)
    momo = _channel(owner, "momo_store", "momo 好客店")
    shopee = _channel(owner, "shopee", "蝦皮")
    channel_shipments(
        prod_engine, prod_settings, company, momo, [("M-1", 1000), ("M-2", 2000)], NOV10
    )
    channel_shipments(
        prod_engine, prod_settings, company, shopee, [("S-1", 1050), ("S-2", 3150)], NOV10
    )
    statement = owner.ingest_payout(
        _monthly(momo, "H101-202611", [_order(1, "M-1", 1000), _order(2, "M-2", 2000)])
    )
    before = _voucher_count(prod_engine)
    assert owner.payout_verb(statement, "confirm", {}).status_code == 200
    # 只有撥款傳票（沖應收），發票請求不產生收入傳票
    assert _voucher_count(prod_engine) == before + 1
    with prod_engine.connect() as conn:
        revenue = conn.execute(
            text(
                "SELECT count(*) FROM acc_voucher_line l JOIN acc_voucher v"
                " ON v.company_id = l.company_id AND v.id = l.voucher_id"
                " WHERE v.source_kind = 'acc_payout_statement' AND l.account_id = :a"
            ),
            {"a": owner.acc_account_id("sales_revenue")},
        ).scalar_one()
    assert revenue == 0
    [request] = [r for r in _requests(prod_engine) if r["kind"] == "platform_periodic"]
    assert (request["source_kind"], request["status"]) == ("channel_settlement", "pending")
    assert request["source_doc_no"] == "momo 好客店 2026/11 月結"
    [settlement] = _settlements(prod_engine)
    assert settlement["total"] == 3000 and settlement["request_id"] == request["id"]
    assert request["source_id"] == settlement["id"]
    assert request["content"]["buyer_tax_id"] is None
    # 同一個通路帳號同一個月不能再產生
    res = owner.post(CHANNEL_SETTLEMENTS, {"channel_account_id": momo, "yyyymm": NOV})
    assert error(res) == (409, "settlement_exists")
    # 蝦皮沒有月結對帳單：產生上月彙總發票請求，金額＝11 月出貨的應收含稅合計
    owner.create_doc(CHANNEL_SETTLEMENTS, {"channel_account_id": shopee, "yyyymm": NOV})
    shopee_row = next(
        s for s in _settlements(prod_engine) if str(s["channel_account_id"]) == shopee
    )
    assert shopee_row["total"] == 4200
    assert error(owner.post(CHANNEL_SETTLEMENTS, {"channel_account_id": shopee})) == (
        422,
        "payload_invalid",
    )


def test_invoice_split_and_statement_key_in_request(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    owner = acc_owner
    company = setup_books(owner)
    momo = _channel(owner, "momo_store", "momo 好客店")
    split = [
        ("代收金額", 100000, "system"),
        ("mo 點／mo 幣折抵", 300, "platform_value_center"),
        ("抵用券", 200, "system"),
    ]
    statement = owner.ingest_payout(_monthly(momo, "H101-202611", [], split))
    assert owner.payout_verb(statement, "confirm", {}).status_code == 200
    [request] = _requests(prod_engine)
    content = request["content"]
    assert content["invoice_split"] == [
        {"label": label, "amount": amount, "issue_via": via} for label, amount, via in split
    ]
    assert content["statement_key"] == "H101-202611"
    assert [line["description"] for line in content["lines"]] == ["代收金額", "抵用券"]
    assert content["total"] == 100200
    assert content["net"] + content["tax"] == 100200
    assert content["lines"][0]["net"] == 95238 and content["lines"][0]["tax"] == 4762
    [settlement] = _settlements(prod_engine)
    assert settlement["statement_key"] == "H101-202611"

    # 沒有撥款資料：request_monthly 的 statement_key 與單一「代收金額」
    shopee = _channel(owner, "shopee", "蝦皮")
    channel_shipments(prod_engine, prod_settings, company, shopee, [("S-1", 1050)], NOV10)
    owner.create_doc(CHANNEL_SETTLEMENTS, {"channel_account_id": shopee, "yyyymm": NOV})
    request = _requests(prod_engine)[-1]["content"]
    assert request["statement_key"] == f"monthly:{shopee}:202611"
    assert request["invoice_split"] == [
        {"label": "代收金額", "amount": 1050, "issue_via": "system"}
    ]
    assert request["buyer_tax_id"] == "56801904"
    row = next(s for s in _settlements(prod_engine) if str(s["channel_account_id"]) == shopee)
    assert row["statement_key"] == request["statement_key"]

    # 蝦皮的月結資料沒有 invoice_split：視為單一 system 項目（金額是訂單金額合計）
    shop2 = _channel(owner, "shopee", "蝦皮二店")
    channel_shipments(prod_engine, prod_settings, company, shop2, [("T-1", 2100)], NOV10)
    statement = owner.ingest_payout(_monthly(shop2, "SPM-202611", [_order(1, "T-1", 2100)]))
    assert owner.payout_verb(statement, "confirm", {}).status_code == 200
    content = _requests(prod_engine)[-1]["content"]
    assert content["invoice_split"] == [
        {"label": "代收金額", "amount": 2100, "issue_via": "system"}
    ]
    assert content["statement_key"] == "SPM-202611" and content["total"] == 2100
    row = next(s for s in _settlements(prod_engine) if str(s["channel_account_id"]) == shop2)
    assert row["statement_key"] == "SPM-202611"


def test_close_steps_4_5(acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings):
    owner = acc_owner
    company = setup_books(owner)
    keys = [s["key"] for s in month(owner, NOV)["steps"]]
    assert "payout" not in keys and "input_docs" not in keys
    shopee = _channel(owner, "shopee", "蝦皮")
    channel_shipments(prod_engine, prod_settings, company, shopee, [("S-1", 1000)], NOV10)
    data = month(owner, NOV)
    payout = step(data, "payout")
    assert payout["status"] == "warn" and payout["required"] is False
    assert any("11 月還沒有寫入撥款資料" in r["text"] for r in payout["reasons"])
    assert step(data, "input_docs")["status"] == "done"
    assert [s["order"] for s in data["steps"] if s["key"] in ("payout", "input_docs")] == [4, 5]
    # 撥款入帳之後：有手續費等平台發票 → 第 5 步提醒
    body = {
        "channel_account_id": shopee,
        "kind": "payout",
        "statement_key": "SP-1",
        "period_from": "2026-11-01",
        "period_to": "2026-11-14",
        "payout_date": "2026-11-15",
        "net_amount": 950,
        "lines": [
            {
                "line_seq": 1,
                "line_kind": "order",
                "gross": 1000,
                "fees": [{"fee_kind": "commission", "amount": 50}],
                "net": 950,
                "channel_order_no": "S-1",
            }
        ],
    }
    statement = owner.ingest_payout(body)
    data = month(owner, NOV)
    # 有涵蓋本月的撥款資料就完成；待撥款與未撥款只列在摘要，不互相比較
    assert step(data, "payout")["status"] == "done"
    assert "已出貨未撥款 1,000 元" in step(data, "payout")["summary"]
    assert owner.payout_verb(statement, "confirm", {}).status_code == 200
    data = month(owner, NOV)
    input_step = step(data, "input_docs")
    assert input_step["status"] == "warn"
    assert any("平台手續費" in r["text"] for r in input_step["reasons"])
    payout = step(data, "payout")
    assert "「蝦皮待撥款」月底 950 元" in payout["summary"]


def test_settlement_outdated_after_redo(acc_owner: AccUser, prod_engine: Engine):
    owner = acc_owner
    setup_books(owner)
    momo = _channel(owner, "momo_store", "momo 好客店")
    v1 = owner.ingest_payout(_monthly(momo, "H101-202611", [], [("代收金額", 1000, "system")]))
    assert owner.payout_verb(v1, "confirm", {}).status_code == 200
    assert "settlement_outdated" not in [w["code"] for w in owner.payout(v1)["warnings"]]
    v2 = owner.ingest_payout(_monthly(momo, "H101-202611", [], [("代收金額", 1200, "system")]))
    assert owner.payout_verb(v2, "redo", {}).status_code == 200
    detail = owner.payout(v2)
    assert detail["statement"]["status"] == "confirmed"
    assert {
        "code": "settlement_outdated",
        "label": "這個月的彙總發票請求是依舊版撥款資料產生的，金額可能需要更正",
    } in detail["warnings"]
    # 發票請求不重寫（更正交給子專案 4）
    [request] = _requests(prod_engine)
    assert request["content"]["total"] == 1000


def test_settlement_from_shipments_differs(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    owner = acc_owner
    company = setup_books(owner)
    momo = _channel(owner, "momo_store", "momo 好客店")
    channel_shipments(prod_engine, prod_settings, company, momo, [("M-1", 1000)], NOV10)
    owner.create_doc(CHANNEL_SETTLEMENTS, {"channel_account_id": momo, "yyyymm": NOV})
    statement = owner.ingest_payout(
        _monthly(momo, "H101-202611", [], [("代收金額", 1200, "system")])
    )
    assert owner.payout_verb(statement, "confirm", {}).status_code == 200
    warnings = owner.payout(statement)["warnings"]
    assert {
        "code": "settlement_outdated",
        "label": "這個月的彙總發票請求是依出貨資料產生的，與這份撥款資料的金額不同，可能需要更正",
    } in warnings
    assert len(_requests(prod_engine)) == 1


def test_newer_statement_and_refresh(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    """子專案 4 Task 7（裁定 R-34）：重做後找到最新確認的月結對帳單，依它更新結算單據並回傳新的
    發票請求內容；發票請求本身不改。"""
    owner = acc_owner
    company = setup_books(owner)
    momo = _channel(owner, "momo_store", "momo 好客店")
    v1 = owner.ingest_payout(_monthly(momo, "H101-202611", [], [("代收金額", 1050, "system")]))
    assert owner.payout_verb(v1, "confirm", {}).status_code == 200
    [row] = _settlements(prod_engine)
    with Session(prod_engine) as db:
        settlement = channel_settlement.get(db, uuid.UUID(company), row["id"])
        assert settlement is not None
        assert channel_settlement.newer_statement(db, settlement) is None
    split = [("代收金額", 2100, "system"), ("mo 點折抵", 300, "platform_value_center")]
    v2 = owner.ingest_payout(_monthly(momo, "H101-202611", [], split))
    assert owner.payout_verb(v2, "redo", {}).status_code == 200
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        settlement = channel_settlement.get(ctx.db, uuid.UUID(company), row["id"])
        assert settlement is not None
        newer = channel_settlement.newer_statement(ctx.db, settlement)
        assert newer is not None and str(newer.id) == v2
        content = channel_settlement.refresh(ctx, settlement, newer)
    assert (content["total"], content["net"], content["tax"]) == (2100, 2000, 100)
    assert content["statement_key"] == "H101-202611"
    assert [line["description"] for line in content["lines"]] == ["代收金額"]
    [row] = _settlements(prod_engine)
    assert (row["total"], str(row["payout_statement_id"])) == (2400, v2)
    assert row["invoice_split"][1] == {
        "label": "mo 點折抵",
        "amount": 300,
        "issue_via": "platform_value_center",
    }
    with Session(prod_engine) as db:
        settlement = channel_settlement.get(db, uuid.UUID(company), row["id"])
        assert settlement is not None
        assert channel_settlement.newer_statement(db, settlement) is None
    [request] = _requests(prod_engine)
    assert request["content"]["total"] == 1050
    # 別的月份的撥款資料不能拿來更新這份結算單據（修正回合 1 M-5）
    dec = _monthly(momo, "H101-202612", [], [("代收金額", 500, "system")])
    dec.update(period_from="2026-12-01", period_to="2026-12-31")
    dec_id = owner.ingest_payout(dec)
    with erp_ctx(prod_engine, prod_settings, company, commit=False) as ctx:
        settlement = channel_settlement.get(ctx.db, uuid.UUID(company), row["id"])
        assert settlement is not None
        statement = payouts.load(ctx.db, uuid.UUID(company), dec_id)
        with pytest.raises(ValueError):
            channel_settlement.refresh(ctx, settlement, statement)
