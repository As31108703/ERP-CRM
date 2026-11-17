"""營業稅期（Task 18）：401 計算、銷項資料來源掛鉤、帳與發票的差異、準備完成與月份重開。"""

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.modules.erp.accounting.vat import compute as vat_compute
from src.modules.erp.accounting.vat import output_sources
from src.modules.erp.accounting.vat.differences import differences
from src.modules.erp.accounting.vat.output_sources import Page, VatPeriodSummary
from tests.erp.accounting.closing_helpers import (
    DEC,
    NOV,
    NOW,
    drop_module,
    lock,
    reopen,
    setup_books,
)
from tests.erp.accounting.helpers import (
    ACC,
    ACC_SETTINGS,
    INPUT_DOCS,
    AccUser,
    consume_all,
    emit_test_event,
)
from tests.erp.helpers import CHANNELS, RECEIPTS
from tests.prod_helpers import error

SELLER = "12345675"
VAT = f"{ACC}/vat-periods"
NO_SOURCE = "電子發票模組未啟用，銷項發票資料請由記帳士在申報系統填列"
MIXED = (
    "你的公司本期有免稅銷售，需要依兼營營業人規定計算不得扣抵比例，第一版請由記帳士在申報系統計算"
)
STEP_KEYS = ["months", "output", "input", "differences", "compute", "files", "filing"]


def summary(**kw: Any) -> VatPeriodSummary:
    base = output_sources.empty_summary()
    for key, value in kw.items():
        setattr(base, key, value)
    return base


class FakeSource:
    """測試替身：記錄每次呼叫的參數。"""

    def __init__(self, data: VatPeriodSummary, pages: list[Page] | None = None) -> None:
        self.data = data
        self.pages = pages or [Page([], None)]
        self.calls: list[tuple[Any, ...]] = []

    def period_summary(self, *args: Any) -> VatPeriodSummary:
        self.calls.append(("summary", *args))
        return self.data

    def period_details(self, *args: Any) -> Page:
        self.calls.append(("details", *args))
        cursor = args[3]
        return self.pages[int(cursor) if cursor else 0]


@pytest.fixture(autouse=True)
def _no_source() -> Iterator[None]:
    output_sources.clear()
    yield
    output_sources.clear()


def _doc(owner: AccUser, no: str, net: int, tax: int, **kw: Any) -> str:
    body = {
        "doc_no": no,
        "seller_tax_id": SELLER,
        "doc_date": "2026-11-10",
        "invoice_format": "e_invoice",
        "net": net,
        "tax": tax,
        **kw,
    }
    return owner.create_doc(INPUT_DOCS, body)


def _compute(engine: Engine, company: str, period: str = "11512", **kw: Any):
    with Session(engine) as db:
        return vat_compute.compute(db, uuid.UUID(company), period, **kw)


HAND = summary(
    einvoice_taxable_net=1_000_000,
    einvoice_taxable_tax=50_000,
    zero_rated_non_customs=200_000,
    returns={"taxable": {"net": 20_000, "tax": 1_000}},
)


def test_hand_computed_example(acc_owner: AccUser, prod_engine: Engine):
    company = acc_owner.books()
    output_sources.register(FakeSource(HAND))
    first = _doc(acc_owner, "AB00000001", 600_000, 30_000)
    _doc(acc_owner, "AB00000002", 100_000, 5_000, deduction_code="2")
    body = {
        "doc_no": "RT-0001",
        "doc_date": "2026-11-20",
        "original_doc_id": first,
        "net": 10_000,
        "tax": 500,
    }
    acc_owner.create_doc(INPUT_DOCS, body)
    result = _compute(prod_engine, company, carry_forward_in=3_000)
    assert result.source_registered is True
    assert result.output["total_tax"] == 49_000
    assert result.input["deductible_tax"] == 34_500
    assert result.input["purchases_and_expenses"] == {"net": 600_000, "tax": 30_000}
    assert result.input["fixed_assets"] == {"net": 100_000, "tax": 5_000}
    assert result.input["returns"] == {"net": 10_000, "tax": 500}
    assert result.input["by_category"]["einvoice"]["purchases_and_expenses"] == {
        "net": 600_000,
        "tax": 30_000,
    }
    assert result.input["by_category"]["returns"]["purchases_and_expenses"] == {
        "net": 10_000,
        "tax": 500,
    }
    assert (result.carry_forward_in, result.payable, result.refundable) == (3_000, 11_500, 0)
    assert result.carry_forward_out == 0
    rows = {r["key"]: r for r in result.output["rows"]}
    assert (rows["einvoice"]["net"], rows["einvoice"]["tax"]) == (1_000_000, 50_000)
    assert (rows["taxable_total"]["net"], rows["taxable_total"]["tax"]) == (980_000, 49_000)
    assert rows["zero_rated_non_customs"]["net"] == 200_000
    assert rows["sales_total"]["net"] == 1_180_000
    assert result.mixed_exempt is False
    assert result.notices == []
    # 快照可以存進 result_json 再讀回
    assert vat_compute.from_json(result.to_json()) == result


def test_refund_case(acc_owner: AccUser, prod_engine: Engine):
    company = acc_owner.books()
    output_sources.register(FakeSource(HAND))
    _doc(acc_owner, "AB00000001", 1_200_000, 60_000)
    result = _compute(prod_engine, company, carry_forward_in=3_000)
    assert (result.output["total_tax"], result.input["deductible_tax"]) == (49_000, 60_000)
    # 112 = 14,000；113 = 零稅率 200,000 × 5% = 10,000；114 = min(112, 113)；115 = 112 − 114
    # （Task 19 修正波次 1：申報留抵不再全數累積留抵）
    assert (result.payable, result.refundable) == (0, 14_000)
    assert (result.refund_limit, result.refund, result.carry_forward_out) == (10_000, 10_000, 4_000)


def test_no_source_registered(acc_owner: AccUser, prod_engine: Engine):
    company = acc_owner.books()
    _doc(acc_owner, "AB00000001", 1_000, 50)
    result = _compute(prod_engine, company)
    assert result.source_registered is False
    assert NO_SOURCE in result.notices
    assert all(r["net"] == 0 and r["tax"] == 0 for r in result.output["rows"])
    # 其他步驟照常：進項照算
    assert result.input["deductible_tax"] == 50
    assert (result.payable, result.refundable) == (0, 50)
    data = acc_owner.ok(acc_owner.get(f"{VAT}/11512"))
    assert [s["key"] for s in data["steps"]] == STEP_KEYS
    assert all(s["status_label"] for s in data["steps"])
    assert {"step": "output", "text": NO_SOURCE} in data["notices"]
    assert data["result"] == {"source_registered": False, "mixed_exempt": False}
    assert data["tables"]["compute"]["rows"][1]["cells"]["amount"] == 50
    assert data["files"] == []


def test_mixed_exempt_notice(acc_owner: AccUser, prod_engine: Engine):
    company = acc_owner.books()
    output_sources.register(FakeSource(summary(exempt=100_000)))
    _doc(acc_owner, "AB00000001", 10_000, 500)
    result = _compute(prod_engine, company)
    assert result.mixed_exempt is True
    assert MIXED in result.notices
    data = acc_owner.ok(acc_owner.get(f"{VAT}/11512"))
    assert {"step": "compute", "text": MIXED} in data["notices"]
    assert data["result"]["mixed_exempt"] is True
    # 免稅銷售但沒有進項稅額：不是兼營問題
    with Session(prod_engine) as db:
        db.execute(text("UPDATE acc_input_doc SET tax = 0"))
        db.commit()
    assert _compute(prod_engine, company).mixed_exempt is False


def test_source_called_with_db_first(acc_owner: AccUser, prod_engine: Engine):
    company = acc_owner.books()
    detail = output_sources.VatDetailRow(
        invoice_kind="e_invoice",
        invoice_no="XY00000001",
        invoice_date=date(2026, 11, 3),
        buyer_tax_id=None,
        net=1_000,
        tax=50,
        tax_category="1",
        customs=None,
        voided=False,
        source_ref=None,
    )
    pages = [Page([detail], "1"), Page([], None)]
    fake = FakeSource(summary(einvoice_taxable_net=1_000, einvoice_taxable_tax=60), pages)
    output_sources.register(fake)
    assert output_sources.current() is fake
    with Session(prod_engine) as db:
        result = vat_compute.compute(db, uuid.UUID(company), "11512")
        summaries = [c for c in fake.calls if c[0] == "summary"]
        details = [c for c in fake.calls if c[0] == "details"]
        assert summaries and details
        for call in summaries + details:
            assert call[1] is db
            assert call[2] == uuid.UUID(company)
            assert call[3] == "11512"
        # 逐頁取完
        assert [c[4] for c in details] == [None, "1"]
    # 明細的稅額（50）和彙總（60）不同 → 提醒放在第 2 步
    assert result.notice_steps == ["output"]
    assert "50" in result.notices[0] and "60" in result.notices[0]


def test_external_already_included_not_double_counted(acc_owner: AccUser, prod_engine: Engine):
    company = acc_owner.books()
    base: dict[str, Any] = {
        "einvoice_taxable_net": 1_000_000,
        "einvoice_taxable_tax": 50_000,
        "triplicate_net": 20_000,
        "triplicate_tax": 1_000,
    }
    external = {
        "triplicate": {"count": 1, "net": 20_000, "tax": 1_000, "total": 21_000},
        "e_invoice": {"count": 2, "net": 3_000, "tax": 150, "total": 3_150},
    }
    output_sources.register(FakeSource(summary(**base, external_by_kind=external)))
    with_external = _compute(prod_engine, company)
    assert with_external.output["total_tax"] == 51_000
    output_sources.register(FakeSource(summary(**base, external_by_kind={})))
    without = _compute(prod_engine, company)
    assert with_external.output == without.output


def _event(
    owner: AccUser,
    engine: Engine,
    settings: Settings,
    company: str,
    event_type: str,
    payload: dict[str, Any],
    doc: tuple[str, str],
) -> None:
    emit_test_event(
        engine,
        settings,
        company,
        event_type,
        payload,
        doc=(doc[0], str(uuid.uuid4()), doc[1]),
        occurred_on=date(2026, 11, 10),
    )


def _shipment(channel: str | None, invoice_by: str, net: int, tax: int) -> dict[str, Any]:
    return {
        "order_id": str(uuid.uuid4()),
        "customer_id": None if channel else None,
        "channel_account_id": channel,
        "channel_order_no": f"SO-{net}",
        "invoice_by": invoice_by,
        "payment_status": "unpaid",
        "due_date": "2026-11-10",
        "net_by_tax": {"taxable": net, "zero_rated": 0, "exempt": 0},
        "tax": tax,
        "total": net + tax,
        "deposit_applied": {"net": 0, "tax": 0},
    }


def test_differences_explained(acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings):
    owner = acc_owner
    company = owner.books()
    shopee = owner.create_doc(
        CHANNELS, {"kind": "shopee", "display_name": "蝦皮", "external_shop_id": "SHOP-1"}
    )
    site = owner.channel("官網")
    ship = "sales.shipment_posted"
    _event(
        owner,
        prod_engine,
        prod_settings,
        company,
        ship,
        _shipment(shopee, "platform_periodic", 25_000, 1_250),
        ("sal_shipment", "SH-1"),
    )
    _event(
        owner,
        prod_engine,
        prod_settings,
        company,
        ship,
        _shipment(site, "merchant", 2_000, 100),
        ("sal_shipment", "SH-2"),
    )
    store = {
        "warehouse_id": str(uuid.uuid4()),
        "business_date": "2026-11-10",
        "gross_by_tax": {"taxable": 3_150, "zero_rated": 0, "exempt": 0},
        "tax_by_tax": {"taxable": 150, "zero_rated": 0, "exempt": 0},
        "invoice_nos": ["AB00000001", "AB00000002", "AB00000003"],
        "invoices_registered": False,
        "payments": {"cash": 3_150, "card": 0, "other": 0},
        "returns_total": 0,
    }
    _event(
        owner,
        prod_engine,
        prod_settings,
        company,
        "retail.store_sale_posted",
        store,
        ("rtl_store_sale", "RS-1"),
    )
    consume_all(prod_engine, prod_settings)
    output_sources.register(
        FakeSource(summary(einvoice_taxable_net=1_000, einvoice_taxable_tax=50))
    )
    result = _compute(prod_engine, company)
    with Session(prod_engine) as db:
        items = differences(db, uuid.UUID(company), "11512", result)
    assert items == [
        {
            "kind": "output",
            "amount": 1_250,
            "explanation": "蝦皮代收轉付的訂單在出貨時記了銷項稅額，但發票要到下個月開給蝦皮，"
            "差 1,250 元，下期會補上",
            "needs_review": False,
        },
        {
            "kind": "output",
            "amount": 150,
            "explanation": "門市銷售匯入的發票有 3 張沒有登錄到外部發票（那天的收銀機檔案沒有逐張"
            "發票資料，請上傳外部發票檔），差 150 元",
            "needs_review": False,
        },
        {
            "kind": "output",
            "amount": 50,
            "explanation": "帳上本期銷項稅額 1,500 元，申報 50 元；扣掉上面說明的部分後，"
            "帳上還多 50 元找不到原因，請確認",
            "needs_review": True,
        },
    ]
    data = owner.ok(owner.get(f"{VAT}/11512"))
    assert [d["kind_label"] for d in data["differences"]] == ["銷項稅額"] * 3
    step = next(s for s in data["steps"] if s["key"] == "differences")
    assert step["status"] == "warn"


# --- 準備完成、月份重開 -----------------------------------------------------------------------


def _vat(owner: AccUser, period: str) -> dict[str, Any]:
    return owner.ok(owner.get(f"{VAT}/{period}"))


def _prepare(owner: AccUser, period: str, body: dict[str, Any] | None = None):
    return owner.post(f"{VAT}/{period}/prepare", body if body is not None else {})


def _step(data: dict[str, Any], key: str) -> dict[str, Any]:
    return next(s for s in data["steps"] if s["key"] == key)


def _set_status(engine: Engine, company: str, period: str, status: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE acc_vat_period SET status = :s,"
                " filed_at = CASE WHEN :s = 'filed' THEN now() END"
                " WHERE company_id = :c AND period = :p"
            ),
            {"s": status, "c": company, "p": period},
        )


def _owner_at(app: TestClient, engine: Engine, monkeypatch: pytest.MonkeyPatch, now: datetime):
    """固定「現在」後才登入（登入的時間也用它）。"""
    monkeypatch.setattr(clock, "utcnow", lambda: now)
    return AccUser(app.app, engine, "owner@example.com")


def test_prepare_requires_locked_months_and_reopen_check(
    erp_app: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    owner = _owner_at(erp_app, prod_engine, monkeypatch, NOW)
    company = setup_books(owner)
    drop_module(prod_engine, company, "inventory")
    # 清單：第一期（開帳日所屬）到今天所屬的期別，新的在前
    listing = owner.ok(owner.get(VAT))
    assert [r["period"] for r in listing] == ["11602", "11512"]
    assert listing[1] == {
        "period": "11512",
        "period_label": "115 年 11–12 月",
        "status": "open",
        "status_label": "尚未準備",
        "due_date": "2027-01-15",
        "days_left": 5,
    }
    data = _vat(owner, "11512")
    assert data["needs_carry_forward_in"] is True
    assert [a["verb"] for a in data["actions"]] == ["prepare"]
    months = _step(data, "months")
    assert months["status"] == "blocked"
    assert [r["link"] for r in months["reasons"]] == [
        "/erp/accounting/closing/202611",
        "/erp/accounting/closing/202612",
    ]
    assert error(owner.get(f"{VAT}/11511")) == (404, "record_missing")
    assert error(owner.get(f"{VAT}/11510")) == (404, "record_missing")
    # 第一期要填上期留抵
    assert error(_prepare(owner, "11512")) == (422, "payload_invalid")
    assert error(_prepare(owner, "11512", {"carry_forward_in": -1})) == (422, "payload_invalid")
    # 12 月還沒結帳
    assert lock(owner, NOV).status_code == 200
    res = _prepare(owner, "11512", {"carry_forward_in": 3_000})
    assert error(res) == (409, "vat_not_ready")
    assert "12 月還沒結帳" in res.json()["error"]["message"]
    assert lock(owner, DEC).status_code == 200
    res = _prepare(owner, "11512", {"carry_forward_in": 3_000})
    assert res.status_code == 200, res.text
    with prod_engine.connect() as conn:
        row = conn.execute(
            text("SELECT status, carry_forward_in, result_json FROM acc_vat_period")
        ).one()
    assert (row.status, row.carry_forward_in) == ("prepared", 3_000)
    assert row.result_json["carry_forward_out"] == 3_000
    data = _vat(owner, "11512")
    assert (data["status"], data["status_label"]) == ("prepared", "準備完成")
    assert _step(data, "compute")["status"] == "done"
    # Task 19 登記了標記已申報：準備完成後多了這個動作
    assert [a["verb"] for a in data["actions"]] == ["prepare", "mark_filed"]
    # 準備後月份又重開：期別仍是準備完成，但第 5 步提醒再準備一次
    assert reopen(owner, DEC).status_code == 200
    compute_step = _step(_vat(owner, "11512"), "compute")
    assert compute_step["status"] == "warn"
    assert compute_step["reasons"] == [{"text": "月份重新開啟過，請再按一次準備完成", "link": None}]
    assert lock(owner, DEC).status_code == 200
    assert _prepare(owner, "11512", {"carry_forward_in": 3_000}).status_code == 200
    assert _step(_vat(owner, "11512"), "compute")["reasons"] == []
    # 準備後才登錄的發票（日期在這一期）：提醒再準備一次，再準備後消失（Task 18 I2）
    late = _doc(owner, "AB80000001", 2_000, 100, doc_date="2026-12-28")
    assert _step(_vat(owner, "11512"), "compute")["reasons"] == [
        {"text": "進項憑證在準備後有變動，請重新準備", "link": None}
    ]
    assert _prepare(owner, "11512", {"carry_forward_in": 3_000}).status_code == 200
    assert _step(_vat(owner, "11512"), "compute")["reasons"] == []
    assert _vat(owner, "11512")["tables"]["compute"]["rows"][1]["cells"]["amount"] == 100
    version = next(i for i in owner.input_docs()["items"] if i["id"] == late)["row_version"]
    res = owner.post(f"{INPUT_DOCS}/{late}/void", {"reason": "重複"}, record_version=version)
    assert res.status_code == 200, res.text
    assert _prepare(owner, "11512", {"carry_forward_in": 3_000}).status_code == 200
    # 申報週期在申報前還可以改（T1-M3：申報過才鎖）；改了之後準備完成的期別要依新週期重新準備
    assert owner.acc_settings()["vat_cycle_locked"] is False
    for cycle in ("monthly", "bimonthly"):
        version = owner.acc_settings()["row_version"]
        res = owner.patch(ACC_SETTINGS, {"vat_cycle": cycle}, record_version=version)
        assert res.status_code == 200, res.text
        assert {r["status"] for r in owner.ok(owner.get(VAT))} == {"open"}
    assert _prepare(owner, "11512", {"carry_forward_in": 3_000}).status_code == 200

    # 標記已申報（直接改資料）：重開月份要勾選、申報週期鎖定、不能再準備
    _set_status(prod_engine, company, "11512", "filed")
    assert owner.acc_settings()["vat_cycle_locked"] is True
    version = owner.acc_settings()["row_version"]
    res = owner.patch(ACC_SETTINGS, {"vat_cycle": "monthly"}, record_version=version)
    assert error(res) == (409, "vat_period_filed")
    assert error(_prepare(owner, "11512", {"carry_forward_in": 0})) == (409, "vat_period_filed")
    assert [a["verb"] for a in _vat(owner, "11512")["actions"]] == ["reopen"]
    assert _step(_vat(owner, "11512"), "filing")["status"] == "done"
    prompt = "這個月份的 401 已經申報，重開後的變動可能需要更正申報"
    assert reopen(owner, DEC, ack=True).status_code == 200
    res = reopen(owner, NOV)
    assert error(res) == (409, "vat_filed_ack_required")
    assert res.json()["error"]["message"] == prompt
    assert reopen(owner, NOV, ack=True).status_code == 200


def test_carry_forward_chain_and_next_period_filed(
    erp_app: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    march = datetime(2027, 3, 10, 4, 0, tzinfo=UTC)
    owner = _owner_at(erp_app, prod_engine, monkeypatch, march)
    company = setup_books(owner)
    drop_module(prod_engine, company, "inventory")
    for month in ("202611", "202612", "202701", "202702"):
        assert lock(owner, month).status_code == 200, month
    # 上一期還沒準備；之後的期別不能填上期留抵
    assert error(_prepare(owner, "11602")) == (409, "vat_not_ready")
    assert _vat(owner, "11602")["needs_carry_forward_in"] is False
    assert _prepare(owner, "11512", {"carry_forward_in": 5_000}).status_code == 200
    assert error(_prepare(owner, "11602", {"carry_forward_in": 1})) == (422, "payload_invalid")
    assert _prepare(owner, "11602").status_code == 200
    second = _vat(owner, "11602")
    assert second["tables"]["compute"]["rows"][2]["cells"]["amount"] == 5_000
    assert _step(second, "compute")["reasons"] == []
    # 重新準備上一期、留抵變了 → 下一期提醒再準備
    assert _prepare(owner, "11512", {"carry_forward_in": 7_000}).status_code == 200
    assert _step(_vat(owner, "11602"), "compute")["reasons"] == [
        {"text": "上一期重新準備過，上期累積留抵稅額變了，請再按一次準備完成", "link": None}
    ]
    assert _prepare(owner, "11602").status_code == 200
    assert _vat(owner, "11602")["carry_forward_in"] == 7_000
    # 下一期已申報 → 不能重新準備這一期
    _set_status(prod_engine, company, "11602", "filed")
    assert error(_prepare(owner, "11512", {"carry_forward_in": 0})) == (409, "vat_period_filed")


# --- Task 10 M7、M11 ------------------------------------------------------------------------


def _receipt_with_invoice(owner: AccUser, number: str) -> str:
    supplier = owner.supplier("供應商甲", tax_id=SELLER)
    item = owner.item("醬油")
    body = {
        "supplier_id": supplier,
        "doc_date": "2026-11-05",
        "price_includes_tax": False,
        "lines": [{"item_id": item, "qty": "10", "unit_price_minor": 10000}],
    }
    receipt = owner.create_doc(RECEIPTS, body)
    invoice = {"invoice_no": number, "invoice_date": "2026-11-05"}
    assert owner.verb(RECEIPTS, receipt, "set_supplier_invoice", invoice).status_code == 200
    assert owner.verb(RECEIPTS, receipt, "post").status_code == 200
    return receipt


def _input_items(items: list[dict[str, Any]]) -> list[tuple[int, bool, str]]:
    return [
        (i["amount"], i["needs_review"], i["explanation"]) for i in items if i["kind"] == "input"
    ]


def test_voided_source_not_counted(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    """來源單據已作廢、沖回傳票還沒入帳：憑證不計入 107，差異說明原因（Task 10 M7）。"""
    owner = acc_owner
    company = owner.books()
    receipt = _receipt_with_invoice(owner, "AB50000001")
    consume_all(prod_engine, prod_settings)
    assert _compute(prod_engine, company).input["deductible_tax"] == 50
    # 進貨單作廢了，但反向事件還沒入帳（模擬入帳失敗：直接改單據狀態）
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE pur_receipt SET status = 'voided' WHERE id = :i"), {"i": receipt})
    result = _compute(prod_engine, company)
    assert result.input["deductible_tax"] == 0
    assert result.notice_steps == ["output", "input"]
    receipt_no = owner.doc(RECEIPTS, receipt)["doc_no"]
    assert result.notices[1] == (
        f"進貨單 {receipt_no} 已經作廢，但沖回傳票還沒入帳（請到入帳待處理重新入帳）；"
        "發票 AB50000001 的稅額 50 元不計入本期扣抵"
    )
    with Session(prod_engine) as db:
        items = differences(db, uuid.UUID(company), "11512", result)
    assert _input_items(items) == [
        (
            50,
            False,
            f"進貨單 {receipt_no} 已經作廢，但沖回傳票還沒入帳（請到入帳待處理重新入帳），"
            "發票 AB50000001 的稅額 50 元不計入本期",
        )
    ]


def test_non_deductible_receipt_doc_explained(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    """進貨的發票改成不得扣抵：進貨傳票的稅額仍在進項稅額，列為有說明的差異（Task 10 M11）。"""
    owner = acc_owner
    company = owner.books()
    _receipt_with_invoice(owner, "AB50000002")
    consume_all(prod_engine, prod_settings)
    [doc] = owner.input_docs()["items"]
    res = owner.patch(
        f"{INPUT_DOCS}/{doc['id']}", {"deduction_code": "3"}, record_version=doc["row_version"]
    )
    assert res.status_code == 200, res.text
    result = _compute(prod_engine, company)
    assert result.input["deductible_tax"] == 0
    assert result.input["non_deductible"] == {"net": 1_000, "tax": 50}
    with Session(prod_engine) as db:
        items = differences(db, uuid.UUID(company), "11512", result)
    [(amount, review, explanation)] = _input_items(items)
    assert (amount, review) == (50, False)
    assert explanation.startswith("發票 AB50000002（進貨單 ")
    assert "設為不得扣抵，但進貨時稅額記在進項稅額，差 50 元" in explanation


# --- 申報週期改變（Task 18 I1） ----------------------------------------------------------------


def _set_cycle(owner: AccUser, cycle: str) -> None:
    version = owner.acc_settings()["row_version"]
    res = owner.patch(ACC_SETTINGS, {"vat_cycle": cycle}, record_version=version)
    assert res.status_code == 200, res.text


def _stored_periods(engine: Engine) -> tuple[list[str], list[str]]:
    with engine.connect() as conn:
        docs = [
            r[0] for r in conn.execute(text("SELECT vat_period FROM acc_input_doc ORDER BY doc_no"))
        ]
        rows = [
            r[0]
            for r in conn.execute(
                text("SELECT vat_period FROM acc_input_import_row ORDER BY invoice_no")
            )
        ]
    return docs, rows


def test_cycle_change_rebases_stored_periods(acc_owner: AccUser, prod_engine: Engine):
    owner = acc_owner
    company = owner.books()
    _doc(owner, "AB90000001", 1_000, 50)
    _doc(owner, "AB90000002", 2_000, 100, doc_date="2026-12-05")
    csv = "賣方統一編號,發票號碼,發票日期,未稅金額,稅額\n" + f"{SELLER},AB90000003,2026-11-12,10,0"
    batch = owner.upload_import(
        "input_invoice", csv.encode("utf-8-sig"), {"vat_period": "11512"}, file_name="a.csv"
    )
    assert owner.import_verb(batch, "confirm").status_code == 200
    assert _stored_periods(prod_engine) == (["11512", "11512"], ["11512"])
    # 每兩個月 → 每個月：11 月的憑證回到 11 月那一期
    _set_cycle(owner, "monthly")
    assert _stored_periods(prod_engine) == (["11511", "11512"], ["11511"])
    assert _compute(prod_engine, company, "11511").input["deductible_tax"] == 50
    assert _compute(prod_engine, company, "11512").input["deductible_tax"] == 100
    assert [
        s["key"]
        for s in owner.ok(owner.get(f"{ACC}/vat/input-import?vat_period=11511"))["sections"]
    ]
    # 舊資料裡同一張發票在兩期各有一列（一列不是我們的、較晚的一列已連結）：換回雙月期時
    # 撞在同一期，留下已連結的那一列（Task 18 R1-m2）
    with prod_engine.begin() as conn:
        doc_id = conn.execute(
            text("SELECT id FROM acc_input_doc WHERE doc_no = 'AB90000001'")
        ).scalar_one()
        for period, status, doc, reason, at in (
            ("11511", "rejected", None, "不是我們的", "2027-01-01T00:00:00Z"),
            ("11512", "linked", doc_id, None, "2027-01-02T00:00:00Z"),
        ):
            conn.execute(
                text(
                    "INSERT INTO acc_input_import_row (company_id, id, batch_id, vat_period,"
                    " seller_tax_id, invoice_no, invoice_date, net, tax, status, input_doc_id,"
                    " reject_reason, created_at, updated_at)"
                    " SELECT company_id, gen_random_uuid(), batch_id, :p, seller_tax_id,"
                    " 'AB90000004', invoice_date, 10, 0, :s, :d, :r, :at, :at"
                    " FROM acc_input_import_row WHERE invoice_no = 'AB90000003'"
                ),
                {"p": period, "s": status, "d": doc, "r": reason, "at": at},
            )
    # 每個月 → 每兩個月：單月的期別換成雙月期，不會漏算
    _set_cycle(owner, "bimonthly")
    assert _stored_periods(prod_engine) == (["11512", "11512"], ["11512", "11512"])
    with prod_engine.connect() as conn:
        kept = conn.execute(
            text("SELECT status FROM acc_input_import_row WHERE invoice_no = 'AB90000004'")
        ).all()
    assert [r[0] for r in kept] == ["linked"]
    assert _compute(prod_engine, company, "11512").input["deductible_tax"] == 150
