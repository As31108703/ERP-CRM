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
    # 撥款資料已更新：要先更新草稿才能確認開立（修正回合 1 M-1）
    assert detail["actions"]["issue_draft"] is False
    res = _issue_draft(o, draft["id"], {**BUYER, "buyer_tax_id": "12345675"})
    assert error(res) == (409, "settlement_outdated")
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


def test_refresh_keeps_reminders_with_same_label(einv_owner: EinvUser):
    """修正回合 1 M-3：同名的平台加值中心項目各自一筆提醒，更新草稿時依（名稱, 同名序號）對應。"""
    o = einv_owner
    _v1, draft = _momo_draft(
        o,
        [
            ("代收金額", 1050, "system"),
            ("點數", 100, "platform_value_center"),
            ("點數", 200, "platform_value_center"),
        ],
    )
    rows = o.rows("SELECT label, amount FROM einvoice_platform_reminder ORDER BY amount")
    assert [(r["label"], r["amount"]) for r in rows] == [("點數", 100), ("點數", 200)]
    momo = _request(o)["content"]["channel_account_id"]
    split = [
        ("代收金額", 1050, "system"),
        ("點數", 150, "platform_value_center"),
        ("點數", 200, "platform_value_center"),
        ("點數", 50, "platform_value_center"),
    ]
    v2 = o.ingest_payout(_monthly(momo, "H101-202611", split))
    assert o.payout_verb(v2, "redo", {}).status_code == 200
    res = o.post(f"{INVOICES}/{draft['id']}/refresh-draft", {}, record_version=draft["row_version"])
    assert res.status_code == 200, res.text
    items = o.ok(o.get(f"{EINV}/platform-reminders"))["items"]
    assert sorted(i["amount"] for i in items) == [50, 150, 200]
    assert len(o.rows("SELECT id FROM einvoice_platform_reminder")) == 3


def test_platform_invoice_void_and_reissue_callbacks(einv_owner: EinvUser):
    """裁定 T7-c3：作廢彙總發票回呼子專案 2 清掉請求的號碼；註銷重開時舊號碼的作廢回呼不會蓋掉
    新號碼（不論先後）。修正回合 1 I-2：被退回的彙總發票不能拿掉統編。"""
    o = einv_owner
    _v1, draft = _momo_draft(o, [("代收金額", 1050, "system")])
    # 統編 00000000：模擬加值中心退回 → 修正時不能拿掉統編
    res = _issue_draft(o, draft["id"], {**BUYER, "buyer_tax_id": "00000000"})
    assert res.status_code == 200, res.text
    o.run_jobs()
    rejected = o.invoice(draft["id"])
    assert rejected["status"] == "rejected"
    path = f"{INVOICES}/{draft['id']}"
    res = o.patch(path, {"buyer_tax_id": None}, record_version=rejected["row_version"])
    assert error(res) == (422, "draft_buyer_required")
    res = o.patch(path, {"buyer_tax_id": "12345675"}, record_version=rejected["row_version"])
    assert res.status_code == 200, res.text
    o.run_jobs()
    issued = o.invoice(draft["id"])
    assert issued["status"] == "issued"
    request = _request(o)
    assert (request["status"], request["invoice_no"]) == ("done", issued["number"])

    # 註銷重開：新號碼開出後，舊號碼的作廢回呼不清掉新號碼
    res = o.cancel_reissue(
        draft["id"],
        {"reason": "名稱打錯", "buyer_contacted": True, "corrections": {"buyer_name": "平台"}},
    )
    assert res.status_code == 200, res.text
    o.run_jobs()
    new = o.invoice(o.invoice(draft["id"])["reissued_to_id"])
    assert new["status"] == "issued" and new["number"] != issued["number"]
    request = _request(o)
    assert (request["status"], request["invoice_no"]) == ("done", new["number"])
    _late_voided(o, request["id"], issued["number"])
    assert _request(o)["invoice_no"] == new["number"]

    # 作廢：請求回到已接手、沒有號碼
    res = o.void_invoice(new["id"], {"reason": "開錯月份", "buyer_contacted": True})
    assert res.status_code == 200, res.text
    o.run_jobs()
    assert o.invoice(new["id"])["status"] == "voided"
    request = _request(o)
    assert (request["status"], request["invoice_no"], request["invoice_date"]) == (
        "accepted",
        None,
        None,
    )


def _late_voided(o: EinvUser, request_id: int, number: str) -> None:
    """以系統身分晚到的 `sales.invoice_voided` 回呼（與背景工作相同的命令）。"""
    import uuid as _uuid

    from src.modules.einvoice import jobs as einv_jobs
    from src.platform import pipeline

    assert o.company_id is not None
    pipeline.run_system(
        o.engine,
        o.app_settings,
        company_id=_uuid.UUID(o.company_id),
        action="sales.invoice_voided",
        handler=einv_jobs._callback_handler("voided"),
        payload={"request_id": request_id, "invoice_no": number},
        key=_uuid.uuid4().hex,
    )


def _rebuild(o: EinvUser, request_id: int) -> Any:
    return o.post(f"{EINV}/platform-requests/{request_id}/rebuild-draft", {})


def _attention_item(o: EinvUser, code: str) -> dict[str, Any]:
    [item] = [i for i in o.ok(o.get(f"{EINV}/attention"))["items"] if i["code"] == code]
    return item


def test_rebuild_after_void(einv_owner: EinvUser):
    """T13 c1：彙總發票作廢、這個月沒有有效發票 → 需要處理有「重建彙總發票草稿」，依目前的
    結算單據重建草稿。"""
    o = einv_owner
    _v1, draft = _momo_draft(o, [("代收金額", 1050, "system")])
    request = _request(o)
    # 還有有效的草稿：不能重建
    assert error(_rebuild(o, request["id"])) == (409, "invoice_status")
    res = _issue_draft(o, draft["id"], {**BUYER, "buyer_tax_id": "12345675"})
    assert res.status_code == 200, res.text
    o.run_jobs()
    res = o.void_invoice(draft["id"], {"reason": "開錯月份", "buyer_contacted": True})
    assert res.status_code == 200, res.text
    o.run_jobs()
    item = _attention_item(o, "platform_voided")
    assert (item["request_id"], item["actions"]) == (request["id"], {"rebuild_draft": True})
    assert item["next_step"].startswith("按『重建彙總發票草稿』")
    res = _rebuild(o, request["id"])
    assert res.status_code == 200, res.text
    new_id = res.json()["result"]
    assert new_id != str(draft["id"])
    fresh = o.invoice(new_id)
    assert (fresh["status"], fresh["total_amount"], fresh["request_id"]) == (
        "draft",
        1050,
        request["id"],
    )
    codes = [i["code"] for i in o.ok(o.get(f"{EINV}/attention"))["items"]]
    assert "platform_voided" not in codes and "draft_waiting" in codes
    # 已經有新的草稿：不能再重建
    assert error(_rebuild(o, request["id"])) == (409, "invoice_status")
    [audit] = o.rows("SELECT * FROM audit_log WHERE event = 'einvoice.draft.rebuild'")
    assert audit["changes"]["rebuilt_request_id"] == request["id"]
    # 不是這家公司的請求、或不是數字
    assert error(_rebuild(o, request["id"] + 999)) == (404, "doc_missing")
    assert error(o.post(f"{EINV}/platform-requests/abc/rebuild-draft", {})) == (404, "doc_missing")


def test_rebuild_after_withdrawn_with_new_settlement(einv_owner: EinvUser):
    """T13 c1：更新撥款資料讓草稿撤回後又有新的撥款資料 → 重建依最新的撥款資料。"""
    o = einv_owner
    _v1, draft = _momo_draft(
        o, [("代收金額", 1050, "system"), ("點數", 100, "platform_value_center")]
    )
    request = _request(o)
    momo = request["content"]["channel_account_id"]
    # 第二版全部由平台加值中心開立：更新草稿後撤回
    v2 = o.ingest_payout(_monthly(momo, "H101-202611", [("點數", 300, "platform_value_center")]))
    assert o.payout_verb(v2, "redo", {}).status_code == 200
    res = o.post(f"{INVOICES}/{draft['id']}/refresh-draft", {}, record_version=draft["row_version"])
    assert res.status_code == 200, res.text
    assert o.invoice(draft["id"])["status"] == "withdrawn"
    # 撥款資料沒有再更新：沒有可以重建的
    assert error(_rebuild(o, request["id"])) == (409, "draft_up_to_date")
    # 第三版又有系統開立的金額
    split = [("代收金額", 2100, "system"), ("點數", 50, "platform_value_center")]
    v3 = o.ingest_payout(_monthly(momo, "H101-202611", split))
    assert o.payout_verb(v3, "redo", {}).status_code == 200
    item = _attention_item(o, "settlement_unapplied")
    assert item["request_id"] == request["id"] and item["actions"] == {"rebuild_draft": True}
    res = _rebuild(o, request["id"])
    assert res.status_code == 200, res.text
    fresh = o.invoice(res.json()["result"])
    assert (fresh["status"], fresh["total_amount"]) == ("draft", 2100)
    [settlement] = o.rows("SELECT * FROM acc_channel_settlement")
    assert str(settlement["payout_statement_id"]) == v3
    [reminder] = o.ok(o.get(f"{EINV}/platform-reminders"))["items"]
    assert (reminder["label"], reminder["amount"]) == ("點數", 50)
    codes = [i["code"] for i in o.ok(o.get(f"{EINV}/attention"))["items"]]
    assert "settlement_unapplied" not in codes and "draft_waiting" in codes


def test_rebuild_all_value_center_resolves_request(einv_owner: EinvUser):
    """T13 RR-M2：作廢後重建，新的撥款資料全部由平台加值中心開立 → 只更新提醒、請求標為完成，
    需要處理不再列「已作廢」，也不能再重建。"""
    o = einv_owner
    _v1, draft = _momo_draft(o, [("代收金額", 1050, "system")])
    request = _request(o)
    momo = request["content"]["channel_account_id"]
    res = _issue_draft(o, draft["id"], {**BUYER, "buyer_tax_id": "12345675"})
    assert res.status_code == 200, res.text
    o.run_jobs()
    res = o.void_invoice(draft["id"], {"reason": "開錯月份", "buyer_contacted": True})
    assert res.status_code == 200, res.text
    o.run_jobs()
    v2 = o.ingest_payout(_monthly(momo, "H101-202611", [("點數", 300, "platform_value_center")]))
    assert o.payout_verb(v2, "redo", {}).status_code == 200
    assert _attention_item(o, "platform_voided")["actions"] == {"rebuild_draft": True}
    res = _rebuild(o, request["id"])
    assert res.status_code == 200, res.text
    assert res.json()["result"] == str(request["id"])
    fresh = _request(o)
    assert (fresh["status"], fresh["invoice_no"]) == ("done", None)
    [reminder] = o.ok(o.get(f"{EINV}/platform-reminders"))["items"]
    assert (reminder["label"], reminder["amount"]) == ("點數", 300)
    codes = [i["code"] for i in o.ok(o.get(f"{EINV}/attention"))["items"]]
    assert "platform_voided" not in codes and "settlement_unapplied" not in codes
    assert error(_rebuild(o, request["id"])) == (409, "draft_up_to_date")
    [audit] = o.rows("SELECT * FROM audit_log WHERE event = 'einvoice.draft.rebuild'")
    assert audit["changes"]["request_status"] == {"from": "accepted", "to": "done"}
