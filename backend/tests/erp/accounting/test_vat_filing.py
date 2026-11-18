"""標記 401 已申報、營業稅結轉傳票與重新開啟（Task 19），以及已申報期別的進項憑證（Task 10 M8）。"""

import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.modules.erp.accounting.vat import form401, input_docs, media, output_sources
from src.modules.erp.accounting.vat import form401_layout as layout
from tests.erp.accounting.helpers import (
    ACC_SETTINGS,
    BANK_LINES,
    INPUT_DOCS,
    VOUCHERS,
    AccUser,
    consume_all,
    posting_logs,
)
from tests.erp.accounting.vat_helpers import (
    HAND,
    SELLER,
    VAT,
    FakeSource,
    doc,
    hand_docs,
    lock_and_prepare,
    owner_at,
    step,
    summary,
    vat,
)
from tests.erp.helpers import RECEIPTS, erp_ctx
from tests.prod_helpers import error

MIXED_HINT = "不會產生結轉傳票，請以手動傳票記錄"
ROLES = ("output_vat", "input_vat", "vat_carryforward", "vat_payable", "vat_refund_receivable")


@pytest.fixture(autouse=True)
def _no_source() -> Iterator[None]:
    output_sources.clear()
    yield
    output_sources.clear()


def _mark(owner: AccUser, body: dict[str, Any], period: str = "11512") -> Any:
    return owner.post(f"{VAT}/{period}/mark_filed", body)


def _row(engine: Engine, period: str = "11512") -> Any:
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT * FROM acc_vat_period WHERE period = :p"), {"p": period}
        ).one()


def _lines(owner: AccUser, voucher_id: str) -> dict[tuple[str, str], int]:
    """傳票的分錄，以角色表示：{(角色, debit|credit): 金額}。"""
    ids = {owner.acc_account_id(role): role for role in ROLES}
    out: dict[tuple[str, str], int] = {}
    for line in owner.voucher(voucher_id)["lines"]:
        side = "debit" if line["debit"] else "credit"
        out[(ids[line["account"]["id"]], side)] = line["debit"] or line["credit"]
    return out


def _balances(owner: AccUser) -> dict[str, int]:
    return {role: owner.role_account(role)["balance"] for role in ROLES}


def test_mark_filed_settlement_voucher(
    erp_app: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    owner = owner_at(erp_app, prod_engine, monkeypatch)
    output_sources.register(FakeSource(HAND))
    first = hand_docs(owner)
    # 還沒準備完成
    assert error(_mark(owner, {"filed_on": "2027-01-10"})) == (409, "vat_not_ready")
    lock_and_prepare(owner)
    data = vat(owner)
    differences = data["differences"]
    assert [(a["verb"], a["label"]) for a in data["actions"]] == [
        ("prepare", "重新準備"),
        ("mark_filed", "標記 401 已申報"),
    ]
    assert "hint" not in data["actions"][1]
    # 欄位檢查
    assert error(_mark(owner, {})) == (422, "payload_invalid")
    assert error(_mark(owner, {"filed_on": "2026-12-31"})) == (422, "payload_invalid")
    assert error(_mark(owner, {"filed_on": "2027-01-11"})) == (422, "payload_invalid")
    assert error(_mark(owner, {"filed_on": "2027-01-10", "x": 1})) == (422, "payload_invalid")
    assert error(_mark(owner, {"filed_on": "2027-01-10", "filing_ref": "x" * 61})) == (
        422,
        "payload_invalid",
    )

    res = _mark(owner, {"filed_on": "2027-01-10", "filing_ref": " AB123 "})
    assert res.status_code == 200, res.text
    row = _row(prod_engine)
    assert (row.status, row.filing_ref) == ("filed", "AB123")
    assert row.filed_on.isoformat() == "2027-01-10"
    voucher = owner.voucher(str(row.settlement_voucher_id))
    assert (voucher["kind"], voucher["voucher_date"], voucher["status"]) == (
        "vat_settlement",
        "2027-01-10",
        "posted",
    )
    assert _lines(owner, voucher["id"]) == {
        ("output_vat", "debit"): 49_000,
        ("input_vat", "credit"): 34_500,
        ("vat_carryforward", "credit"): 3_000,
        ("vat_payable", "credit"): 11_500,
    }
    data = vat(owner)
    assert (data["status"], data["status_label"]) == ("filed", "已申報")
    assert step(data, "filing")["summary"] == "已於 2027-01-10 申報，收執編號 AB123"
    assert [a["verb"] for a in data["actions"]] == ["reopen"]
    # 結轉傳票不算帳與發票的差異
    assert data["differences"] == differences
    assert error(_mark(owner, {"filed_on": "2027-01-10"})) == (409, "vat_period_filed")
    # 結轉傳票不能直接沖回或調整（要到營業稅期重新開啟）
    assert voucher["secondary_actions"] == [] and voucher["next_action"] is None
    assert [w["code"] for w in voucher["warnings"]] == ["vat_settlement_locked"]
    assert "重新開啟營業稅期" in voucher["warnings"][0]["label"]
    vid = voucher["id"]
    version = voucher["row_version"]
    res = owner.post(f"{VOUCHERS}/{vid}/reverse", {"reason": "x"}, record_version=version)
    assert error(res) == (409, "vat_settlement_locked")
    lines = [owner.voucher_line(("output_vat", 1, 0)), owner.voucher_line(("input_vat", 0, 1))]
    res = owner.post(
        f"{VOUCHERS}/{vid}/adjust",
        {"reason": "x", "lines": lines},
        record_version=voucher["row_version"],
    )
    assert error(res) == (409, "vat_settlement_locked")

    # 已申報期別的進項憑證不能再改期別
    item = next(i for i in owner.input_docs()["items"] if i["id"] == first)
    res = owner.patch(
        f"{INPUT_DOCS}/{first}", {"vat_period": "11602"}, record_version=item["row_version"]
    )
    assert error(res) == (409, "vat_period_filed")

    # 繳稅：銀行明細記為繳營業稅，沖掉應付營業稅
    bank = owner.bank_account()
    statement = owner.import_statement([["2027-01-12", "營業稅", "11500", "", "88500"]], bank)
    line = owner.statement_line(statement, "2027-01-12", -11500)
    res = owner.post(f"{BANK_LINES}/{line['id']}/resolve", {"action": "vat_payment"})
    assert res.status_code == 200, res.text
    assert owner.role_account("vat_payable")["balance"] == 0


class _WarningSource(FakeSource):
    """有申報前提醒的銷項來源（子專案 4 的 `filing_warnings`）。"""

    def __init__(self, data: Any) -> None:
        super().__init__(data)
        self.sentences: list[str] = []

    def filing_warnings(self, *_args: Any) -> list[str]:
        return list(self.sentences)


def test_mark_filed_rechecks_output_warnings(
    erp_app: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    """子專案 4 Task 13 c3／RR-M1：標記已申報時再檢查銷項來源的提醒，放進回應的 `warnings`，
    只提醒、不擋。"""
    owner = owner_at(erp_app, prod_engine, monkeypatch)
    source = _WarningSource(HAND)
    output_sources.register(source)
    doc(owner, "AB00000001", 1_200_000, 60_000)
    owner.post_voucher(
        "2026-11-01", [("vat_carryforward", 3_000, 0), ("1111", 0, 3_000)], "上期留抵"
    )
    lock_and_prepare(owner)
    # 準備之後才出現「還沒確定是否已開出」的發票
    sentence = "本期有 1 張發票送出後還沒確定是否已經開出"
    source.sentences = [sentence]
    res = _mark(owner, {"filed_on": "2027-01-08"})
    assert res.status_code == 200, res.text
    assert res.json()["warnings"] == [{"code": "vat_filing_uncertain", "label": sentence}]
    assert _row(prod_engine).status == "filed"


def test_refund_settlement(
    erp_app: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    owner = owner_at(erp_app, prod_engine, monkeypatch)
    output_sources.register(FakeSource(HAND))
    doc(owner, "AB00000001", 1_200_000, 60_000)
    # 上期累積留抵 3,000 已在帳上（留抵稅額科目）
    owner.post_voucher(
        "2026-11-01", [("vat_carryforward", 3_000, 0), ("1111", 0, 3_000)], "上期留抵"
    )
    lock_and_prepare(owner)
    assert _mark(owner, {"filed_on": "2027-01-08"}).status_code == 200
    row = _row(prod_engine)
    # 修正波次 1（裁示 C2）：112 = 14,000 之中 113 = 零稅率 200,000 × 5% = 10,000 可以退，
    # 114 = 10,000 記應收退稅款，115 = 4,000 才是累積留抵（原本 brief 的 1269 = 14,000 是把 112
    # 全數留抵，零稅率營業人的退稅會漏報）
    assert _lines(owner, str(row.settlement_voucher_id)) == {
        ("output_vat", "debit"): 49_000,
        ("vat_refund_receivable", "debit"): 10_000,
        ("vat_carryforward", "debit"): 1_000,
        ("input_vat", "credit"): 60_000,
    }
    compute = {r["key"]: r["cells"]["amount"] for r in vat(owner)["tables"]["compute"]["rows"]}
    assert (compute["112"], compute["113"], compute["114"], compute["115"]) == (
        14_000,
        10_000,
        10_000,
        4_000,
    )
    assert owner.role_account("vat_carryforward")["balance"] == 4_000
    assert owner.role_account("vat_refund_receivable")["balance"] == 10_000
    assert step(vat(owner), "compute")["summary"] == "本期應退 10,000 元，累積留抵 4,000 元"
    fields = form401.parse(owner.get(f"{VAT}/11512/files/401").content)
    assert [int(fields[layout.field_index(c)]) for c in ("112", "113", "114", "115")] == [
        14_000,
        10_000,
        10_000,
        4_000,
    ]


def test_mixed_exempt_no_voucher(
    erp_app: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    owner = owner_at(erp_app, prod_engine, monkeypatch)
    output_sources.register(FakeSource(summary(exempt=100_000)))
    doc(owner, "AB00000001", 10_000, 500)
    lock_and_prepare(owner)
    action = next(a for a in vat(owner)["actions"] if a["verb"] == "mark_filed")
    assert action["hint"] == MIXED_HINT
    assert _mark(owner, {"filed_on": "2027-01-10"}).status_code == 200
    row = _row(prod_engine)
    assert (row.status, row.settlement_voucher_id) == ("filed", None)
    with prod_engine.connect() as conn:
        count = conn.execute(
            text("SELECT count(*) FROM acc_voucher WHERE kind = 'vat_settlement'")
        ).scalar_one()
    assert count == 0
    # 沒有傳票也可以重新開啟
    res = owner.post(f"{VAT}/11512/reopen", {"reason": "更正申報"})
    assert res.status_code == 200, res.text
    assert _row(prod_engine).status == "prepared"


def test_reopen_reverses(erp_app: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch):
    owner = owner_at(erp_app, prod_engine, monkeypatch)
    output_sources.register(FakeSource(HAND))
    first = hand_docs(owner)
    lock_and_prepare(owner)
    before = _balances(owner)
    assert error(owner.post(f"{VAT}/11512/reopen", {"reason": "x"})) == (409, "doc_status")
    assert _mark(owner, {"filed_on": "2027-01-10"}).status_code == 200
    settlement = str(_row(prod_engine).settlement_voucher_id)
    assert _balances(owner) != before
    # 原因必填
    assert error(owner.post(f"{VAT}/11512/reopen", {"reason": " "})) == (422, "reason_required")
    res = owner.post(f"{VAT}/11512/reopen", {"reason": "發現漏報一張發票"})
    assert res.status_code == 200, res.text
    row = _row(prod_engine)
    assert (row.status, row.filed_on, row.filed_at, row.settlement_voucher_id) == (
        "prepared",
        None,
        None,
        None,
    )
    original = owner.voucher(settlement)
    assert original["reversed_by"]
    reversal = owner.voucher(original["reversed_by"]["id"])
    assert reversal["kind"] == "reversal" and "發現漏報一張發票" in reversal["summary"]
    assert _balances(owner) == before
    data = vat(owner)
    assert [a["verb"] for a in data["actions"]] == ["prepare", "mark_filed"]

    # 重新開啟後憑證可以再改；準備之後有變動 → 標記已申報要先重新準備
    item = next(i for i in owner.input_docs()["items"] if i["id"] == first)
    res = owner.patch(
        f"{INPUT_DOCS}/{first}", {"deduction_code": "2"}, record_version=item["row_version"]
    )
    assert res.status_code == 200, res.text
    res = _mark(owner, {"filed_on": "2027-01-10"})
    assert error(res) == (409, "vat_not_ready")
    assert "請重新準備" in res.json()["error"]["message"]
    assert owner.post(f"{VAT}/11512/prepare", {"carry_forward_in": 3_000}).status_code == 200
    assert _mark(owner, {"filed_on": "2027-01-10"}).status_code == 200
    second = str(_row(prod_engine).settlement_voucher_id)
    assert second != settlement
    assert owner.voucher(second)["status"] == "posted"

    # 下一期已申報：要先重開下一期
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO acc_vat_period (company_id, period, cycle, status, result_json,"
                " filed_at, created_at, updated_at)"
                " SELECT company_id, '11602', cycle, 'filed', result_json, now(), now(), now()"
                " FROM acc_vat_period WHERE period = '11512'"
            )
        )
    res = owner.post(f"{VAT}/11512/reopen", {"reason": "更正"})
    assert error(res) == (409, "vat_period_filed")


def test_supplier_invoice_reentry_in_filed_period(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    """已申報期別的進項憑證：再補填供應商發票不能改它（Task 10 M8），事件列在入帳待處理。"""
    owner = acc_owner
    owner.books()
    supplier = owner.supplier("供應商甲", tax_id=SELLER)
    item = owner.item("醬油")
    body = {
        "supplier_id": supplier,
        "doc_date": "2026-11-05",
        "price_includes_tax": False,
        "lines": [{"item_id": item, "qty": "10", "unit_price_minor": 10000}],
    }
    receipt = owner.create_doc(RECEIPTS, body)
    invoice = {"invoice_no": "AB50000001", "invoice_date": "2026-11-05"}
    assert owner.verb(RECEIPTS, receipt, "set_supplier_invoice", invoice).status_code == 200
    assert owner.verb(RECEIPTS, receipt, "post").status_code == 200
    consume_all(prod_engine, prod_settings)
    [doc_before] = owner.input_docs()["items"]
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO acc_vat_period (company_id, period, cycle, status, result_json,"
                " filed_at, created_at, updated_at)"
                " VALUES (:c, '11512', 'bimonthly', 'filed', '{}'::jsonb, now(), now(), now())"
            ),
            {"c": owner.company_id},
        )
    changed = {"invoice_no": "AB50000001", "invoice_date": "2026-12-20"}
    assert owner.verb(RECEIPTS, receipt, "set_supplier_invoice", changed).status_code == 200
    consume_all(prod_engine, prod_settings)
    last = posting_logs(prod_engine)[-1]
    assert (last["status"], last["code"]) == ("failed", "vat_period_filed")
    [doc_after] = owner.input_docs()["items"]
    assert (doc_after["vat_period"], doc_after["row_version"]) == (
        doc_before["vat_period"],
        doc_before["row_version"],
    )
    assert doc_after["cells"]["doc_date"] == doc_before["cells"]["doc_date"]
    # 改號碼也一樣
    renumber = {"invoice_no": "AB50000002", "invoice_date": "2026-11-05"}
    assert owner.verb(RECEIPTS, receipt, "set_supplier_invoice", renumber).status_code == 200
    consume_all(prod_engine, prod_settings)
    assert posting_logs(prod_engine)[-1]["code"] == "vat_period_filed"
    assert [i["cells"]["doc_no"] for i in owner.input_docs()["items"]] == ["AB50000001"]


def test_media_snapshot_at_filing(
    erp_app: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    """已申報的期別下載標記已申報時存下的媒體檔（m2）；重新開啟時清掉。"""
    owner = owner_at(erp_app, prod_engine, monkeypatch)
    output_sources.register(FakeSource(HAND))
    hand_docs(owner)
    lock_and_prepare(owner)
    assert _mark(owner, {"filed_on": "2027-01-10"}).status_code == 200
    stored = bytes(_row(prod_engine).media_snapshot)
    assert len(media.parse_media(stored)) == 3
    # 之後才填稅籍編號：即時產生的會不同，但已申報的期別仍給申報當時的那一份
    version = owner.acc_settings()["row_version"]
    body = {"vat_tax_registration_no": "123456789"}
    assert owner.patch(ACC_SETTINGS, body, record_version=version).status_code == 200
    assert owner.get(f"{VAT}/11512/files/media").content == stored
    assert owner.post(f"{VAT}/11512/reopen", {"reason": "更正"}).status_code == 200
    assert _row(prod_engine).media_snapshot is None
    live = media.parse_media(owner.get(f"{VAT}/11512/files/media").content)
    assert {r["tax_registration_no"] for r in live} == {"123456789"}


def test_doc_write_serializes_with_mark_filed(
    erp_app: TestClient,
    prod_engine: Engine,
    prod_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
):
    """進項憑證的修改還沒提交時標記已申報：等它提交後看到變動，回 409 要先重新準備（I1）。"""
    owner = owner_at(erp_app, prod_engine, monkeypatch)
    output_sources.register(FakeSource(HAND))
    first = hand_docs(owner)
    lock_and_prepare(owner)
    item = next(i for i in owner.input_docs()["items"] if i["id"] == first)
    outcome: list[Any] = []

    def mark() -> None:
        outcome.append(_mark(owner, {"filed_on": "2027-01-10"}))

    company = owner.company_id
    assert company is not None
    with erp_ctx(prod_engine, prod_settings, company, commit=False) as ctx:
        body = {"deduction_code": "2"}
        input_docs.update_command(ctx, body, first, item["row_version"])
        ctx.db.flush()
        thread = threading.Thread(target=mark)
        thread.start()
        # 等標記已申報卡在期別列的鎖上（這筆修改以共享鎖讀了期別列）
        deadline = time.monotonic() + 20
        waiting = 0
        while time.monotonic() < deadline and not waiting:
            with prod_engine.connect() as conn:
                waiting = conn.execute(
                    text("SELECT count(*) FROM pg_locks WHERE NOT granted")
                ).scalar_one()
            time.sleep(0.05)
        assert waiting, "標記已申報應該等進項憑證的修改提交"
        ctx.db.commit()
    thread.join(timeout=60)
    [res] = outcome
    assert error(res) == (409, "vat_not_ready")
    assert "進項憑證在準備後有變動" in res.json()["error"]["message"]
    assert _row(prod_engine).status == "prepared"
