"""SP4 最終審查 I-1、I-2：作廢或註銷被退件、卡住時的後續處理與提醒，以及折讓作廢的期別規則。

- 退回觸發的作廢被加值中心退件 → 與過了作廢期限同一條路：作廢紀錄 `withdrawn`、改開全額折讓、
  回報子專案 2；被退件的作廢不算這筆退回的有效紀錄（`has_records`）。
- 使用者的作廢、註銷被退件 → 需要處理清單 `void_rejected`；之後再作廢或開折讓就不再列。
- 作廢、註銷、折讓作廢的送出工作停止重試（`dead`）→ `void_stuck`／`allowance_void_stuck`，
  可以按「重新送出作廢」（先查詢、不重送）。
- 折讓所屬的營業稅期已申報 → 不能作廢（409 `vat_period_filed`）；申報前送出、申報後才作廢完成
  的列為 `filed_period_changed`。
"""

from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from src.modules.einvoice import adjustments
from src.modules.einvoice.periods import TAIPEI
from src.modules.einvoice.providers.base import (
    ProviderAck,
    ProviderError,
    VoidAllowanceRequest,
    VoidRequest,
)
from src.modules.einvoice.providers.simulated import SimulatedProvider
from tests.erp.einvoice.helpers import EINV, EinvUser, PinnedClock
from tests.erp.helpers import SALES_ORDERS, SALES_RETURNS, erp_ctx
from tests.prod_helpers import error

REFUSED = "模擬情境：加值中心退回這次作廢。"


def tpe(y: int, m: int, d: int, h: int = 10, minute: int = 0) -> datetime:
    return datetime(y, m, d, h, minute, tzinfo=TAIPEI).astimezone(UTC)


def attention(o: EinvUser) -> dict:
    res = o.get(f"{EINV}/attention")
    assert res.status_code == 200, res.text
    return res.json()


def items_of(data: dict, code: str) -> list[dict]:
    return [i for i in data["items"] if i["code"] == code]


def refuse(self: SimulatedProvider, req: VoidRequest) -> ProviderAck:
    raise ProviderError("rejected", "SIM_REFUSED", REFUSED)


def kill_jobs(o: EinvUser, kind: str) -> None:
    """讓送出工作停止重試（模擬重試次數用完）。"""
    with o.engine.begin() as conn:
        conn.execute(
            text("UPDATE bg_job SET status = 'dead' WHERE kind = :k AND status <> 'done'"),
            {"k": kind},
        )


def deposit_invoice(o: EinvUser) -> dict:
    order = o.sale_order()
    res = o.verb(SALES_ORDERS, order, "set_deposit", {"total": 1050})
    assert res.status_code == 200, res.text
    o.run_jobs()
    [deposit] = o.rows("SELECT * FROM sal_deposit WHERE order_id = :o", o=order)
    inv = o.invoice_of(deposit["request_id"])
    assert inv["status"] == "issued"
    return inv


def test_return_void_rejected_becomes_full_allowance(
    einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch
):
    """退回觸發的作廢被退件 → 作廢紀錄 withdrawn（保留錯誤）、改開全額折讓、回報子專案 2；
    不再列為退回卡住，也不列為作廢被退件。"""
    o = einv_owner
    PinnedClock(monkeypatch, tpe(2026, 11, 5))
    o.login()
    o.ready_einvoice()
    shipment, rid = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid)
    monkeypatch.setattr(SimulatedProvider, "void", refuse)
    ret = o.return_shipment(shipment, "1")
    [void] = o.voids_of(inv["id"])
    assert void["status"] == "queued"
    o.run_jobs()
    [void] = o.voids_of(inv["id"])
    assert (void["status"], void["last_error_code"], void["needs_query"]) == (
        "withdrawn",
        "SIM_REFUSED",
        False,
    )
    current = o.invoice(inv["id"])
    assert (current["status"], current["last_error_code"]) == ("issued", "SIM_REFUSED")
    [allowance] = o.allowances_of(inv["id"])
    assert (allowance["status"], allowance["total"], allowance["request_id"]) == (
        "issued",
        10500,
        void["request_id"],
    )
    adjusted = [j for j in o.jobs_of("einvoice.callback") if j["payload"]["op"] == "adjusted"]
    assert [(j["payload"]["result"], j["payload"]["number"]) for j in adjusted] == [
        ("allowance", allowance["allowance_number"])
    ]
    assert o.doc(SALES_RETURNS, ret)["adjustment_label"] == (
        f"已開折讓單 {allowance['allowance_number']}"
    )
    data = attention(o)
    assert items_of(data, "return_stuck") == [] and items_of(data, "void_rejected") == []
    assert data["count"] == 0


def test_rejected_void_is_not_a_record(einv_owner: EinvUser, prod_settings):
    """被退件的作廢不算退回的有效紀錄：`has_records` 為 False，需要處理清單列為退回卡住
    （之前的資料可能留下 rejected 的退回作廢）。"""
    o = einv_owner
    company = o.ready_einvoice()
    shipment, rid = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid)
    o.return_shipment(shipment, "1")
    [void] = o.voids_of(inv["id"])
    request_id = void["request_id"]
    with erp_ctx(o.engine, prod_settings, company, commit=False) as ctx:
        assert adjustments.has_records(ctx, request_id) is True
    # 舊版程式留下的狀態：作廢紀錄 rejected、發票回到已開立（略過 trigger 直接改）
    with o.engine.begin() as conn:
        conn.execute(text("SET LOCAL session_replication_role = replica"))
        conn.execute(
            text("UPDATE einvoice_void SET status = 'rejected' WHERE id = :i"), {"i": void["id"]}
        )
        conn.execute(
            text("UPDATE einvoice SET status = 'issued' WHERE id = :i"), {"i": str(inv["id"])}
        )
        conn.execute(text("DELETE FROM bg_job WHERE kind = 'einvoice.void'"))
    with erp_ctx(o.engine, prod_settings, company, commit=False) as ctx:
        assert adjustments.has_records(ctx, request_id) is False
    [stuck] = items_of(attention(o), "return_stuck")
    assert stuck["invoice_id"] == str(inv["id"])


def test_user_void_rejected_listed_until_handled(
    einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch
):
    """使用者的作廢、註銷被退件 → `void_rejected`（計入發票異常）；再作廢一次成功後不再列。
    過了作廢期限沒有送出的，下一步是改開全額折讓；開了折讓後不再列。"""
    o = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 11, 5))
    o.login()
    o.ready_einvoice()
    inv = deposit_invoice(o)
    real_void = SimulatedProvider.void
    monkeypatch.setattr(SimulatedProvider, "void", refuse)
    assert o.void_invoice(inv["id"], {"reason": "訂金退回"}).status_code == 200
    o.run_jobs()
    [void] = o.voids_of(inv["id"])
    assert (void["status"], void["last_error_code"]) == ("rejected", "SIM_REFUSED")
    data = attention(o)
    [item] = items_of(data, "void_rejected")
    assert item["invoice_id"] == str(inv["id"]) and item["number"] == inv["number"]
    assert item["title"] == f"作廢沒有完成：{REFUSED}"
    assert item["next_step"] == "確認加值中心的原因後可以再作廢一次；不能作廢的請改開全額折讓單"
    assert item["actions"] == {}
    assert data["count"] == 1
    summary = o.get(f"{EINV}/summary").json()
    assert summary["attention_count"] == 1
    # 再作廢一次成功 → 不再列
    monkeypatch.setattr(SimulatedProvider, "void", real_void)
    clk.set(tpe(2026, 11, 6), o)
    assert o.void_invoice(inv["id"], {"reason": "訂金退回"}).status_code == 200
    o.run_jobs()
    assert o.invoice(inv["id"])["status"] == "voided"
    data = attention(o)
    assert items_of(data, "void_rejected") == [] and data["count"] == 0

    # 註銷重開：期末申請、下一期才送出 → 沒有送出，請人改開全額折讓單
    clk.set(tpe(2026, 12, 31, 23, 0), o)
    other = deposit_invoice(o)
    res = o.cancel_reissue(other["id"], {"reason": "買方打錯", "corrections": {}})
    assert res.status_code == 200, res.text
    clk.set(tpe(2027, 1, 2), o)
    o.run_jobs()
    [cancel] = o.voids_of(other["id"])
    assert (cancel["status"], cancel["last_error_code"]) == ("rejected", "void_deadline_passed")
    [item] = items_of(attention(o), "void_rejected")
    assert item["invoice_id"] == str(other["id"])
    assert item["title"].startswith("註銷重開沒有完成：已經過了這張發票的作廢期限")
    assert item["next_step"] == "請在發票明細按『折讓』改開全額折讓單，再手動開立正確的發票"
    assert o.manual_allowance(other["id"], 100).status_code == 200
    assert items_of(attention(o), "void_rejected") == []


def test_void_stuck_listed_and_retried(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    """作廢送出後一直沒有確定結果、工作停止重試 → `void_stuck`（動作 retry_void）；按『重新送出
    作廢』後先查詢，加值中心已作廢就記為完成，不再送一次。"""
    o = einv_owner
    PinnedClock(monkeypatch, tpe(2026, 11, 5))
    o.login()
    o.ready_einvoice()
    inv = deposit_invoice(o)
    real_void = SimulatedProvider.void
    calls: list[str] = []

    def void_then_timeout(self: SimulatedProvider, req: VoidRequest) -> ProviderAck:
        calls.append(req.number)
        real_void(self, req)
        raise ProviderError("ambiguous", "TIMEOUT", "連線逾時，沒有收到回應")

    def query_down(self: SimulatedProvider, ref: object) -> object:
        raise ProviderError("retryable", "SIM_DOWN", "加值中心暫時無法連線")

    real_query = SimulatedProvider.query
    monkeypatch.setattr(SimulatedProvider, "void", void_then_timeout)
    monkeypatch.setattr(SimulatedProvider, "query", query_down)
    assert o.void_invoice(inv["id"], {"reason": "訂金退回"}).status_code == 200
    o.run_jobs()
    [void] = o.voids_of(inv["id"])
    assert (void["status"], void["needs_query"]) == ("issuing", True)
    # 工作還在重試：不列、也不能重新送出
    assert items_of(attention(o), "void_stuck") == []
    version = o.invoice(inv["id"])["row_version"]
    assert error(o.einv_post(f"/invoices/{inv['id']}/retry-void", version, {})) == (
        409,
        "void_status",
    )
    kill_jobs(o, "einvoice.void")
    data = attention(o)
    [item] = items_of(data, "void_stuck")
    assert item["invoice_id"] == str(inv["id"])
    assert item["title"] == (
        "作廢送出後沒有收到加值中心的確定結果，系統已經停止重試，發票停在作廢中"
    )
    assert item["actions"] == {"retry_void": True}
    assert data["count"] == 1
    detail = o.get(f"{EINV}/invoices/{inv['id']}").json()
    assert detail["actions"]["retry_void"] is True
    monkeypatch.setattr(SimulatedProvider, "void", real_void)
    monkeypatch.setattr(SimulatedProvider, "query", real_query)
    version = o.invoice(inv["id"])["row_version"]
    res = o.einv_post(f"/invoices/{inv['id']}/retry-void", version, {})
    assert res.status_code == 200, res.text
    o.run_jobs()
    [void] = o.voids_of(inv["id"])
    assert (void["status"], void["attempts"]) == ("done", 1)
    assert o.invoice(inv["id"])["status"] == "voided"
    assert calls == [inv["number"]]
    assert items_of(attention(o), "void_stuck") == []


def test_allowance_void_stuck_listed_and_retried(
    einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch
):
    """折讓作廢的工作停止重試 → `allowance_void_stuck`（動作 retry_allowance_void）；重新送出
    沿用原本的作廢原因。"""
    o = einv_owner
    PinnedClock(monkeypatch, tpe(2026, 11, 5))
    o.login()
    o.ready_einvoice()
    _s, rid = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert o.manual_allowance(inv["id"], 100).status_code == 200
    o.run_jobs()
    [row] = o.allowances_of(inv["id"])
    reasons: list[str] = []
    real = SimulatedProvider.void_allowance

    def down(self: SimulatedProvider, req: VoidAllowanceRequest) -> ProviderAck:
        raise ProviderError("retryable", "SIM_DOWN", "加值中心暫時無法連線")

    monkeypatch.setattr(SimulatedProvider, "void_allowance", down)
    assert o.void_allowance(row["id"], "折讓金額打錯").status_code == 200
    o.run_jobs()
    assert o.allowance_row(row["id"])["status"] == "void_pending"
    kill_jobs(o, "einvoice.void_allowance")
    data = attention(o)
    [item] = items_of(data, "allowance_void_stuck")
    assert (item["invoice_id"], item["allowance_id"]) == (str(inv["id"]), str(row["id"]))
    assert item["title"] == (
        f"折讓單 {row['allowance_number']}：作廢一直沒有確定結果，系統已經停止重試，"
        "折讓單停在作廢中"
    )
    assert item["actions"] == {"retry_allowance_void": True}
    assert data["count"] == 1
    [seen] = o.get(f"{EINV}/invoices/{inv['id']}").json()["allowances"]
    assert seen["actions"]["retry_void"] is True

    def track(self: SimulatedProvider, req: VoidAllowanceRequest) -> ProviderAck:
        reasons.append(req.reason)
        return real(self, req)

    monkeypatch.setattr(SimulatedProvider, "void_allowance", track)
    version = o.allowance_row(row["id"])["row_version"]
    res = o.einv_post(f"/allowances/{row['id']}/retry-void", version, {})
    assert res.status_code == 200, res.text
    o.run_jobs()
    assert o.allowance_row(row["id"])["status"] == "voided"
    assert reasons == ["折讓金額打錯"]
    assert items_of(attention(o), "allowance_void_stuck") == []
    version = o.allowance_row(row["id"])["row_version"]
    res = o.einv_post(f"/allowances/{row['id']}/retry-void", version, {})
    assert error(res) == (409, "allowance_status")


def _file(o: EinvUser, company: str, period: str, filed_at: datetime) -> None:
    with o.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO acc_vat_period (company_id, period, cycle, status, result_json,"
                " filed_on, filed_at, created_at, updated_at) VALUES (:c, :p, 'bimonthly',"
                " 'filed', '{}'::jsonb, :d, :f, :f, :f)"
            ),
            {"c": company, "p": period, "d": filed_at.date(), "f": filed_at},
        )


def test_allowance_void_in_filed_period(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    """I-2：折讓所屬的營業稅期已申報 → 作廢 409 `vat_period_filed`；申報前送出、申報後才作廢完成
    的列為 `filed_period_changed`（再次申報後不再列）。"""
    o = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 11, 5))
    o.login()
    company = o.ready_einvoice()
    _s, rid = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert o.manual_allowance(inv["id"], 100).status_code == 200
    assert o.manual_allowance(inv["id"], 200).status_code == 200
    o.run_jobs()
    first, second = o.allowances_of(inv["id"])
    assert first["period"] == "11512"

    # 第二張：申報前送出作廢，加值中心一直不通，申報之後才完成
    def down(self: SimulatedProvider, req: VoidAllowanceRequest) -> ProviderAck:
        raise ProviderError("retryable", "SIM_DOWN", "加值中心暫時無法連線")

    real = SimulatedProvider.void_allowance
    monkeypatch.setattr(SimulatedProvider, "void_allowance", down)
    assert o.void_allowance(second["id"]).status_code == 200
    o.run_jobs()
    assert o.allowance_row(second["id"])["status"] == "void_pending"

    _file(o, company, "11512", tpe(2027, 1, 10))
    clk.set(tpe(2027, 1, 12), o)
    res = o.void_allowance(first["id"])
    assert error(res) == (409, "vat_period_filed")
    body = res.json()["error"]
    assert body["detail"] == {"vat_period": "11512"}
    assert body["message"] == (
        "這張折讓單屬於115 年 11–12 月，這一期的營業稅已經申報，作廢會改變已申報的金額；"
        "要作廢請先由記帳士重新開啟這一期"
    )
    assert o.allowance_row(first["id"])["status"] == "issued"

    monkeypatch.setattr(SimulatedProvider, "void_allowance", real)
    o.make_due()
    o.run_jobs()
    assert o.allowance_row(second["id"])["status"] == "voided"
    [item] = items_of(attention(o), "filed_period_changed")
    assert (item["invoice_id"], item["allowance_id"]) == (str(inv["id"]), str(second["id"]))
    assert item["title"] == (
        f"折讓單 {second['allowance_number']}（發票 {inv['number']}）在營業稅已申報之後才作廢，"
        "已申報的 401 的退回及折讓仍包含它"
    )
    with o.engine.begin() as conn:
        conn.execute(
            text("UPDATE acc_vat_period SET filed_at = :f WHERE company_id = :c"),
            {"c": company, "f": tpe(2027, 1, 20)},
        )
    assert items_of(attention(o), "filed_period_changed") == []
    # 公司沒有啟用會計：不檢查期別
    with o.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE workspace SET modules = array_remove(modules, 'accounting') WHERE id = :c"
            ),
            {"c": company},
        )
    assert o.void_allowance(first["id"]).status_code == 200


def test_guard_rejects_allowance_and_void_edits(einv_owner: EinvUser):
    """M-1：折讓與作廢紀錄的資料庫最後防線。"""
    from sqlalchemy.exc import DBAPIError

    o = einv_owner
    o.ready_einvoice()
    _s, rid = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert o.manual_allowance(inv["id"], 100).status_code == 200
    o.run_jobs()
    [row] = o.allowances_of(inv["id"])
    dep = deposit_invoice(o)
    assert o.void_invoice(dep["id"], {"reason": "訂金退回"}).status_code == 200
    o.run_jobs()
    [void] = o.voids_of(dep["id"])
    assert void["status"] == "done"
    bad = [
        ("UPDATE einvoice_allowance SET amount = amount + 1 WHERE id = :a", "折讓單建立後不能修改"),
        ("UPDATE einvoice_allowance SET invoice_id = :d WHERE id = :a", "折讓單建立後不能修改"),
        ("UPDATE einvoice_allowance SET issued_at = now() WHERE id = :a", "開立時間"),
        ("UPDATE einvoice_allowance SET status = 'queued' WHERE id = :a", "不能退回尚未開立"),
        ("UPDATE einvoice_allowance_line SET amount = 1 WHERE allowance_id = :a", "明細不能修改"),
        (
            "INSERT INTO einvoice_allowance_line (allowance_id, seq, description, qty,"
            " unit_price_minor, amount, tax, tax_type) VALUES (:a, 9, 'x', 1, 100, 1, 0, '1')",
            "不能新增明細",
        ),
        ("UPDATE einvoice_void SET reason = 'x' WHERE id = :v", "建立後不能修改"),
        ("UPDATE einvoice_void SET status = 'queued' WHERE id = :v", "不能再改變狀態"),
        ("UPDATE einvoice_void SET done_at = now() WHERE id = :v", "完成時間"),
    ]
    params = {"a": str(row["id"]), "d": str(dep["id"]), "v": str(void["id"])}
    for sql, message in bad:
        with pytest.raises(DBAPIError, match=message), o.engine.begin() as conn:
            conn.execute(text(sql), params)
    # 送出狀態的欄位不受限制
    with o.engine.begin() as conn:
        conn.execute(
            text("UPDATE einvoice_allowance SET store_checked_at = now() WHERE id = :a"), params
        )
        conn.execute(text("UPDATE einvoice_void SET attempts = attempts WHERE id = :v"), params)
