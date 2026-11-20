"""單據共同元件：單號、數量、金額分攤與合計、單據日期檢查、開帳日設定。"""

from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem
from src.modules.erp import date_guard
from src.modules.erp.common.pricing import (
    LineAmountIn,
    allocate,
    compute_totals,
    line_cents,
    net_cents_by_line,
)
from src.modules.erp.common.qty import format_qty, parse_qty
from src.modules.erp.common.sequence import next_code, next_doc_no
from tests.erp.helpers import ERP_SETTINGS, ErpUser, erp_ctx
from tests.prod_helpers import TAX_IDS, error


def test_doc_no_sequence(
    erp_app: TestClient, prod_engine: Engine, owner: ErpUser, prod_settings: Settings
):
    first = owner.ready()
    other_user = ErpUser(erp_app.app, prod_engine, "other@example.com")
    second = other_user.ready(tax_id=TAX_IDS[1])
    with erp_ctx(prod_engine, prod_settings, first) as ctx:
        assert next_doc_no(ctx, "SO", date(2026, 11, 5)) == "SO-202611-0001"
        assert next_doc_no(ctx, "SO", date(2026, 11, 30)) == "SO-202611-0002"
        assert next_doc_no(ctx, "SO", date(2026, 12, 1)) == "SO-202612-0001"
        assert next_doc_no(ctx, "PO", date(2026, 11, 5)) == "PO-202611-0001"
        assert next_code(ctx, "P") == "P000001"
        assert next_code(ctx, "P") == "P000002"
    with erp_ctx(prod_engine, prod_settings, second) as ctx:
        assert next_doc_no(ctx, "SO", date(2026, 11, 5)) == "SO-202611-0001"
    # 取得的號碼不回收：回滾的交易用掉的號碼不會再發
    with erp_ctx(prod_engine, prod_settings, first, commit=False) as ctx:
        assert next_doc_no(ctx, "SO", date(2026, 11, 5)) == "SO-202611-0003"
    with erp_ctx(prod_engine, prod_settings, first) as ctx:
        assert next_doc_no(ctx, "SO", date(2026, 11, 5)) == "SO-202611-0003"


def test_parse_qty():
    assert parse_qty("1.5", allow_fraction=True) == Decimal("1.5")
    assert parse_qty(3, allow_fraction=False) == Decimal(3)
    assert parse_qty(Decimal("2.0000"), allow_fraction=False) == Decimal(2)
    assert parse_qty("0", allow_fraction=False, allow_zero=True) == Decimal(0)
    assert parse_qty("-2", allow_fraction=False, allow_negative=True) == Decimal(-2)
    with pytest.raises(Problem) as exc:
        parse_qty("1.5", allow_fraction=False)
    assert (exc.value.status, exc.value.code) == (422, "quantity_fraction")
    for bad in ("1.00001", 1.5, True, "abc", "-1", "0", "NaN", "1e3", "", None):
        with pytest.raises(Problem) as exc:
            parse_qty(bad, allow_fraction=True)
        assert (exc.value.status, exc.value.code) == (422, "quantity_invalid"), bad
    assert format_qty(Decimal("12.5000")) == "12.5"
    assert format_qty(Decimal("100.0000")) == "100"
    assert format_qty(Decimal("0.0001")) == "0.0001"


def test_allocate_and_totals():
    assert allocate(100, [1, 1, 1]) == [34, 33, 33]
    assert allocate(10, [300, 100]) == [8, 2]
    assert allocate(10, [100, 300]) == [2, 8]
    assert allocate(0, [1, 2]) == [0, 0]
    assert allocate(5, [0, 0]) == [5, 0]
    assert allocate(5, []) == []

    inclusive = compute_totals(
        [LineAmountIn(10500, Decimal(1), "taxable")], price_includes_tax=True
    )
    assert (inclusive.net, inclusive.tax, inclusive.total) == (100, 5, 105)

    lines = [
        LineAmountIn(50000, Decimal(2), "taxable"),
        LineAmountIn(25000, Decimal(2), "zero_rated"),
    ]
    plain = compute_totals(lines, price_includes_tax=False)
    assert (plain.net, plain.tax, plain.total) == (1500, 50, 1550)
    assert plain.groups == {"taxable": (1000, 50, 1050), "zero_rated": (500, 0, 500)}

    discounted = compute_totals(lines, price_includes_tax=False, order_discount=10)
    assert discounted.line_cents == [99333, 49667]
    assert (discounted.net, discounted.tax, discounted.total) == (1490, 50, 1540)
    by_line = net_cents_by_line(discounted, lines)
    assert sum(by_line) == discounted.net * 100

    # 明細折扣百分比與折扣後單價
    assert compute_totals(
        [LineAmountIn(1000, Decimal("3"), "exempt", discount_pct=Decimal("10"))],
        price_includes_tax=False,
    ).line_cents == [2700]
    assert compute_totals(
        [LineAmountIn(1000, Decimal("3"), "exempt", discounted_unit_price_minor=850)],
        price_includes_tax=False,
    ).line_cents == [2550]


def test_inclusive_discount_by_net_ratio():
    """含稅單據混合稅別時，整張折扣依未稅金額比例分攤（§5.2）。"""
    lines = [
        LineAmountIn(10500, Decimal(1), "taxable"),  # 未稅 100 元
        LineAmountIn(10000, Decimal(1), "exempt"),  # 未稅 100 元
    ]
    totals = compute_totals(lines, price_includes_tax=True, order_discount=20)
    # 未稅比例 1:1，各分攤 10 元
    assert totals.line_cents == [9500, 9000]
    assert sum(net_cents_by_line(totals, lines)) == totals.net * 100


def _set_opening(engine: Engine, company_id: str, opening: date) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE erp_company_setting SET opening_date = :d WHERE company_id = :c"),
            {"d": opening, "c": company_id},
        )


def test_date_guard_before_opening(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings, monkeypatch: pytest.MonkeyPatch
):
    company = owner.ready()
    _set_opening(prod_engine, company, date(2026, 11, 1))
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        with pytest.raises(Problem) as exc:
            date_guard.check(ctx, date(2026, 10, 31), "x")
        assert (exc.value.status, exc.value.code) == (409, "before_opening")
        assert exc.value.message == (
            "開帳日是 2026/11/01，這張單據的日期 2026/10/31 在開帳日之前。開帳前的交易請留在舊系統"
        )
        date_guard.check(ctx, date(2026, 11, 1), "x")

        monkeypatch.setattr(date_guard, "_CHECKS", dict(date_guard._CHECKS))

        def late(_ctx, doc_date: date, kind: str) -> Problem | None:
            if doc_date < date(2027, 1, 1):
                return Problem(409, "test_late", f"{kind} 太早")
            return None

        date_guard.register("test_late", late)
        # 依序執行，回傳第一個不通過的原因
        with pytest.raises(Problem) as exc:
            date_guard.check(ctx, date(2026, 10, 31), "x")
        assert exc.value.code == "before_opening"
        with pytest.raises(Problem) as exc:
            date_guard.check(ctx, date(2026, 11, 1), "x")
        assert (exc.value.code, exc.value.message) == ("test_late", "x 太早")
        date_guard.check(ctx, date(2027, 1, 1), "x")

        # only：只執行指定名稱的檢查；指定了但尚未登記的名稱不執行
        date_guard.check(ctx, date(2026, 11, 1), "x", only=frozenset({date_guard.OPENING_DATE}))
        # 已知但尚未登記的名稱（子專案 3 未啟用時的 gl_locked）略過；不認得的名稱是程式錯誤
        date_guard.check(ctx, date(2026, 11, 1), "x", only=frozenset({date_guard.GL_LOCKED}))
        with pytest.raises(ValueError, match="test_late_missing"):
            date_guard.check(ctx, date(2026, 11, 1), "x", only=frozenset({"test_late_missing"}))
        with pytest.raises(Problem) as exc:
            date_guard.check(
                ctx, date(2026, 10, 31), "x", only=frozenset({"test_late", date_guard.GL_LOCKED})
            )
        assert exc.value.code == "test_late"
        # 空集合不執行任何檢查；內建檢查的名稱固定
        date_guard.check(ctx, date(2026, 10, 31), "x", only=frozenset())
        assert list(date_guard._CHECKS)[0] == "opening_date"


def _month_start(d: date) -> date:
    return d.replace(day=1)


def test_opening_date_setting(owner: ErpUser):
    owner.ready()
    today = clock.utcnow().astimezone(clock.TAIPEI).date()
    first = _month_start(today)
    current = owner.settings()
    assert current == {
        "opening_date": first.isoformat(),
        "row_version": 1,
        "opening_date_locked": False,
    }
    mid = first.replace(day=15).isoformat()
    res = owner.patch(ERP_SETTINGS, {"opening_date": mid}, record_version=1)
    assert error(res) == (422, "opening_date_invalid")
    for bad in ("2026-13-01", "20261201", 20261201, None):
        res = owner.patch(ERP_SETTINGS, {"opening_date": bad}, record_version=1)
        assert error(res) == (422, "opening_date_invalid"), bad
    # 沒有帶紀錄版本 428；版本不符 409
    next_month = (
        date(first.year + 1, 1, 1) if first.month == 12 else first.replace(month=first.month + 1)
    )
    res = owner.patch(ERP_SETTINGS, {"opening_date": next_month.isoformat()})
    assert error(res) == (428, "record_version_required")
    res = owner.patch(ERP_SETTINGS, {"opening_date": next_month.isoformat()}, record_version=7)
    assert error(res) == (409, "record_stale")
    res = owner.patch(ERP_SETTINGS, {"opening_date": next_month.isoformat()}, record_version=1)
    assert res.status_code == 200, res.text
    assert owner.settings() == {
        "opening_date": next_month.isoformat(),
        "row_version": 2,
        "opening_date_locked": False,
    }
    items = owner.ok(owner.get("/api/v1/company/audit?event=erp_setting.update"))["items"]
    assert len(items) == 1
    assert items[0]["event_label"] == "修改開帳日"
    assert items[0]["changes"] == {
        "opening_date": {"from": first.isoformat(), "to": next_month.isoformat()}
    }


def test_opening_date_permissions(erp_app: TestClient, prod_engine: Engine, owner: ErpUser):
    """讀取需要 company:read（所有角色），修改需要 company:manage（owner）。"""
    owner.ready()
    company = owner.company_id
    member = ErpUser(erp_app.app, prod_engine, "sales@example.com")
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO membership (company_id, account_id, status, joined_at) "
                "VALUES (:c, :a, 'active', now())"
            ),
            {"c": company, "a": member.account_id},
        )
        conn.execute(
            text(
                "INSERT INTO membership_role (company_id, account_id, role) "
                "VALUES (:c, :a, 'sales')"
            ),
            {"c": company, "a": member.account_id},
        )
    member.company_id = company
    assert member.settings()["row_version"] == 1
    res = member.patch(ERP_SETTINGS, {"opening_date": "2027-01-01"}, record_version=1)
    assert error(res) == (403, "permission_denied")


def test_erp_routes_absent_in_simulation(client: TestClient):
    """正式版路由只在正式模式掛上；模擬模式與路由不存在相同。"""
    assert client.get(ERP_SETTINGS).status_code == 404


def test_discount_invalid():
    """折扣在一個地方檢查：整張折扣不能是負數或超過明細合計，折扣百分比 0–100，
    折扣後單價不能是負數；不合法時 422 discount_invalid。"""
    lines = [LineAmountIn(10000, Decimal(1), "taxable")]  # 100 元
    assert compute_totals(lines, price_includes_tax=True, order_discount=100).total == 0
    bad_cases = [
        (lines, -1),
        (lines, 101),
        ([LineAmountIn(10000, Decimal(1), "taxable", discount_pct=Decimal("-1"))], 0),
        ([LineAmountIn(10000, Decimal(1), "taxable", discount_pct=Decimal("100.01"))], 0),
        ([LineAmountIn(10000, Decimal(1), "taxable", discounted_unit_price_minor=-1)], 0),
    ]
    for case_lines, order_discount in bad_cases:
        with pytest.raises(Problem) as exc:
            compute_totals(case_lines, price_includes_tax=False, order_discount=order_discount)
        assert (exc.value.status, exc.value.code) == (422, "discount_invalid")
    with pytest.raises(Problem) as exc:
        line_cents(LineAmountIn(10000, Decimal(1), "taxable", discount_pct=Decimal("101")))
    assert exc.value.code == "discount_invalid"
    # 邊界值可以
    assert line_cents(LineAmountIn(10000, Decimal(1), "taxable", discount_pct=Decimal(0))) == 10000
    assert line_cents(LineAmountIn(10000, Decimal(1), "taxable", discount_pct=Decimal(100))) == 0
    assert (
        line_cents(LineAmountIn(10000, Decimal(1), "taxable", discounted_unit_price_minor=0)) == 0
    )


def test_totals_tax_rate_parameter():
    lines = [LineAmountIn(100000, Decimal(1), "taxable")]
    plain = compute_totals(lines, price_includes_tax=False, rate=Decimal("0.10"))
    assert (plain.net, plain.tax, plain.total) == (1000, 100, 1100)
    inclusive = compute_totals(
        [LineAmountIn(110000, Decimal(1), "taxable"), LineAmountIn(100000, Decimal(1), "exempt")],
        price_includes_tax=True,
        order_discount=200,
        rate=Decimal("0.10"),
    )
    # 未稅比例 1000:1000，整張折扣各分攤 100 元
    assert inclusive.line_cents == [100000, 90000]
    assert inclusive.groups["taxable"] == (909, 91, 1000)


def test_adjustment_lines_skip_order_discount_and_line_discount():
    """調整列不分攤整張折扣；明細折扣金額只從那一列扣除。"""
    lines = [
        LineAmountIn(60000, Decimal(1), "taxable", discount_minor=10000),
        LineAmountIn(40000, Decimal(1), "taxable"),
        LineAmountIn(-10000, Decimal(1), "taxable", adjustment=True),
    ]
    totals = compute_totals(lines, price_includes_tax=True, order_discount=90)
    assert totals.line_cents[2] == -10000
    assert (50000 - totals.line_cents[0]) + (40000 - totals.line_cents[1]) == 9000
    assert totals.total == 1000 - 100 - 90 - 100
