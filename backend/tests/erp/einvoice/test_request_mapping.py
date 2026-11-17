"""請求 → 發票（Task 3）：訂金扣抵、交付方式、課稅別、B2B／B2C 金額、負數調整列。"""

import uuid
from typing import Any

import pytest

from src.config.settings import Settings
from src.core import clock
from src.modules.einvoice.entity import CARRIER_POLICY_VENDOR, EinvoiceSettingRow
from src.modules.einvoice.request_mapping import (
    MSG_DELIVERY,
    MSG_NPOBAN,
    Rejected,
    invoice_amounts,
    net_lines,
    resolve_delivery,
    resolve_tax_type,
)
from src.platform import secretbox
from tests.erp.einvoice.helpers import EinvUser
from tests.erp.helpers import SALES_ORDERS


def _setting(**fields: Any) -> EinvoiceSettingRow:
    values: dict[str, Any] = {"default_carrier_policy": CARRIER_POLICY_VENDOR, **fields}
    return EinvoiceSettingRow(company_id=uuid.uuid4(), updated_at=clock.utcnow(), **values)


def _line(tax_type: str, amount: int, item: bool = True) -> dict[str, Any]:
    return {
        "item_id": str(uuid.uuid4()) if item else None,
        "description": "商品" if item else "平台折扣",
        "qty": "1",
        "unit_price_minor": amount * 100,
        "tax_type": tax_type,
        "amount": amount,
    }


def _rejected(fn: Any, *args: Any, **kwargs: Any) -> Rejected:
    with pytest.raises(Rejected) as info:
        fn(*args, **kwargs)
    return info.value


def test_deposit_deduction_lines(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice()
    order = o.sale_order([500000, 550000], buyer={"email": "buyer@example.com"})
    res = o.verb(SALES_ORDERS, order, "set_deposit", {"total": 1050})
    assert res.status_code == 200, res.text
    o.run_jobs()
    [deposit] = o.rows("SELECT * FROM sal_deposit")
    assert (deposit["status"], deposit["invoice_no"]) == ("issued", "ZZ00000000")
    deposit_inv = o.invoice_of(deposit["request_id"])
    assert (deposit_inv["request_kind"], deposit_inv["total_amount"]) == ("deposit", 1050)
    shipment = o.ship(order)
    [row] = o.rows("SELECT sale_request_id FROM sal_shipment WHERE id = :s", s=shipment)
    inv = o.invoice_of(int(row["sale_request_id"]))
    assert inv["total_amount"] == 9450 and inv["sales_amount"] == 9450
    assert (inv["taxable_net"], inv["taxable_tax"]) == (9000, 450)
    lines = o.lines_of(inv["id"])
    assert sum(line["amount"] for line in lines) == 9450
    assert all(line["amount"] >= 0 for line in lines)
    assert lines[-1]["remark"] == "已扣抵訂金 1,050 元（發票 ZZ00000000）"
    assert all(line["remark"] is None for line in lines[:-1])
    o.run_jobs()
    assert o.invoice_of(int(row["sale_request_id"]))["number"] == "ZZ00000001"


def test_covered_by_deposit_creates_no_invoice(einv_owner: EinvUser):
    """裁定 R-20：訂金已涵蓋整張出貨時不開發票，狀態顯示「已由訂金發票開立」。"""
    o = einv_owner
    o.ready_einvoice()
    content = {
        "buyer_email": "a@example.com",
        "lines": [_line("taxable", 1050)],
        "price_includes_tax": True,
        "net": 1000,
        "tax": 50,
        "total": 1050,
        "deposit_applied": [{"request_id": 1, "net": 1000, "tax": 50}],
    }
    rid = o.make_request("sale", content)
    assert o.invoices_of(rid) == []
    [request] = o.rows("SELECT status FROM evt_invoice_request WHERE id = :r", r=rid)
    assert request["status"] == "accepted"
    view = o.ok(o.get(f"/api/v1/einvoice/requests/{rid}/status"))
    assert (view["status"], view["status_label"], view["invoice_id"]) == (
        "covered_by_deposit",
        "已由訂金發票開立",
        None,
    )


def test_delivery_resolution(prod_settings: Settings):
    setting = _setting()
    base = {"buyer_name": "王小明", "buyer_email": None, "buyer_address": None}
    donated = resolve_delivery({**base, "npoban": "168"}, setting, prod_settings)
    assert (donated.donate_npoban, donated.print_mark, donated.carrier_type) == ("168", "N", None)
    # 捐贈碼只收 3–7 碼數字（綠界 LoveCode）：8 碼統編、太短或含英文都在建立時退回
    for npoban in ("04595257", "12", "12345678", "16800A"):
        bad_code = _rejected(resolve_delivery, {**base, "npoban": npoban}, setting, prod_settings)
        assert (bad_code.code, bad_code.message) == ("carrier_invalid", MSG_NPOBAN)
    paper = _rejected(resolve_delivery, {**base, "want_paper": True}, setting, prod_settings)
    assert paper.code == "paper_address_missing"
    vendor = resolve_delivery({**base, "buyer_email": "a@example.com"}, setting, prod_settings)
    assert (vendor.carrier_type, vendor.carrier_id_enc, vendor.print_mark) == ("vendor", None, "N")
    printed = resolve_delivery({**base, "buyer_address": "臺北市"}, setting, prod_settings)
    assert (printed.carrier_type, printed.print_mark) == (None, "Y")
    missing = _rejected(resolve_delivery, base, setting, prod_settings)
    assert (missing.code, missing.message) == ("delivery_missing", MSG_DELIVERY)
    assert missing.message == (
        "這張發票沒有載具、捐贈碼，也沒有買方 Email 或地址。請補上 Email 或改成捐贈再重送。"
    )
    bad = secretbox.encrypt_text(prod_settings, secretbox.CARRIER_ID, "ABC")
    invalid = _rejected(
        resolve_delivery,
        {**base, "carrier_type": "3J0002", "carrier_id_enc": bad},
        setting,
        prod_settings,
    )
    assert invalid.code == "carrier_invalid" and "ABC" not in invalid.message
    good = secretbox.encrypt_text(prod_settings, secretbox.CARRIER_ID, "/ABC1234")
    carrier = resolve_delivery(
        {**base, "carrier_type": "3J0002", "carrier_id_enc": good}, setting, prod_settings
    )
    assert (carrier.carrier_type, carrier.carrier_id_enc) == ("3J0002", good)
    cert = secretbox.encrypt_text(prod_settings, secretbox.CARRIER_ID, "AB12345678901234")
    assert (
        resolve_delivery(
            {**base, "carrier_type": "CQ0001", "carrier_id_enc": cert}, setting, prod_settings
        ).carrier_type
        == "CQ0001"
    )
    # 公司預設改為列印時，有地址先列印
    both = {**base, "buyer_email": "a@example.com", "buyer_address": "臺北市"}
    assert resolve_delivery(both, _setting(default_carrier_policy="print"), prod_settings) == (
        resolve_delivery({**base, "buyer_address": "臺北市"}, setting, prod_settings)
    )


def test_tax_type_resolution(einv_owner: EinvUser):
    assert resolve_tax_type([_line("taxable", 100), _line("exempt", 50)]) == "9"
    assert resolve_tax_type([_line("exempt", 50)]) == "3"
    assert resolve_tax_type([_line("taxable", 100)]) == "1"
    mixed = _rejected(resolve_tax_type, [_line("zero_rated", 100), _line("taxable", 50)])
    assert mixed.code == "mixed_zero_rated"
    assert mixed.message == "零稅率商品要和其他商品分開開立發票，請把它們拆成兩張出貨單"
    no_reason = _rejected(resolve_tax_type, [_line("zero_rated", 100)])
    assert no_reason.code == "zero_tax_reason_required"
    assert resolve_tax_type([_line("zero_rated", 100)], zero_tax_reason="71") == "2"
    # 透過處理器：設定沒有零稅率原因 → rejected；設定預設 71 → 帶入
    o = einv_owner
    o.ready_einvoice()
    content = {
        "buyer_email": "a@example.com",
        "lines": [_line("zero_rated", 1000)],
        "price_includes_tax": True,
        "net": 1000,
        "tax": 0,
        "total": 1000,
    }
    rejected = o.invoice_of(o.make_request("sale", content))
    assert (rejected["status"], rejected["last_error_code"]) == (
        "rejected",
        "zero_tax_reason_required",
    )
    assert o.jobs_of("einvoice.issue") == []
    o.set_einvoice(default_zero_tax_reason="71", default_customs_clearance_mark="1")
    inv = o.invoice_of(o.make_request("sale", content))
    assert (inv["status"], inv["tax_type"], inv["zero_tax_reason"]) == ("queued", "2", "71")
    assert (inv["zero_tax_sales_amount"], inv["sales_amount"], inv["total_amount"]) == (
        1000,
        0,
        1000,
    )
    assert inv["customs_clearance_mark"] == "1"


def test_b2b_amounts():
    b2b = invoice_amounts(
        {"lines": [_line("taxable", 20000)], "net": 20000, "tax": 1000, "total": 21000}, [], "b2b"
    )
    assert (b2b.sales_amount, b2b.tax_amount, b2b.total_amount) == (20000, 1000, 21000)
    b2c = invoice_amounts(
        {"lines": [_line("taxable", 1050)], "net": 1000, "tax": 50, "total": 1050}, [], "b2c"
    )
    assert (b2c.sales_amount, b2c.tax_amount, b2c.total_amount) == (1050, 0, 1050)
    assert (b2c.taxable_net, b2c.taxable_tax) == (1000, 50)
    # 應稅＋免稅：免稅取明細合計；應稅訂金只從應稅部分扣
    mixed = invoice_amounts(
        {
            "lines": [_line("taxable", 1050), _line("exempt", 300)],
            "net": 1300,
            "tax": 50,
            "total": 1350,
        },
        [{"request_id": 1, "net": 200, "tax": 10}],
        "b2c",
    )
    assert (mixed.sales_amount, mixed.free_tax_sales_amount, mixed.total_amount) == (840, 300, 1140)
    # 免稅訂金從金額最大的非應稅部分扣
    exempt_dep = invoice_amounts(
        {
            "lines": [_line("taxable", 1050), _line("exempt", 300)],
            "net": 1300,
            "tax": 50,
            "total": 1350,
        },
        [{"request_id": 1, "net": 100, "tax": 0}],
        "b2b",
    )
    assert (exempt_dep.sales_amount, exempt_dep.tax_amount) == (1000, 50)
    assert (exempt_dep.free_tax_sales_amount, exempt_dep.total_amount) == (200, 1250)


def test_negative_adjustment_rows_netted(einv_owner: EinvUser):
    """裁定 R-12：平台折扣等負數列併入同稅別的商品列，發票明細沒有負數。"""
    netted = net_lines(
        [_line("taxable", 600), _line("taxable", 400), _line("taxable", -100, item=False)]
    )
    assert [line["amount"] for line in netted] == [540, 360]
    assert _rejected(net_lines, [_line("taxable", 100), _line("taxable", -100, False)]).code == (
        "negative_lines"
    )
    # 審查 I-2：尾差放在最大列時不能超過該列金額，不產生負數明細
    tiny = [_line("taxable", 100), _line("taxable", 1), _line("taxable", 1)]
    tiny.append(_line("taxable", -101, False))
    capped = net_lines(tiny)
    assert [line["amount"] for line in capped] == [0, 0, 1]
    o = einv_owner
    o.ready_einvoice()
    nearly_free = {
        "buyer_email": "a@example.com",
        "lines": tiny,
        "price_includes_tax": True,
        "net": 1,
        "tax": 0,
        "total": 1,
    }
    small = o.invoice_of(o.make_request("sale", nearly_free))
    assert (small["status"], small["total_amount"]) == ("queued", 1)
    small_lines = o.lines_of(small["id"])
    assert all(line["amount"] >= 0 for line in small_lines)
    assert sum(line["amount"] for line in small_lines) == 1
    content = {
        "buyer_email": "a@example.com",
        "lines": [_line("taxable", 630), _line("taxable", 420), _line("taxable", -105, False)],
        "price_includes_tax": True,
        "net": 900,
        "tax": 45,
        "total": 945,
    }
    inv = o.invoice_of(o.make_request("sale", content))
    assert (inv["status"], inv["total_amount"]) == ("queued", 945)
    lines = o.lines_of(inv["id"])
    assert [line["amount"] for line in lines] == [567, 378]
    assert [line["seq"] for line in lines] == [1, 2]
    assert [line["unit_price_minor"] for line in lines] == [56700, 37800]
