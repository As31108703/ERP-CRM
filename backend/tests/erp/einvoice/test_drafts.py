"""通路彙總發票草稿、平台加值中心提醒與依最新撥款資料更新草稿（Task 7，裁定 R-6、R-11、R-34）。"""

from datetime import date
from typing import Any

import pytest
from sqlalchemy import Engine

from src.config.settings import Settings
from tests.erp.accounting.closing_helpers import NOV, pin_clock
from tests.erp.accounting.helpers import CHANNEL_SETTLEMENTS, OPENING, channel_shipments
from tests.erp.einvoice.helpers import EINV, EinvUser
from tests.erp.helpers import CHANNELS
from tests.prod_helpers import error

NOV10 = date(2026, 11, 10)
INVOICES = f"{EINV}/invoices"
BUYER = {"buyer_name": "平台公司", "buyer_address": "臺北市松山區民生東路 1 號"}


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_clock(monkeypatch)  # 2027-01-10：11、12 月都已經結束


def _books(o: EinvUser) -> str:
    company = o.ready_einvoice()
    o.set_opening("2026-11-01")
    assert o.post(f"{OPENING}/skip", {}).status_code == 200
    return company


def _channel(o: EinvUser, kind: str, name: str) -> str:
    return o.create_doc(CHANNELS, {"kind": kind, "display_name": name, "external_shop_id": name})


def _monthly(channel: str, key: str, split: list[tuple[str, int, str]]) -> dict[str, Any]:
    return {
        "channel_account_id": channel,
        "kind": "monthly_settlement",
        "statement_key": key,
        "period_from": "2026-11-01",
        "period_to": "2026-11-30",
        "net_amount": 0,
        "lines": [],
        "invoice_split": [
            {"label": label, "amount": amount, "issue_via": via} for label, amount, via in split
        ],
    }


def _request(o: EinvUser) -> dict[str, Any]:
    [request] = o.rows("SELECT * FROM evt_invoice_request WHERE kind = 'platform_periodic'")
    return request


def _issue_draft(o: EinvUser, invoice_id: Any, body: dict[str, Any]) -> Any:
    version = o.invoice(invoice_id)["row_version"]
    return o.post(f"{INVOICES}/{invoice_id}/issue-draft", body, record_version=version)


def _momo_draft(o: EinvUser, split: list[tuple[str, int, str]]) -> tuple[str, dict[str, Any]]:
    _books(o)
    momo = _channel(o, "momo_store", "momo 好客店")
    statement = o.ingest_payout(_monthly(momo, "H101-202611", split))
    assert o.payout_verb(statement, "confirm", {}).status_code == 200
    request = _request(o)
    return statement, o.invoice_of(request["id"])


def test_shopee_monthly_draft_and_issue(
    einv_owner: EinvUser, prod_engine: Engine, prod_settings: Settings
):
    o = einv_owner
    company = _books(o)
    shopee = _channel(o, "shopee", "蝦皮")
    channel_shipments(prod_engine, prod_settings, company, shopee, [("S-1", 1050)], NOV10)
    channel_shipments(prod_engine, prod_settings, company, shopee, [("S-2", 2100)], NOV10)
    # 蝦皮代收轉付：產生上月彙總發票請求（子專案 3 的命令）
    o.create_doc(CHANNEL_SETTLEMENTS, {"channel_account_id": shopee, "yyyymm": NOV})
    request = _request(o)
    assert request["status"] == "accepted"
    draft = o.invoice_of(request["id"])
    assert (draft["status"], draft["kind"], draft["buyer_tax_id"]) == ("draft", "b2b", "56801904")
    assert draft["total_amount"] == request["content"]["total"] == 3150
    assert (draft["sales_amount"], draft["tax_amount"]) == (3000, 150)
    assert draft["remark"] == f"對帳號碼 monthly:{shopee}:202611"
    assert (draft["request_kind"], draft["source_kind"]) == (
        "platform_periodic",
        "channel_settlement",
    )
    [line] = o.lines_of(draft["id"])
    assert (line["description"], line["amount"], line["unit_price_minor"]) == (
        "代收金額",
        3000,
        300000,
    )
    # 草稿不送出、不發事件
    assert o.jobs_of("einvoice.issue") == []
    assert o.events_of("invoice.issued") == []
    detail = o.ok(o.get(f"{INVOICES}/{draft['id']}"))
    assert detail["status_label"] == "待確認" and detail["actions"]["issue_draft"] is True
    assert detail["actions"]["refresh_draft"] is False and detail["warnings"] == []

    # 有統編的發票要有買方名稱與地址或 Email（與組發票同一個規則）
    assert error(_issue_draft(o, draft["id"], {})) == (422, "b2b_delivery_missing")
    # 設定不是 live
    o.set_einvoice(status="testing")
    assert error(_issue_draft(o, draft["id"], BUYER)) == (409, "einvoice_not_live")
    o.set_einvoice(status="live", auto_issue=False)  # 暫停自動開立不影響明確確認
    res = _issue_draft(o, draft["id"], {**BUYER, "remark": "11 月代收轉付"})
    assert res.status_code == 200, res.text
    queued = o.invoice(draft["id"])
    assert (queued["status"], queued["held_reason"], queued["remark"]) == (
        "queued",
        None,
        "11 月代收轉付",
    )
    o.run_jobs()
    issued = o.invoice(draft["id"])
    assert issued["status"] == "issued" and issued["number"] is not None
    [event] = o.events_of("invoice.issued")
    assert event["payload"]["request_kind"] == "platform_periodic"
    # 子專案 2 記下請求的號碼（子專案 3 的營業稅差異說明以它判斷已開給平台）
    request = _request(o)
    assert (request["status"], request["invoice_no"]) == ("done", issued["number"])
    # 已開出的不能再確認
    assert error(_issue_draft(o, draft["id"], BUYER)) == (409, "invoice_status")


def test_platform_value_center_reminder(einv_owner: EinvUser):
    o = einv_owner
    split = [
        ("代收金額", 100000, "system"),
        ("mo 點折抵", 300, "platform_value_center"),
        ("抵用券", 200, "system"),
    ]
    _statement, draft = _momo_draft(o, split)
    assert (draft["status"], draft["kind"], draft["buyer_tax_id"]) == ("draft", "b2b", None)
    assert draft["total_amount"] == 100200
    assert [line["description"] for line in o.lines_of(draft["id"])] == ["代收金額", "抵用券"]
    assert draft["remark"] == "對帳號碼 H101-202611"
    [reminder] = o.rows("SELECT * FROM einvoice_platform_reminder")
    assert (reminder["label"], reminder["amount"], reminder["status"]) == ("mo 點折抵", 300, "open")
    items = o.ok(o.get(f"{EINV}/platform-reminders?status=open"))["items"]
    [item] = items
    assert "請到momo加值中心開立" in item["text"] and "300 元" in item["text"]
    assert item["text"] == (
        "請到momo加值中心開立『mo 點折抵』300 元的發票給momo，開完後在這裡登錄號碼"
    )
    assert (item["request_id"], item["source_doc_no"]) == (
        draft["request_id"],
        "momo 好客店 2026/11 月結",
    )
    assert o.ok(o.get(f"{EINV}/platform-reminders?status=registered"))["items"] == []
    assert error(o.get(f"{EINV}/platform-reminders?status=x")) == (422, "query_invalid")


def test_all_value_center_creates_no_draft(einv_owner: EinvUser):
    o = einv_owner
    _books(o)
    momo = _channel(o, "momo_store", "momo 好客店")
    split = [("mo 點折抵", 300, "platform_value_center")]
    statement = o.ingest_payout(_monthly(momo, "H101-202611", split))
    assert o.payout_verb(statement, "confirm", {}).status_code == 200
    request = _request(o)
    assert request["status"] == "accepted"
    assert o.invoices_of(request["id"]) == []
    assert len(o.rows("SELECT * FROM einvoice_platform_reminder")) == 1


def test_draft_requires_buyer(einv_owner: EinvUser):
    o = einv_owner
    _statement, draft = _momo_draft(o, [("代收金額", 1050, "system")])
    assert draft["buyer_tax_id"] is None
    res = _issue_draft(o, draft["id"], BUYER)
    assert error(res) == (422, "draft_buyer_required")
    assert res.json()["error"]["message"] == "請填入要開給的平台統一編號"
    res = _issue_draft(o, draft["id"], {**BUYER, "buyer_tax_id": "12345678"})
    assert error(res) == (422, "buyer_tax_id_invalid")
    res = _issue_draft(o, draft["id"], {**BUYER, "buyer_tax_id": "12345675"})
    assert res.status_code == 200, res.text
    o.run_jobs()
    issued = o.invoice(draft["id"])
    assert (issued["status"], issued["buyer_tax_id"]) == ("issued", "12345675")


def test_refresh_draft_after_redo(einv_owner: EinvUser):
    o = einv_owner
    v1, draft = _momo_draft(
        o, [("代收金額", 1050, "system"), ("mo 點折抵", 300, "platform_value_center")]
    )
    request = _request(o)
    path = f"{INVOICES}/{draft['id']}/refresh-draft"
    # 還是最新的
    res = o.post(path, {}, record_version=draft["row_version"])
    assert error(res) == (409, "draft_up_to_date")
    momo = request["content"]["channel_account_id"]
    split = [
        ("代收金額", 2100, "system"),
        ("抵用券", -105, "system"),
        ("點數", 200, "platform_value_center"),
    ]
    v2 = o.ingest_payout(_monthly(momo, "H101-202611", split))
    assert o.payout_verb(v2, "redo", {}).status_code == 200
    detail = o.ok(o.get(f"{INVOICES}/{draft['id']}"))
    assert detail["actions"]["refresh_draft"] is True
    assert {"code": "settlement_outdated", "label": detail["warnings"][0]["label"]} in detail[
        "warnings"
    ]
    res = o.post(path, {}, record_version=draft["row_version"])
    assert res.status_code == 200, res.text
    fresh = o.invoice(draft["id"])
    assert fresh["status"] == "draft" and fresh["total_amount"] == 1995
    assert (fresh["sales_amount"], fresh["tax_amount"]) == (1900, 95)
    # 負數列併入同稅別的列（裁定 R-12）
    [line] = o.lines_of(draft["id"])
    assert (line["description"], line["amount"]) == ("代收金額", 1900)
    [settlement] = o.rows("SELECT * FROM acc_channel_settlement")
    assert settlement["total"] == 2195 and str(settlement["payout_statement_id"]) == v2
    # 發票請求本身不改
    assert _request(o)["content"]["total"] == 1050
    reminders = {
        r["label"]: (r["amount"], r["status"])
        for r in o.rows("SELECT * FROM einvoice_platform_reminder")
    }
    assert reminders == {"mo 點折抵": (0, "open"), "點數": (200, "open")}
    [item] = o.ok(o.get(f"{EINV}/platform-reminders"))["items"]
    assert item["label"] == "點數"
    [audit] = o.rows("SELECT * FROM audit_log WHERE event = 'einvoice.draft.refresh'")
    assert audit["changes"]["refreshed_from_statement_id"] == v2
    detail = o.ok(o.get(f"{INVOICES}/{draft['id']}"))
    assert detail["actions"]["refresh_draft"] is False and detail["warnings"] == []
    assert v1 != v2
    # 開出之後不能再更新草稿
    res = _issue_draft(o, draft["id"], {**BUYER, "buyer_tax_id": "12345675"})
    assert res.status_code == 200, res.text
    res = o.post(path, {}, record_version=o.invoice(draft["id"])["row_version"])
    assert error(res) == (409, "invoice_status")
