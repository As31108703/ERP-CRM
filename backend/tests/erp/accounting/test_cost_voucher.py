"""月底成本傳票（Task 7）：`cost.period_closed` 的 payload（分）→ 每個科目的分淨額 → 元的分錄，
尾差併入短少那一邊金額最大的一列；製造的領料、工費分攤、完工轉出；重新開啟成本時鏡像沖回。

規則的測試直接呼叫 `RULES["cost.period_closed"]`（角色以替身表示）；工費依科目發生額分攤與
重新開啟走真的資料庫與入帳讀取方。科目一律以角色或代碼指定（`acc_account_id`）。"""

import uuid
from datetime import date, datetime
from typing import Any

import pytest
from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.modules.erp.accounting.posting import cost_rules
from src.modules.erp.accounting.posting.rules import RULES, RuleInput, RuleOutput
from src.platform.events import TAIPEI
from tests.erp.accounting.helpers import (
    POSTING,
    AccUser,
    consume_all,
    emit_test_event,
    posting_logs,
)
from tests.erp.accounting.test_posting_rules import FakeRoles, _role_of

COST = "cost.period_closed"
NOV30 = date(2026, 11, 30)
TYPES = ("finished", "goods", "material", "semi")


def cost_payload(**over: Any) -> dict[str, Any]:
    """`cost.period_closed` 第 1 版的 payload，全部是 0；`over` 覆蓋最上層的鍵。"""

    def zeros() -> dict[str, int]:
        return dict.fromkeys(TYPES, 0)

    payload: dict[str, Any] = {
        "schema": 1,
        "yyyymm": "202611",
        "cogs": {"shipment": zeros(), "store_sale": zeros()},
        "sales_returns": zeros(),
        "adjustments": {
            r: zeros() for r in ("count_gain", "count_loss", "scrap", "sample", "other")
        },
        "ending_inventory": {t: {"store": 0, "warehouse": 0} for t in TYPES},
        "issue_minor": 0,
        "issue_by_type": zeros(),
        "fg_receipt_minor": 0,
        "fg_receipt_by_type": zeros(),
        "subcontract_minor": 0,
        "production_loss_minor": 0,
        "wip_opening_minor": 0,
        "wip_ending_minor": 0,
        "labor_minor": 0,
        "overhead_minor": 0,
    }
    payload.update(over)
    return payload


def by_type(**values: int) -> dict[str, int]:
    return {t: values.get(t, 0) for t in TYPES}


LABOR_ACCOUNT = uuid.uuid5(uuid.NAMESPACE_OID, "5141")
OVERHEAD_ACCOUNT = uuid.uuid5(uuid.NAMESPACE_OID, "5151")
NAMES = {LABOR_ACCOUNT: "直接人工", OVERHEAD_ACCOUNT: "間接人工"}


def run(payload: dict[str, Any], extra: dict[str, Any] | None = None) -> RuleOutput:
    inp = RuleInput(
        event_type=COST,
        payload=payload,
        occurred_on=NOV30,
        doc_kind=None,
        doc_id=None,
        doc_no=None,
        roles=FakeRoles(),  # type: ignore[arg-type]
        names={},
        extra=extra
        if extra is not None
        else {
            "labor_weights": {LABOR_ACCOUNT: 0},
            "overhead_weights": {OVERHEAD_ACCOUNT: 0},
            "account_names": NAMES,
        },
    )
    return RULES[COST](inp)


def net(out: RuleOutput) -> dict[str, int]:
    """科目（角色名稱，工費科目為 labor／overhead）→ 借減貸（元）。"""
    found: dict[str, int] = {}
    for line in out.lines:
        if line.account_id == LABOR_ACCOUNT:
            key = "labor"
        elif line.account_id == OVERHEAD_ACCOUNT:
            key = "overhead"
        else:
            key = _role_of(line.account_id)
        found[key] = found.get(key, 0) + line.debit - line.credit
    return found


def balanced(out: RuleOutput) -> bool:
    return sum(line.debit for line in out.lines) == sum(line.credit for line in out.lines)


# --- 規則（純函式） -------------------------------------------------------------------------


def test_retail_month_rounding():
    payload = cost_payload(
        cogs={"shipment": by_type(goods=1050, material=1050), "store_sale": by_type()}
    )
    out = run(payload)
    assert net(out) == {"cogs": 22, "inventory_goods": -11, "inventory_material": -11}
    assert balanced(out)
    assert out.voucher_date == NOV30
    # 沒有製造時不接製造的句子
    assert out.summary == (
        "11 月成本結算：本月賣出商品的成本是 21 元，從存貨轉成銷貨成本"
        "；四捨五入尾差 1 元已併入銷貨成本"
    )


def test_to_dollar_lines_shapes():
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    # 沒有尾差
    lines, tail, target = cost_rules.to_dollar_lines({a: 1000, b: -1000})
    assert [(x.account_id, x.debit, x.credit) for x in lines] == [(a, 10, 0), (b, 0, 10)]
    assert (tail, target) == (0, None)
    # 貸方兩列都捨去成 0：尾差加到分較大的那一個科目，仍然出列
    lines, tail, target = cost_rules.to_dollar_lines({a: 60, b: -30, c: -30})
    assert [(x.account_id, x.debit, x.credit) for x in lines] == [(a, 1, 0), (b, 0, 1)]
    assert (tail, target) == (1, b)
    # 金額 0 的科目不出列
    lines, _tail, _target = cost_rules.to_dollar_lines({a: 0, b: 40, c: -40})
    assert lines == []
    with pytest.raises(ValueError):
        cost_rules.to_dollar_lines({a: 1})


def test_two_level_manufacturing_payload():
    """子專案 2 B Task 8 的 11 月數字（`test_costing_mfg.test_two_level_month_by_month`）。"""
    payload = cost_payload(
        issue_minor=234000,
        issue_by_type=by_type(material=120000, semi=114000),
        labor_minor=80000,
        overhead_minor=40000,
        fg_receipt_minor=316000,
        fg_receipt_by_type=by_type(semi=190000, finished=126000),
        wip_ending_minor=38000,
    )
    out = run(payload)
    assert net(out) == {
        "wip": 380,
        "inventory_semi": 760,
        "inventory_finished": 1260,
        "inventory_material": -1200,
        "labor": -800,
        "overhead": -400,
    }
    assert balanced(out)
    # 摘要只列有金額的部分（沒有銷貨成本時不說「成本是 0 元」）
    assert out.summary == (
        "11 月成本結算：在製品投入材料 2,340 元、人工 800 元、製造費用 400 元，完工轉出 3,160 元"
    )


OVERHEAD_B = uuid.uuid5(uuid.NAMESPACE_OID, "5152")
OVERHEAD_C = uuid.uuid5(uuid.NAMESPACE_OID, "5169")


def test_conversion_rounding_stays_in_class():
    """（審查 M1）製造費用 10,000 元分到三個發生額相同的科目、同月原料領料 5,000 元：
    製造費用各列合計恰好 10,000，尾差不會併到原料存貨。"""
    payload = cost_payload(issue_by_type=by_type(material=500000), overhead_minor=1000000)
    out = run(
        payload,
        extra={
            "labor_weights": {LABOR_ACCOUNT: 0},
            "overhead_weights": {OVERHEAD_ACCOUNT: 7, OVERHEAD_B: 7, OVERHEAD_C: 7},
            "account_names": NAMES,
        },
    )
    rows = {line.account_id: line.debit - line.credit for line in out.lines}
    assert rows[OVERHEAD_ACCOUNT] == -3334
    assert rows[OVERHEAD_B] == rows[OVERHEAD_C] == -3333
    roles = FakeRoles()
    assert rows[roles.get("inventory_material")] == -5000
    assert rows[roles.get("wip")] == 15000
    assert balanced(out) and "尾差" not in out.summary


def test_largest_remainder():
    assert cost_rules.largest_remainder(10000, [1, 1, 1]) == [3334, 3333, 3333]
    assert cost_rules.largest_remainder(80000, [50000, 35000]) == [47059, 32941]
    # 餘數最大的先拿：1/6、2/6、3/6 的 10 → 1.67、3.33、5 → 2、3、5
    assert cost_rules.largest_remainder(10, [1, 2, 3]) == [2, 3, 5]
    assert cost_rules.largest_remainder(7, [0, 0]) == [7, 0]
    assert cost_rules.largest_remainder(-10, [1, 1, 1]) == [-4, -3, -3]
    assert cost_rules.largest_remainder(5, []) == []


def test_tail_not_merged_into_conversion_lines():
    """一般的尾差（例如出貨成本的分）只併到工費以外的列，工費科目維持整數元。"""
    payload = cost_payload(
        cogs={"shipment": by_type(goods=1050, material=1050), "store_sale": by_type()},
        overhead_minor=900000,
        fg_receipt_by_type=by_type(finished=900000),
    )
    out = run(payload)
    # 尾差併入工費以外金額最大的借方列（製成品存貨 9,000），製造費用仍是 9,000
    assert net(out)["overhead"] == -9000
    assert balanced(out) and "四捨五入尾差 1 元已併入製成品存貨" in out.summary


def test_partial_without_conversion_accounts_lists_missing():
    """（審查 M3）手動完成時沒有工費科目：那一組分錄不帶入，摘要寫出請補上的分錄。"""
    payload = cost_payload(
        issue_by_type=by_type(material=500000),
        labor_minor=80000,
        fg_receipt_by_type=by_type(finished=500000),
    )
    out = run(payload, extra={"partial": True, "labor_weights": {}, "overhead_weights": {}})
    assert net(out) == {"inventory_finished": 5000, "inventory_material": -5000}
    assert out.summary.endswith(
        "（系統找不到可以記帳的工費科目、請補上的分錄：借在製品、貸『直接人工』800 元）"
    )


def test_adjustment_only_summary():
    """（審查 M6）只有盤點調整的月份：摘要說盤點與調整，不說銷貨成本。"""
    adjustments = {r: by_type() for r in ("count_gain", "scrap", "sample", "other")}
    adjustments["count_loss"] = by_type(goods=1200)
    out = run(cost_payload(adjustments=adjustments))
    assert out.summary == "11 月成本結算：盤點與調整使存貨減少 12 元"


def test_adjustments_directions():
    adjustments = {
        "count_gain": by_type(goods=300),
        "count_loss": by_type(goods=500),
        "scrap": by_type(),
        "sample": by_type(),
        "other": by_type(goods=-200),
    }
    out = run(cost_payload(adjustments=adjustments))
    assert net(out) == {"inventory_gain_loss": 4, "inventory_goods": -4}
    # 盤盈、報廢、樣品、其他（正數）各自的方向
    adjustments = {
        "count_gain": by_type(material=1000),
        "count_loss": by_type(),
        "scrap": by_type(finished=300),
        "sample": by_type(goods=200),
        "other": by_type(semi=700),
    }
    out = run(cost_payload(adjustments=adjustments))
    assert net(out) == {
        "inventory_material": 10,
        "inventory_gain_loss": -10 + 3 + 2 - 7,
        "inventory_finished": -3,
        "inventory_goods": -2,
        "inventory_semi": 7,
    }
    assert balanced(out)


def test_returns_subcontract_and_negative_loss():
    """銷貨退回借存貨、貸銷貨成本；委外加工費借在製品、貸委外加工；生產損失為負數時
    （在製品轉負改記生產損失）借在製品、貸生產損失。"""
    payload = cost_payload(
        cogs={"shipment": by_type(goods=5000), "store_sale": by_type(goods=1000)},
        sales_returns=by_type(goods=2000),
        subcontract_minor=30000,
        fg_receipt_by_type=by_type(finished=31000),
        production_loss_minor=-1000,
    )
    out = run(payload)
    assert net(out) == {
        "cogs": 40,
        "inventory_goods": -40,
        "subcontract_wip": -300,
        "inventory_finished": 310,
        "production_loss": -10,
    }
    assert balanced(out)
    assert "委外加工 300 元" in out.summary and "生產損失 -10 元" in out.summary


def test_zero_month_has_no_lines_and_bad_payload_is_incomplete():
    assert run(cost_payload()).lines == []
    from src.core.problem import Problem

    with pytest.raises(Problem) as exc:
        run(cost_payload(labor_minor="800"))
    assert exc.value.code == "event_incomplete"
    with pytest.raises(Problem) as exc:
        run(cost_payload(issue_by_type={"service": 100}))
    assert exc.value.code == "event_incomplete"
    # 有人工但沒有直接人工類的科目
    with pytest.raises(Problem) as exc:
        run(
            cost_payload(labor_minor=100, fg_receipt_by_type=by_type(finished=100)),
            extra={"labor_weights": {}, "overhead_weights": {}},
        )
    assert (exc.value.code, exc.value.detail) == (
        cost_rules.COST_CLASS_MISSING,
        {"cost_class": "mfg_labor"},
    )


# --- 資料庫與入帳讀取方 ---------------------------------------------------------------------


def _rows(engine: Engine, sql: str, **params: object) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def _cost_vouchers(engine: Engine, company: str) -> list[dict[str, Any]]:
    return _rows(
        engine,
        "SELECT * FROM acc_voucher WHERE company_id = :c AND source_event_type = :t ORDER BY seq",
        c=company,
        t=COST,
    )


def _lines(owner: AccUser, voucher_id: object) -> dict[str, tuple[int, int]]:
    """科目代碼 → （借, 貸）。"""
    doc = owner.voucher(str(voucher_id))
    return {line["account"]["code"]: (line["debit"], line["credit"]) for line in doc["lines"]}


def test_overhead_split_by_account_activity(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    owner = acc_owner
    company = owner.books(industry="manufacturing")
    owner.post_voucher("2026-11-10", [("5151", 50000, 0), ("cash", 0, 50000)])
    owner.post_voucher("2026-11-12", [("5169", 35000, 0), ("cash", 0, 35000)])
    payload = cost_payload(overhead_minor=8000000)
    event = emit_test_event(prod_engine, prod_settings, company, COST, payload, occurred_on=NOV30)
    consume_all(prod_engine, prod_settings)
    [log] = posting_logs(prod_engine, event)
    assert log["status"] == "posted", log
    [voucher] = _cost_vouchers(prod_engine, company)
    assert (voucher["voucher_date"], voucher["period"], voucher["kind"]) == (
        NOV30,
        "202611",
        "auto",
    )
    wip = owner.role_account("wip")["code"]
    assert _lines(owner, voucher["id"]) == {
        wip: (80000, 0),
        "5151": (0, 47059),
        "5169": (0, 32941),
    }


def test_conversion_falls_back_to_lowest_code(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    """本月沒有直接人工的發生額：整筆記在代碼最小的直接人工科目。"""
    owner = acc_owner
    company = owner.books(industry="manufacturing")
    payload = cost_payload(labor_minor=10000, fg_receipt_by_type=by_type(finished=10000))
    emit_test_event(prod_engine, prod_settings, company, COST, payload, occurred_on=NOV30)
    consume_all(prod_engine, prod_settings)
    [voucher] = _cost_vouchers(prod_engine, company)
    lowest = _rows(
        prod_engine,
        "SELECT code FROM acc_account WHERE company_id = :c AND cost_class = 'mfg_labor'"
        " AND postable AND archived_at IS NULL ORDER BY code LIMIT 1",
        c=company,
    )[0]["code"]
    finished = owner.role_account("inventory_finished")["code"]
    assert _lines(owner, voucher["id"]) == {finished: (100, 0), lowest: (0, 100)}


def _this_month() -> tuple[str, str]:
    today = datetime.now(TAIPEI).date()
    return today.replace(day=1).isoformat(), today.strftime("%Y%m")


def test_reopen_reverses_cost_voucher(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    """以成本結算的 HTTP 結算本月（成本結算只能結到今天所在的月份，所以用本月而不是固定的
    11 月）→ 入帳；重新開啟 → 鏡像沖回、同一個期間；重新結算 → 再入帳一張。"""
    owner = acc_owner
    first, yyyymm = _this_month()
    company = owner.books(opening=first)
    supplier = owner.supplier("茶葉行")
    item = owner.item("茉莉綠茶", sale_price_minor=2000)
    customer = owner.create_customer("客戶甲")
    owner.receive(supplier, item, "10", 1050)
    owner.ship(owner.confirmed_order(customer, [{"item_id": item, "qty": "4"}]))
    assert owner.close_month(yyyymm).status_code == 200
    consume_all(prod_engine, prod_settings)
    [voucher] = _cost_vouchers(prod_engine, company)
    goods = owner.role_account("inventory_goods")["code"]
    cogs = owner.role_account("cogs")["code"]
    # 4 × 10.50 = 42.00
    assert _lines(owner, voucher["id"]) == {cogs: (42, 0), goods: (0, 42)}
    assert voucher["period"] == yyyymm
    assert voucher["summary"].startswith(
        f"{int(yyyymm[4:])} 月成本結算：本月賣出商品的成本是 42 元"
    )

    res = owner.reopen_month(yyyymm)
    assert res.status_code == 200, res.text
    consume_all(prod_engine, prod_settings)
    vouchers = _cost_vouchers(prod_engine, company)
    assert len(vouchers) == 2
    mirror = vouchers[1]
    assert mirror["reverses_voucher_id"] == voucher["id"]
    assert (mirror["period"], mirror["voucher_date"]) == (
        voucher["period"],
        voucher["voucher_date"],
    )
    assert f"重新開啟 {int(yyyymm[4:])} 月成本結算" in mirror["summary"]

    assert owner.close_month(yyyymm).status_code == 200
    consume_all(prod_engine, prod_settings)
    vouchers = _cost_vouchers(prod_engine, company)
    assert len(vouchers) == 3
    again = vouchers[2]
    assert again["reverses_voucher_id"] is None and again["source_id"] != voucher["source_id"]
    assert _lines(owner, again["id"]) == {cogs: (42, 0), goods: (0, 42)}
    net = _rows(
        prod_engine,
        "SELECT COALESCE(SUM(l.debit - l.credit), 0) AS net FROM acc_voucher_line l"
        " JOIN acc_voucher v ON v.company_id = l.company_id AND v.id = l.voucher_id"
        " WHERE v.company_id = :c AND v.source_event_type = :t AND l.account_id = :a"
        " AND v.status = 'posted'",
        c=company,
        t=COST,
        a=owner.acc_account_id("cogs"),
    )[0]["net"]
    assert net == 42


def test_cost_class_missing_pending_actions(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    """（審查 M2、M3）沒有可入帳的直接人工科目 → 入帳待處理 `cost_class_missing`，動作是前往科目表、
    重新入帳、手動完成；手動完成的草稿不含人工那一組分錄；補回科目後重新入帳成功。"""
    owner = acc_owner
    company = owner.books(industry="manufacturing")
    labor_ids = [
        r["id"]
        for r in _rows(
            prod_engine,
            "SELECT id FROM acc_account WHERE company_id = :c AND cost_class = 'mfg_labor'",
            c=company,
        )
    ]
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE acc_account SET cost_class = NULL WHERE company_id = :c AND id = ANY(:i)"),
            {"c": company, "i": labor_ids},
        )
    payload = cost_payload(labor_minor=80000, fg_receipt_by_type=by_type(finished=80000))
    event = emit_test_event(prod_engine, prod_settings, company, COST, payload, occurred_on=NOV30)
    consume_all(prod_engine, prod_settings)
    [item] = owner.posting_pending()
    assert (item["event_id"], item["code"]) == (event, "cost_class_missing")
    assert "直接人工" in item["message"]
    assert [(a["verb"], a.get("to")) for a in item["actions"]] == [
        ("chart", "/erp/accounting/accounts"),
        ("retry", None),
        ("complete_manually", None),
    ]
    # 手動完成：人工那一組不帶入（只剩完工入庫），摘要請使用者補上
    res = owner.post(f"{POSTING}/complete-manually", {"event_id": event})
    assert res.status_code == 200, res.text
    draft = owner.voucher(res.json()["result"])
    assert draft["status"] == "draft"
    assert "請補上的分錄：借在製品、貸『直接人工』800 元" in draft["summary"]
    # 補回科目的工費類別後重新入帳：成功、只有一張傳票
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE acc_account SET cost_class = 'mfg_labor' WHERE company_id = :c"
                " AND id = ANY(:i)"
            ),
            {"c": company, "i": labor_ids},
        )
    res = owner.post(f"{POSTING}/retry", {"event_id": event, "post_to": "original"})
    assert res.status_code == 200, res.text
    [log] = posting_logs(prod_engine, event)
    assert log["status"] == "posted"
    assert owner.posting_pending() == []
