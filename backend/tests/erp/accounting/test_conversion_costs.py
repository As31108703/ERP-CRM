"""工費預設值與未分攤的工費（Task 7，藍圖 #27）：總帳記錄的本月直接人工與製造費用（科目的
`cost_class`），不含月底成本傳票與它的沖回；成本結算第 1 步的 `conversion_defaults` 用同一個值。"""

import uuid

from sqlalchemy import Engine
from sqlmodel import Session

from src.config.settings import Settings
from src.modules.erp.accounting import api
from src.modules.erp.accounting.posting import conversion
from tests.erp.accounting.helpers import AccUser, consume_all, emit_test_event, posting_logs
from tests.erp.accounting.test_cost_voucher import COST, NOV30, by_type, cost_payload

NOV = "202611"


def _setup(owner: AccUser) -> str:
    """製造業公司，11 月以手動傳票記 5141 直接人工 120,000、5151 50,000、5169 35,000。"""
    company = owner.books(industry="manufacturing")
    owner.post_voucher("2026-11-05", [("5141", 120000, 0), ("cash", 0, 120000)])
    owner.post_voucher("2026-11-10", [("5151", 50000, 0), ("cash", 0, 50000)])
    owner.post_voucher("2026-11-12", [("5169", 35000, 0), ("cash", 0, 35000)])
    return company


def _defaults(engine: Engine, company: str, yyyymm: str = NOV) -> dict[str, int] | None:
    with Session(engine) as db:
        return conversion.conversion_costs(db, company, yyyymm)


def _unallocated(engine: Engine, company: str) -> dict[str, int]:
    with Session(engine) as db:
        return conversion.unallocated(db, company, NOV)


def _post_cost(engine: Engine, settings: Settings, company: str, labor: int, overhead: int) -> int:
    """11 月的成本結算事件：工費全部完工轉出到製成品，入帳後回傳事件 id。"""
    payload = cost_payload(
        labor_minor=labor,
        overhead_minor=overhead,
        fg_receipt_by_type=by_type(finished=labor + overhead),
        fg_receipt_minor=labor + overhead,
    )
    event = emit_test_event(engine, settings, company, COST, payload, occurred_on=NOV30)
    consume_all(engine, settings)
    [log] = posting_logs(engine, event)
    assert log["status"] == "posted", log
    return event


def test_defaults_from_ledger(acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings):
    owner = acc_owner
    company = _setup(owner)
    expected = {"labor_minor": 12000000, "overhead_minor": 8500000}
    assert _defaults(prod_engine, company) == expected
    with Session(prod_engine) as db:
        assert api.conversion_costs(db, company, NOV) == expected
        # 依科目列出（元）
        labor = conversion.activity(db, company, NOV, "mfg_labor")
        assert labor == {uuid.UUID(owner.acc_account_id("5141")): 120000}
    # 成本結算第 1 步的預設值與它相同（掛鉤）
    checks = owner.ok(owner.get(f"/api/v1/costing/periods/{NOV}/checks"))
    assert checks["manufacturing"]["conversion_defaults"] == expected
    # 月底成本傳票入帳之後，預設值不變（不含成本傳票）
    event = _post_cost(prod_engine, prod_settings, company, 12000000, 8000000)
    assert _defaults(prod_engine, company) == expected
    # 重新開啟成本（鏡像沖回）之後也不變
    emit_test_event(
        prod_engine,
        prod_settings,
        company,
        "cost.period_reopened",
        {"schema": 1, "yyyymm": NOV, "reverses_event_id": event},
        occurred_on=NOV30,
        reverses_event_id=event,
    )
    consume_all(prod_engine, prod_settings)
    assert _defaults(prod_engine, company) == expected
    # 沒有發生額的月份：None
    assert _defaults(prod_engine, company, "202612") is None
    checks = owner.ok(owner.get("/api/v1/costing/periods/202612/checks"))
    assert checks["manufacturing"]["conversion_defaults"] is None


def test_unallocated(acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings):
    owner = acc_owner
    company = _setup(owner)
    assert _unallocated(prod_engine, company) == {"labor": 120000, "overhead": 85000}
    # 成本結算只分攤製造費用 80,000（人工全部分攤）
    _post_cost(prod_engine, prod_settings, company, 12000000, 8000000)
    assert _unallocated(prod_engine, company) == {"labor": 0, "overhead": 5000}
    with Session(prod_engine) as db:
        assert api.unallocated_conversion(db, company, NOV) == {"labor": 0, "overhead": 5000}


def test_reversed_manual_voucher_not_counted(acc_owner: AccUser, prod_engine: Engine):
    """被沖回的手動傳票與它的沖回同一個月：本月發生額為 0。"""
    owner = acc_owner
    owner.books(industry="manufacturing")
    voucher = owner.post_voucher("2026-11-05", [("5141", 1000, 0), ("cash", 0, 1000)])
    res = owner.post(
        f"/api/v1/accounting/vouchers/{voucher}/reverse",
        {"reason": "記錯", "voucher_date": "2026-11-06"},
        record_version=owner.voucher(voucher)["row_version"],
    )
    assert res.status_code == 200, res.text
    assert _defaults(prod_engine, owner.company_id) is None
