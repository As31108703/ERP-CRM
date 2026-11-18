"""發票清單、明細與驗證 API（Task 7）。"""

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from src.modules.einvoice.periods import TAIPEI
from src.modules.einvoice.providers import simulated
from src.modules.einvoice.providers.simulated import SimulatedProvider
from src.modules.einvoice.views import carrier_mask
from tests.erp.einvoice.helpers import EINV, EinvUser, PinnedClock
from tests.erp.helpers import add_member
from tests.prod_helpers import TAX_IDS, error

INVOICES = f"{EINV}/invoices"
MSG_PREVIOUS = "這張發票是上一期的，不能作廢，系統會改開一張全額折讓單"


def tpe(y: int, m: int, d: int, h: int = 10) -> datetime:
    return datetime(y, m, d, h, 0, tzinfo=TAIPEI).astimezone(UTC)


def _manual(o: EinvUser, **fields: Any) -> str:
    body = {
        "price_includes_tax": True,
        "lines": [{"description": "維修", "qty": "1", "unit_price_minor": 105000}],
        "carrier_type": "3J0002",
        "carrier_id": "/ABC1234",
        **fields,
    }
    invoice_id = o.create_doc(INVOICES, body)
    o.run_jobs()
    assert o.invoice(invoice_id)["status"] == "issued"
    return invoice_id


def _next_period(o: EinvUser, period: str) -> None:
    """模擬加值中心每期都從 ZZ00000000 配號，跨期會撞到上一期的號碼（既有限制，見 Task 7 報告）：
    測試裡讓新的一期從 ZZ00000100 開始。"""
    assert o.company_id is not None
    simulated._STATE.next_no[(uuid.UUID(o.company_id), period)] = 100


def _list(o: EinvUser, query: str = "") -> dict[str, Any]:
    return o.ok(o.get(f"{INVOICES}{query}"))


def test_carrier_mask():
    assert carrier_mask("3J0002", "/ABC1234") == "/AB•••••"
    assert carrier_mask("vendor", None) is None
    assert carrier_mask("3J0002", "/A") == "/A"


def test_list_default_period_and_filters(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    o = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 9, 15))
    o.login()
    o.ready_einvoice()
    sep = _manual(
        o,
        carrier_type=None,
        carrier_id=None,
        buyer_tax_id=TAX_IDS[1],
        buyer_name="乙公司",
        buyer_address="臺北市信義路 1 號",
    )
    clk.set(tpe(2026, 11, 20), o)
    _next_period(o, "11512")
    _shipment, rid = o.sell()
    o.run_jobs()
    nov = o.invoice_of(rid)
    # 預設本期（11512）：只有 11 月那張
    data = _list(o)
    [item] = data["items"]
    assert data["next_cursor"] is None
    assert item["id"] == str(nov["id"]) and item["number"] == nov["number"]
    assert (item["buyer_label"], item["total_amount"], item["status"]) == (
        "消費者",
        10500,
        "issued",
    )
    assert item["status_label"] == "已開立" and item["allowance_total"] == 0
    assert item["source"] == {
        "kind": "shipment",
        "id": str(nov["source_id"]),
        "doc_no": nov["source_doc_no"],
    }
    assert item["deadline_at"] is not None and item["simulated"] is False
    # 9 月那張在 11510
    [old] = _list(o, "?period=11510")["items"]
    assert (old["id"], old["buyer_label"], old["source"]) == (sep, "乙公司", None)
    # q：號碼、買方統編、來源單號
    sep_number = o.invoice(sep)["number"]
    assert [i["id"] for i in _list(o, f"?period=11510&q={sep_number}")["items"]] == [sep]
    assert [i["id"] for i in _list(o, f"?period=11510&q={TAX_IDS[1]}")["items"]] == [sep]
    doc_no = nov["source_doc_no"]
    assert [i["id"] for i in _list(o, f"?q={doc_no}")["items"]] == [str(nov["id"])]
    assert _list(o, "?q=XX99999999")["items"] == []
    # 篩選
    assert _list(o, "?kind=b2b")["items"] == []
    assert len(_list(o, "?period=11510&kind=b2b&origin=system&status=issued")["items"]) == 1
    assert _list(o, "?status=voided")["items"] == []
    # 還沒開出的發票以建立時間落在本期列出；分頁
    o.set_einvoice(status="testing")
    clk.set(tpe(2026, 11, 21), o)
    o.sell()
    page = _list(o, "?limit=1")
    assert len(page["items"]) == 1 and page["items"][0]["status"] == "queued"
    assert page["items"][0]["status_label"] == "發票功能尚未啟用"
    rest = _list(o, f"?limit=1&cursor={page['next_cursor']}")
    assert [i["id"] for i in rest["items"]] == [str(nov["id"])] and rest["next_cursor"] is None
    for bad in ("?period=11511", "?status=x", "?kind=b2x", "?limit=0", "?limit=201"):
        assert error(o.get(f"{INVOICES}{bad}")) == (422, "query_invalid")
    assert error(o.get(f"{INVOICES}?cursor=abc")) == (422, "cursor_invalid")


def test_detail_actions_and_mask(
    einv_owner: EinvUser,
    erp_app: TestClient,
    prod_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
):
    o = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 9, 15))
    o.login()
    company = o.ready_einvoice()
    old = _manual(o)
    clk.set(tpe(2026, 11, 20), o)
    _next_period(o, "11512")
    current = _manual(o)
    _shipment, rid = o.sell()
    o.run_jobs()
    sale = o.invoice_of(rid)

    detail = o.ok(o.get(f"{INVOICES}/{old}"))
    inv = o.invoice(old)
    assert (detail["kind"], detail["period"], detail["number"]) == ("b2c", "11510", inv["number"])
    assert detail["random_number"] == inv["random_number"] and detail["row_version"] >= 1
    assert detail["carrier"] == {"type_label": "手機條碼", "masked": "/AB•••••"}
    assert "/ABC1234" not in str(detail) and inv["carrier_id_enc"] not in str(detail)
    assert detail["tax_type_label"] == "應稅" and detail["print_mark"] is False
    assert detail["amounts"]["total_amount"] == 1050
    assert (detail["amounts"]["net"], detail["amounts"]["tax"]) == (1000, 50)
    [line] = detail["lines"]
    assert (line["description"], line["qty"], line["amount"]) == ("維修", "1", 1050)
    assert detail["allowances"] == [] and detail["voids"] == []
    assert detail["reissued_from"] is None and detail["last_error"] is None
    actions = detail["actions"]
    assert actions["void"] == {"allowed": True, "mode": "allowance", "explanation": MSG_PREVIOUS}
    assert actions["cancel_reissue"] == {"allowed": False, "explanation": MSG_PREVIOUS}
    assert actions["allowance"] == {"allowed": True, "remaining": 1050}
    assert (actions["retry"], actions["fix"], actions["issue_draft"]) == (False, False, False)
    assert actions["proof_pdf"] is False

    now = o.ok(o.get(f"{INVOICES}/{current}"))["actions"]
    assert now["void"]["mode"] == "void" and now["void"]["allowed"] is True
    assert now["cancel_reissue"]["allowed"] is True
    from_shipment = o.ok(o.get(f"{INVOICES}/{sale['id']}"))["actions"]["void"]
    assert (from_shipment["allowed"], from_shipment["mode"]) == (False, None)
    assert sale["source_doc_no"] in from_shipment["explanation"]

    # 折讓後：明細列出折讓，已折讓金額計入清單
    assert o.manual_allowance(old, 105).status_code == 200
    o.run_jobs()
    detail = o.ok(o.get(f"{INVOICES}/{old}"))
    [allowance] = detail["allowances"]
    assert (allowance["status"], allowance["status_label"], allowance["total"]) == (
        "issued",
        "已開立",
        105,
    )
    assert allowance["actions"] == {"void": True, "resolve_issue": False, "resolve_void": False}
    assert detail["allowance_total"] == 105
    assert detail["actions"]["allowance"]["remaining"] == 945

    # 業務角色：看得到，但不能作廢或折讓
    sales = EinvUser(erp_app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, company, "sales")
    seen = sales.ok(sales.get(f"{INVOICES}/{old}"))["actions"]
    assert seen["void"]["allowed"] is False and seen["void"]["mode"] == "allowance"
    assert seen["allowance"]["allowed"] is False
    assert seen["cancel_reissue"]["allowed"] is False

    # 另一家公司的 id
    other = EinvUser(erp_app.app, prod_engine, "other@example.com")
    other.ready(tax_id=TAX_IDS[2])
    assert error(other.get(f"{INVOICES}/{old}")) == (404, "doc_missing")
    assert error(o.get(f"{INVOICES}/not-a-uuid")) == (404, "doc_missing")


def test_verify_endpoint(
    einv_owner: EinvUser,
    erp_app: TestClient,
    prod_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
):
    o = einv_owner
    company = o.ready_einvoice()
    calls: list[str] = []
    original = SimulatedProvider.verify_mobile_barcode

    def counted(self: SimulatedProvider, code: str) -> bool | None:
        calls.append(code)
        return original(self, code)

    monkeypatch.setattr(SimulatedProvider, "verify_mobile_barcode", counted)
    path = f"{EINV}/verify"
    res = o.ok(o.post(path, {"kind": "mobile_barcode", "code": "/AB12"}))
    assert res == {"valid": False, "message": "手機條碼是 8 碼、以 / 開頭"}
    assert calls == []
    assert o.ok(o.post(path, {"kind": "mobile_barcode", "code": "/ABC1234"})) == {
        "valid": True,
        "message": None,
    }
    assert calls == ["/ABC1234"]
    assert o.ok(o.post(path, {"kind": "love_code", "code": "12"})) == {
        "valid": False,
        "message": "捐贈碼是 3 到 7 位數字",
    }
    assert o.ok(o.post(path, {"kind": "love_code", "code": "168001"}))["valid"] is True
    assert error(o.post(path, {"kind": "x", "code": "1"})) == (422, "payload_invalid")
    # 不是命令：不寫稽核
    assert o.rows("SELECT * FROM audit_log WHERE event LIKE 'einvoice.verify%'") == []
    # 設定還沒完成：不問加值中心
    o.set_einvoice(status="not_configured")
    assert o.ok(o.post(path, {"kind": "mobile_barcode", "code": "/ABC1234"}))["valid"] is None
    assert calls == ["/ABC1234"]
    o.set_einvoice(status="live")
    # 業務可以驗證，倉管不行
    sales = EinvUser(erp_app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, company, "sales")
    assert sales.post(path, {"kind": "love_code", "code": "168001"}).status_code == 200
    keeper = EinvUser(erp_app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, company, "warehouse")
    assert keeper.post(path, {"kind": "love_code", "code": "168001"}).status_code == 403
