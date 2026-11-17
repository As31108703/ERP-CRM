"""平台撥款對帳（Task 16，情境第 4 步）：撥款資料逐列對到通路應收、確認入帳、銀行明細沖待撥款、
新版本重做入帳。"""

from datetime import date
from typing import Any

import pytest
from sqlalchemy import Engine, text

from src.config.settings import Settings
from tests.erp.accounting.closing_helpers import pin_clock, setup_books
from tests.erp.accounting.helpers import (
    BANK_LINES,
    BANK_STATEMENTS,
    VOUCHERS,
    AccUser,
    channel_shipments,
)
from tests.erp.helpers import CHANNELS
from tests.prod_helpers import error

NOV10 = date(2026, 11, 10)
MISSING_TEXT = "找不到這張訂單的應收：可能訂單還沒匯入或還沒出貨"


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_clock(monkeypatch)


def _shopee(owner: AccUser, name: str = "蝦皮") -> str:
    body = {"kind": "shopee", "display_name": name, "external_shop_id": "SHOP-1"}
    return owner.create_doc(CHANNELS, body)


def _line(seq: int, no: str | None, gross: int, fees: list[tuple[str, int]], net: int, **kw: Any):
    return {
        "line_seq": seq,
        "line_kind": kw.pop("line_kind", "order"),
        "gross": gross,
        "fees": [{"fee_kind": k, "amount": a} for k, a in fees],
        "net": net,
        "channel_order_no": no,
        **kw,
    }


def _body(channel: str, lines: list[dict[str, Any]], key: str = "SP-20261115-01", **kw: Any):
    return {
        "channel_account_id": channel,
        "kind": kw.pop("kind", "payout"),
        "statement_key": key,
        "period_from": "2026-11-01",
        "period_to": "2026-11-14",
        "payout_date": "2026-11-15",
        "net_amount": sum(line["net"] for line in lines),
        "lines": lines,
        "source": "api",
        **kw,
    }


def _rows(engine: Engine, sql: str, **params: Any) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def _payout_voucher(owner: AccUser, engine: Engine, statement: str) -> dict[str, Any]:
    [row] = _rows(
        engine,
        "SELECT id FROM acc_voucher WHERE source_kind = 'acc_payout_statement'"
        " AND source_id = :s AND kind = 'auto' AND reversed_by_voucher_id IS NULL",
        s=statement,
    )
    return owner.voucher(str(row["id"]))


def _sides(owner: AccUser, voucher: dict[str, Any]) -> dict[tuple[str, str], int]:
    out: dict[tuple[str, str], int] = {}
    for line in voucher["lines"]:
        side = "debit" if line["debit"] else "credit"
        key = (line["account"]["id"], side)
        out[key] = out.get(key, 0) + (line["debit"] or line["credit"])
    return out


def test_shopee_payout_38_orders(acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings):
    owner = acc_owner
    company = setup_books(owner)
    assert "channel_accounts" not in owner.view()["nav_features"]
    shopee = _shopee(owner)
    # 第一個通路帳號建立後，重新讀 view 就出現撥款對帳
    assert owner.view()["nav_features"] == ["channel_accounts"]
    orders = [(f"26111000{i:02d}", 1200) for i in range(1, 39)]
    channel_shipments(prod_engine, prod_settings, company, shopee, orders, NOV10)
    lines = [
        _line(i, no, 1200, [("commission", 60), ("payment_fee", 24)], 1116)
        for i, (no, _total) in enumerate(orders, start=1)
    ]
    statement = owner.ingest_payout(_body(shopee, lines))
    detail = owner.payout(statement)
    assert {t["key"]: t["count"] for t in detail["tabs"]} == {
        "exact": 38,
        "amount_diff": 0,
        "missing": 0,
    }
    assert [t["label"] for t in detail["tabs"]] == ["完全相符", "金額不同", "找不到訂單"]
    assert all(line["resolution_options"] == [] for line in detail["lines"])
    assert detail["clearing"]["explanation"] == "這裡是錢包裡還沒提領的錢"
    assert detail["next_action"] == {"verb": "confirm", "label": "確認撥款入帳"}
    assert detail["statement"]["status"] == "unconfirmed"
    assert detail["warnings"] == []
    first = detail["lines"][0]
    assert first["fees"][0] == {
        "fee_kind": "commission",
        "label": "成交手續費",
        "amount": 60,
        "raw_name": None,
        "warnings": [],
    }
    assert first["cells"]["gross"] == 1200 and first["open_item_id"] is not None

    res = owner.payout_verb(statement, "confirm", {"resolutions": []})
    assert res.status_code == 200, res.text
    voucher = _payout_voucher(owner, prod_engine, statement)
    assert voucher["summary"] == (
        "蝦皮 11/15 撥款 38 筆訂單：訂單金額 45,600 元，扣成交手續費 2,280 元、金流費 912 元，"
        "淨額 42,408 元放在『蝦皮待撥款』，等錢進銀行後沖掉。"
    )
    clearing = owner.clearing_account("蝦皮待撥款")
    assert clearing["code"].startswith(owner.role_account("platform_clearing")["code"] + "-")
    sides = _sides(owner, voucher)
    assert sides == {
        (owner.acc_account_id("ar"), "credit"): 45600,
        (owner.acc_account_id("platform_fee"), "debit"): 3040,
        (owner.acc_account_id("input_vat"), "debit"): 152,
        (clearing["id"], "debit"): 42408,
    }
    assert "platform_fee_other" not in [w["code"] for w in voucher["warnings"]]
    items = _rows(
        prod_engine,
        "SELECT status FROM acc_open_item WHERE party_id = CAST(:c AS uuid)"
        " AND channel_order_no IS NOT NULL",
        c=shopee,
    )
    assert len(items) == 38 and {i["status"] for i in items} == {"settled"}
    pending = _rows(prod_engine, "SELECT net, tax, vat_period FROM acc_fee_input_pending")
    assert pending == [{"net": 3040, "tax": 152, "vat_period": "11512"}]
    # 入帳後：狀態、按鈕與比對結果固定在確認當時
    detail = owner.payout(statement)
    assert detail["statement"]["status_label"] == "已入帳"
    assert detail["next_action"] is None and detail["secondary_actions"] == []
    assert {t["key"]: t["count"] for t in detail["tabs"]}["exact"] == 38
    assert detail["clearing"] == {
        "label": "蝦皮待撥款",
        "balance": 42408,
        "explanation": "這裡是錢包裡還沒提領的錢",
    }
    assert error(owner.payout_verb(statement, "confirm", {})) == (409, "payout_confirmed")


def test_amount_diff_and_missing(acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings):
    owner = acc_owner
    company = setup_books(owner)
    shopee = _shopee(owner)
    channel_shipments(
        prod_engine, prod_settings, company, shopee, [("A-1", 1000), ("B-1", 1000)], NOV10
    )
    lines = [
        _line(1, "A-1", 1000, [], 1000),
        # 平台分攤折價券：比應收少 50 元
        _line(2, "B-1", 950, [], 950),
        _line(3, "C-404", 500, [], 500),
    ]
    statement = owner.ingest_payout(_body(shopee, lines))
    detail = owner.payout(statement)
    by_seq = {line["line_seq"]: line for line in detail["lines"]}
    assert [by_seq[i]["match"] for i in (1, 2, 3)] == ["exact", "amount_diff", "missing"]
    assert by_seq[2]["diff"] == 50
    assert [o["value"] for o in by_seq[2]["resolution_options"]] == [
        "sales_allowance",
        "platform_fee",
    ]
    assert by_seq[3]["explanation"] == MISSING_TEXT
    assert [o["value"] for o in by_seq[3]["resolution_options"]] == ["other_income"]
    assert by_seq[3]["open_item_id"] is None
    # 沒有選處理方式：409，什麼都沒寫
    res = owner.payout_verb(statement, "confirm", {})
    assert error(res) == (409, "payout_unresolved")
    assert "第 2、3 列" in res.json()["error"]["message"]
    only = {"resolutions": [{"line_seq": 2, "as": "sales_allowance"}]}
    assert error(owner.payout_verb(statement, "confirm", only)) == (409, "payout_unresolved")
    wrong = {"resolutions": [{"line_seq": 3, "as": "sales_allowance"}]}
    assert error(owner.payout_verb(statement, "confirm", wrong)) == (422, "payload_invalid")
    extra = {"resolutions": [{"line_seq": 1, "as": "platform_fee"}]}
    assert error(owner.payout_verb(statement, "confirm", extra)) == (422, "payload_invalid")
    assert _rows(prod_engine, "SELECT id FROM acc_payout_match") == []
    body = {
        "resolutions": [
            {"line_seq": 2, "as": "sales_allowance"},
            {"line_seq": 3, "as": "other_income"},
        ]
    }
    res = owner.payout_verb(statement, "confirm", body)
    assert res.status_code == 200, res.text
    voucher = _payout_voucher(owner, prod_engine, statement)
    clearing = owner.clearing_account("蝦皮待撥款")
    assert _sides(owner, voucher) == {
        (owner.acc_account_id("ar"), "credit"): 2000,
        (owner.acc_account_id("sales_allowance"), "debit"): 50,
        (owner.acc_account_id("other_income"), "credit"): 500,
        (clearing["id"], "debit"): 2450,
    }
    detail = owner.payout(statement)
    by_seq = {line["line_seq"]: line for line in detail["lines"]}
    assert by_seq[2]["match"] == "amount_diff" and by_seq[2]["resolution"] == "sales_allowance"
    assert by_seq[2]["resolution_options"] == []


def test_other_fee_flagged(acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings):
    owner = acc_owner
    company = setup_books(owner)
    shopee = _shopee(owner)
    channel_shipments(prod_engine, prod_settings, company, shopee, [("O-1", 1000)], NOV10)
    line = _line(1, "O-1", 1000, [("commission", 50), ("other", 30)], 920)
    line["detail"] = {"欄位": "活動費"}
    statement = owner.ingest_payout(_body(shopee, [line]))
    detail = owner.payout(statement)
    [out] = detail["lines"]
    assert out["match"] == "exact"
    assert out["fees"][1] == {
        "fee_kind": "other",
        "label": "其他扣款",
        "amount": 30,
        "raw_name": "活動費",
        "warnings": [{"code": "platform_fee_other", "label": "請確認"}],
    }
    assert owner.payout_verb(statement, "confirm", {}).status_code == 200
    voucher = _payout_voucher(owner, prod_engine, statement)
    assert "platform_fee_other" in [w["code"] for w in voucher["warnings"]]
    memos = [line["memo"] or "" for line in voucher["lines"]]
    assert any("活動費" in m for m in memos)


def _cleared_payout(owner: AccUser, prod_engine: Engine, prod_settings: Settings) -> tuple:
    company = setup_books(owner)
    shopee = _shopee(owner)
    channel_shipments(
        prod_engine, prod_settings, company, shopee, [("P-1", 1000), ("P-2", 2000)], NOV10
    )
    lines = [
        _line(1, "P-1", 1000, [("commission", 50)], 950),
        _line(2, "P-2", 2000, [("commission", 100)], 1900),
    ]
    statement = owner.ingest_payout(_body(shopee, lines, key="SPX2611150099"))
    assert owner.payout_verb(statement, "confirm", {}).status_code == 200
    return company, shopee, statement


def test_bank_line_clears_platform_clearing(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    owner = acc_owner
    _company, shopee, _statement = _cleared_payout(owner, prod_engine, prod_settings)
    assert owner.clearing_account("蝦皮待撥款")["balance"] == 2850
    bank = owner.bank_account()
    statement = owner.import_statement(
        [
            ["2026-11-16", "蝦皮撥款 spx2611150099", "", "2850", "2850"],
            ["2026-11-20", "平台轉入", "", "100", "2950"],
        ],
        bank,
    )
    line = owner.statement_line(statement, "2026-11-16", 2850)
    [suggestion] = line["suggestions"]
    assert suggestion["kind"] == "platform_payout" and suggestion["confidence"] == "exact"
    assert suggestion["label"] == "沖掉「蝦皮待撥款」2,850 元"
    assert "SPX2611150099" in suggestion["reason"]
    res = owner.post(
        f"{BANK_STATEMENTS}/{statement}/confirm-matches", {"suggestion_ids": [suggestion["id"]]}
    )
    assert res.status_code == 200, res.text
    assert owner.clearing_account("蝦皮待撥款")["balance"] == 0
    line = owner.statement_line(statement, "2026-11-16", 2850)
    assert line["status"] == "matched" and line["matched"]["kind"] == "acc_voucher"
    # 沒有撥款編號的存入：選通路帳號直接處理
    other = owner.statement_line(statement, "2026-11-20", 100)
    verbs = [a["verb"] for a in other["actions"]]
    assert "platform_payout" in verbs
    res = owner.post(f"{BANK_LINES}/{other['id']}/resolve", {"action": "platform_payout"})
    assert error(res) == (422, "payload_invalid")
    res = owner.post(
        f"{BANK_LINES}/{other['id']}/resolve",
        {"action": "platform_payout", "channel_account_id": shopee},
    )
    assert res.status_code == 200, res.text
    assert owner.clearing_account("蝦皮待撥款")["balance"] == -100
    voucher = owner.voucher(owner.statement_line(statement, "2026-11-20", 100)["matched"]["id"])
    assert voucher["summary"].startswith("平台撥款：蝦皮撥入台北富邦活存")
    # 取消處理：沖回那張傳票，明細回到還沒對上
    res = owner.post(f"{BANK_LINES}/{other['id']}/unresolve", {"reason": "其實是客戶匯款"})
    assert res.status_code == 200, res.text
    assert owner.clearing_account("蝦皮待撥款")["balance"] == 0
    assert owner.statement_line(statement, "2026-11-20", 100)["status"] == "unmatched"


def test_redo_superseded_confirmed(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    owner = acc_owner
    _company, shopee, first = _cleared_payout(owner, prod_engine, prod_settings)
    old_voucher = _payout_voucher(owner, prod_engine, first)
    # 平台更正報表：第 2 列手續費改成 120 → 新版本，舊版已入帳 → 待處理
    lines = [
        _line(1, "P-1", 1000, [("commission", 50)], 950),
        _line(2, "P-2", 2000, [("commission", 120)], 1880),
    ]
    second = owner.ingest_payout(_body(shopee, lines, key="SPX2611150099"))
    assert second != first
    old = owner.payout(first)
    assert old["statement"]["status"] == "needs_redo"
    assert old["superseded_by"] == {"id": second}
    assert [a["verb"] for a in old["secondary_actions"]] == ["redo"]
    assert old["secondary_actions"][0]["label"] == "重做撥款入帳"
    new = owner.payout(second)
    assert new["next_action"] is None
    # 舊版還在入帳中：即時比對看不到被舊版沖掉的應收，不讓人選處理方式，並說明要先重做
    assert all(line["resolution_options"] == [] for line in new["lines"])
    assert {
        "code": "redo_pending",
        "label": "舊版已入帳：按「重做撥款入帳」後才會重新比對這一版",
    } in new["warnings"]
    assert [a["verb"] for a in new["secondary_actions"]] == ["redo"]
    assert error(owner.payout_verb(second, "confirm", {})) == (409, "payout_redo_required")
    assert error(owner.payout_verb(first, "confirm", {})) == (409, "payout_superseded")
    statuses = owner.ok(owner.get("/api/v1/accounting/payouts?status=needs_redo"))["items"]
    assert [s["id"] for s in statuses] == [first]

    res = owner.payout_verb(first, "redo", {})
    assert res.status_code == 200, res.text
    # 舊傳票沖回、新版入帳
    reversed_ = owner.voucher(old_voucher["id"])
    assert reversed_["reversed_by"] is not None
    voucher = _payout_voucher(owner, prod_engine, second)
    clearing = owner.clearing_account("蝦皮待撥款")
    assert _sides(owner, voucher)[(clearing["id"], "debit")] == 2830
    assert clearing["balance"] == 2830
    assert owner.payout(first)["statement"]["status"] == "superseded"
    assert owner.payout(second)["statement"]["status"] == "confirmed"
    items = _rows(
        prod_engine,
        "SELECT status FROM acc_open_item WHERE party_id = CAST(:c AS uuid)"
        " AND channel_order_no IS NOT NULL",
        c=shopee,
    )
    assert {i["status"] for i in items} == {"settled"}
    pending = _rows(prod_engine, "SELECT voucher_id FROM acc_fee_input_pending")
    assert [str(p["voucher_id"]) for p in pending] == [voucher["id"]]
    assert error(owner.payout_verb(second, "redo", {})) == (409, "payout_redo_not_needed")
    assert owner.get(f"{VOUCHERS}/{voucher['id']}").status_code == 200


def test_redo_hidden_when_old_match_month_locked(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    """舊版入帳的沖帳所在月份已結帳：不給重做，說明要重新開啟哪個月份（final review M-1）。"""
    owner = acc_owner
    _company, shopee, first = _cleared_payout(owner, prod_engine, prod_settings)
    owner.lock_period("202611")
    lines = [
        _line(1, "P-1", 1000, [("commission", 50)], 950),
        _line(2, "P-2", 2000, [("commission", 120)], 1880),
    ]
    second = owner.ingest_payout(_body(shopee, lines, key="SPX2611150099"))
    message = (
        "舊版入帳的沖帳記在 2026 年 11 月，已經結帳，不能重做撥款入帳；"
        "要重做請先請記帳士重新開啟 2026 年 11 月"
    )
    for statement in (first, second):
        out = owner.payout(statement)
        assert out["secondary_actions"] == []
        assert {"code": "redo_period_locked", "label": message} in out["warnings"]
    res = owner.payout_verb(first, "redo", {})
    assert error(res) == (409, "period_locked")
    assert res.json()["error"]["message"] == message


def test_redo_carries_choices_by_order_no(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    owner = acc_owner
    company = setup_books(owner)
    shopee = _shopee(owner)
    channel_shipments(
        prod_engine, prod_settings, company, shopee, [("A-1", 1000), ("B-1", 1000)], NOV10
    )
    key = "SP-REORDER"
    v1 = owner.ingest_payout(
        _body(shopee, [_line(1, "A-1", 950, [], 950), _line(2, "B-1", 1000, [], 1000)], key=key)
    )
    choose_a = {"resolutions": [{"line_seq": 1, "as": "platform_fee"}]}
    assert owner.payout_verb(v1, "confirm", choose_a).status_code == 200
    # 平台重排了報表、B 也被分攤折價券：A 的選擇不能套到第 1 列（現在是 B）
    v2 = owner.ingest_payout(
        _body(shopee, [_line(1, "B-1", 970, [], 970), _line(2, "A-1", 950, [], 950)], key=key)
    )
    assert owner.payout_verb(v2, "redo", {}).status_code == 200
    assert owner.payout(v2)["statement"]["status"] == "unconfirmed"
    detail = owner.payout(v2)
    assert all(line["resolution_options"] for line in detail["lines"])
    both = {
        "resolutions": [
            {"line_seq": 1, "as": "sales_allowance"},
            {"line_seq": 2, "as": "platform_fee"},
        ]
    }
    assert owner.payout_verb(v2, "confirm", both).status_code == 200
    # 再重排一次：兩列都以（種類, 平台訂單編號）沿用，差額正負沒變 → 自動入帳
    v3 = owner.ingest_payout(
        _body(
            shopee,
            [_line(1, "A-1", 950, [], 950), _line(2, "B-1", 970, [("commission", 10)], 960)],
            key=key,
        )
    )
    assert owner.payout_verb(v3, "redo", {}).status_code == 200
    assert owner.payout(v3)["statement"]["status"] == "confirmed"
    sides = _sides(owner, _payout_voucher(owner, prod_engine, v3))
    assert sides[(owner.acc_account_id("sales_allowance"), "debit")] == 30
    assert sides[(owner.acc_account_id("platform_fee"), "debit")] == 60
    # 差額正負改變（A 多撥了）：不沿用，留給使用者
    v4 = owner.ingest_payout(
        _body(
            shopee,
            [_line(1, "A-1", 1050, [], 1050), _line(2, "B-1", 970, [("commission", 10)], 960)],
            key=key,
        )
    )
    assert owner.payout_verb(v4, "redo", {}).status_code == 200
    assert owner.payout(v4)["statement"]["status"] == "unconfirmed"


def test_payout_mismatched(acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings):
    owner = acc_owner
    company = setup_books(owner)
    shopee = _shopee(owner)
    channel_shipments(prod_engine, prod_settings, company, shopee, [("A-1", 1000)], NOV10)
    body = _body(shopee, [_line(1, "A-1", 1000, [], 1000)])
    body["net_amount"] = 990
    statement = owner.ingest_payout(body)
    detail = owner.payout(statement)
    assert "net_mismatch" in [w["code"] for w in detail["warnings"]]
    assert error(owner.payout_verb(statement, "confirm", {})) == (409, "payout_mismatched")
    assert _rows(prod_engine, "SELECT id FROM acc_payout_match") == []


def test_rule20_downgraded_when_cleared_or_not_enough(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    owner = acc_owner
    _company, shopee, _statement = _cleared_payout(owner, prod_engine, prod_settings)
    bank = owner.bank_account()
    first = owner.import_statement(
        [["2026-11-16", "蝦皮撥款 SPX2611150099", "", "2850", "2850"]], bank
    )
    [suggestion] = owner.statement_line(first, "2026-11-16", 2850)["suggestions"]
    assert suggestion["confidence"] == "exact"
    res = owner.post(
        f"{BANK_STATEMENTS}/{first}/confirm-matches", {"suggestion_ids": [suggestion["id"]]}
    )
    assert res.status_code == 200, res.text
    # 另一筆帶同一個撥款編號的存入：已經沖過 → 只列「可能是」，不預設勾選
    second = owner.import_statement(
        [["2026-11-25", "蝦皮撥款 SPX2611150099", "", "2850", "5700"]], bank
    )
    [again] = owner.statement_line(second, "2026-11-25", 2850)["suggestions"]
    assert again["confidence"] == "possible"
    assert "這份撥款資料已經有銀行明細沖過" in again["reason"]
    # 還沒入帳的撥款資料：待撥款餘額不夠 → 「可能是」
    lines = [_line(1, None, 0, [("ad_fee", -500)], 500, line_kind="adjustment")]
    owner.ingest_payout(_body(shopee, lines, key="SPX2611300001"))
    third = owner.import_statement(
        [["2026-11-30", "蝦皮撥款 SPX2611300001", "", "500", "6200"]], bank
    )
    [late] = owner.statement_line(third, "2026-11-30", 500)["suggestions"]
    assert late["confidence"] == "possible"
    assert "目前只有 0 元" in late["reason"]


def test_redo_does_not_carry_ambiguous_new_lines(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    owner = acc_owner
    setup_books(owner)
    shopee = _shopee(owner)
    key = "SP-ADJ"
    one = [_line(1, None, 300, [], 300, line_kind="adjustment")]
    v1 = owner.ingest_payout(_body(shopee, one, key=key))
    chosen = {"resolutions": [{"line_seq": 1, "as": "other_income"}]}
    assert owner.payout_verb(v1, "confirm", chosen).status_code == 200
    # 新版有兩筆同樣（沒有訂單編號的平台調整、差額同號）：分不出舊的選擇屬於哪一筆，不沿用
    two = [
        _line(1, None, 300, [], 300, line_kind="adjustment"),
        _line(2, None, 200, [], 200, line_kind="adjustment"),
    ]
    v2 = owner.ingest_payout(_body(shopee, two, key=key))
    assert owner.payout_verb(v2, "redo", {}).status_code == 200
    detail = owner.payout(v2)
    assert detail["statement"]["status"] == "unconfirmed"
    assert [line["resolution"] for line in detail["lines"]] == [None, None]
    assert all(line["resolution_options"] for line in detail["lines"])
