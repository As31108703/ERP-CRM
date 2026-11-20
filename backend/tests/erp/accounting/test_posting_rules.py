"""入帳規則（Task 6）：每種事件一列，直接呼叫 `RULES[type](RuleInput(...))`，斷言分錄與摘要。
規則是純函式，不需要資料庫；角色以替身（角色名稱 → 固定 id）表示。"""

import uuid
from datetime import date
from typing import Any

import pytest

from src.core.problem import Problem
from src.modules.erp.accounting.coa.service import role_missing
from src.modules.erp.accounting.posting import rules
from src.modules.erp.accounting.posting.rules import RULES, RuleInput, RuleOutput

DAY = date(2026, 11, 5)
CUSTOMER = uuid.uuid4()
SUPPLIER = uuid.uuid4()
CHANNEL = uuid.uuid4()
ORDER = uuid.uuid4()
SHIPMENT = uuid.uuid4()
RECEIPT = uuid.uuid4()


class FakeRoles:
    """角色 → 固定 id；`missing` 裡的角色拋 `account_role_missing`。"""

    def __init__(self, missing: frozenset[str] = frozenset()) -> None:
        self.missing = missing

    def get(self, role: str) -> uuid.UUID:
        if role in self.missing:
            raise role_missing(role)
        return uuid.uuid5(uuid.NAMESPACE_OID, role)


def _role_of(account_id: uuid.UUID) -> str:
    from src.modules.erp.accounting.coa.roles import ROLES

    for role in ROLES:
        if uuid.uuid5(uuid.NAMESPACE_OID, role) == account_id:
            return role
    raise AssertionError(account_id)


def _inp(
    event_type: str,
    payload: dict[str, Any],
    doc_no: str,
    names: dict[str, str],
    *,
    roles: FakeRoles | None = None,
    extra: dict[str, Any] | None = None,
) -> RuleInput:
    return RuleInput(
        event_type=event_type,
        payload=payload,
        occurred_on=DAY,
        doc_kind="x",
        doc_id=uuid.uuid4(),
        doc_no=doc_no,
        roles=roles or FakeRoles(),  # type: ignore[arg-type]
        names=names,
        extra=extra or {},
    )


def _entries(out: RuleOutput) -> list[tuple[str, int, int]]:
    """（角色, 借, 貸），借方在前、依角色排序（比較用）。"""
    rows = [(_role_of(line.account_id), line.debit, line.credit) for line in out.lines]
    return sorted(rows, key=lambda r: (r[1] == 0, r[0], r[1], r[2]))


def _shipment(**over: Any) -> dict[str, Any]:
    return {
        "order_id": str(ORDER),
        "customer_id": str(CUSTOMER),
        "channel_account_id": None,
        "channel_order_no": None,
        "payment_status": "unpaid",
        "due_date": "2026-12-31",
        "net_by_tax": {"taxable": 10000, "zero_rated": 0, "exempt": 0},
        "tax": 500,
        "total": 10500,
        "deposit_applied": {"net": 0, "tax": 0},
        **over,
    }


def _receipt(**over: Any) -> dict[str, Any]:
    return {
        "supplier_id": str(SUPPLIER),
        "payment_terms": {"kind": "monthly", "terms_days": 30},
        "net_by_tax": {"taxable": 8200, "zero_rated": 0, "exempt": 0},
        "tax": 410,
        "total": 8610,
        "supplier_invoice_no": "AB12345678",
        "lines": [
            {"item_type": "goods", "net": 8000},
            {"item_type": "service", "net": 200},
        ],
        **over,
    }


CASES = [
    pytest.param(
        rules.SHIPMENT,
        _shipment(),
        "SH-202611-0012",
        {"customer": "好客商行"},
        [("ar", 10500, 0), ("output_vat", 0, 500), ("sales_revenue", 0, 10000)],
        "出貨單 SH-202611-0012 出貨給好客商行，還沒收錢：記一筆應收帳款 10,500 元，"
        "其中銷貨收入 10,000 元、銷項稅額 500 元",
        id="shipment",
    ),
    pytest.param(
        rules.SHIPMENT,
        _shipment(deposit_applied={"net": 1000, "tax": 50}),
        "SH-202611-0012",
        {"customer": "好客商行"},
        [
            ("advance_receipts", 1000, 0),
            ("ar", 9450, 0),
            ("output_vat", 50, 0),
            ("output_vat", 0, 500),
            ("sales_revenue", 0, 10000),
        ],
        "出貨單 SH-202611-0012 出貨給好客商行，還沒收錢：記一筆應收帳款 9,450 元，"
        "其中銷貨收入 10,000 元、銷項稅額 500 元；訂金抵 1,050 元",
        id="shipment_deposit",
    ),
    pytest.param(
        rules.RECEIPT,
        _receipt(),
        "GR-202611-0003",
        {"supplier": "大同茶行"},
        [
            ("input_vat", 410, 0),
            ("inventory_goods", 8000, 0),
            ("purchase_expense", 200, 0),
            ("ap", 0, 8610),
        ],
        "向 大同茶行 進貨 GR-202611-0003，還沒付錢：存貨增加 8,000 元，運費等費用 200 元，"
        "進項稅額 410 元，欠供應商 8,610 元",
        id="receipt",
    ),
    pytest.param(
        rules.STORE_SALE,
        {
            "warehouse_id": str(uuid.uuid4()),
            "business_date": "2026-11-05",
            "gross_by_tax": {"taxable": 21000, "zero_rated": 0, "exempt": 0},
            "tax_by_tax": {"taxable": 1000, "zero_rated": 0, "exempt": 0},
            "invoice_nos": ["AB00000001", "AB00000002", "AB00000003"],
            "payments": {"cash": 15000, "card": 6000, "other": 0},
            "returns_total": 0,
        },
        "SS-202611-0001",
        {"warehouse": "中山店"},
        [
            ("card_receivable", 6000, 0),
            ("cash", 15000, 0),
            ("output_vat", 0, 1000),
            ("sales_revenue", 0, 20000),
        ],
        "中山店 11/5 門市銷售 3 筆：收現金 15,000 元、信用卡 6,000 元，銷貨收入 20,000 元，"
        "銷項稅額 1,000 元",
        id="store_sale",
    ),
    pytest.param(
        rules.STORE_SALE,
        {
            "warehouse_id": str(uuid.uuid4()),
            "business_date": "2026-11-05",
            "gross_by_tax": {"taxable": 21000, "zero_rated": 0, "exempt": 0},
            "tax_by_tax": {"taxable": 1000, "zero_rated": 0, "exempt": 0},
            "invoice_nos": ["AB00000001", "AB00000002", "AB00000003"],
            # 收銀機標示作廢的發票不算筆數（子專案 4 裁定 R-33）
            "voided_invoice_nos": ["AB00000002"],
            "payments": {"cash": 15000, "card": 6000, "other": 0},
            "returns_total": 0,
        },
        "SS-202611-0002",
        {"warehouse": "中山店"},
        [
            ("card_receivable", 6000, 0),
            ("cash", 15000, 0),
            ("output_vat", 0, 1000),
            ("sales_revenue", 0, 20000),
        ],
        "中山店 11/5 門市銷售 2 筆：收現金 15,000 元、信用卡 6,000 元，銷貨收入 20,000 元，"
        "銷項稅額 1,000 元",
        id="store_sale_voided_invoice",
    ),
    pytest.param(
        rules.SALES_RETURN,
        _shipment(
            shipment_id=str(SHIPMENT),
            net_by_tax={"taxable": 3000, "zero_rated": 0, "exempt": 0},
            tax=150,
            total=3150,
            goods_net=2000,
            allowance_net=1000,
        ),
        "SR-202611-0001",
        {"customer": "好客商行", "shipment_no": "SH-202611-0012"},
        [
            ("output_vat", 150, 0),
            ("sales_allowance", 1000, 0),
            ("sales_return", 2000, 0),
            ("ar", 0, 3150),
        ],
        "好客商行 退貨／折讓（SR-202611-0001，原出貨 SH-202611-0012）：應收減少 3,150 元",
        id="sales_return",
    ),
    pytest.param(
        rules.PURCHASE_RETURN,
        _receipt(
            receipt_id=str(RECEIPT),
            net_by_tax={"taxable": 2000, "zero_rated": 0, "exempt": 0},
            tax=100,
            total=2100,
            lines=[{"item_type": "material", "net": 2000}],
        ),
        "PR-202611-0001",
        {"supplier": "大同茶行"},
        [("ap", 2100, 0), ("input_vat", 0, 100), ("inventory_material", 0, 2000)],
        "退貨給 大同茶行（PR-202611-0001）：存貨減少 2,000 元，應付減少 2,100 元",
        id="purchase_return",
    ),
    pytest.param(
        rules.SUBCONTRACT_FEE,
        {
            "supplier_id": str(SUPPLIER),
            "payment_terms": {"kind": "cash", "terms_days": 0},
            "work_order_no": "WO-202611-0002",
            "net": 3000,
            "tax": 150,
            "total": 3150,
        },
        "FG-202611-0001",
        {"supplier": "精工加工廠"},
        [("input_vat", 150, 0), ("subcontract_wip", 3000, 0), ("ap", 0, 3150)],
        "精工加工廠 委外加工費 WO-202611-0002：3,000 元，進項稅額 150 元，欠供應商 3,150 元",
        id="subcontract_fee",
    ),
    pytest.param(
        rules.DEPOSIT_INVOICED,
        {
            "order_id": str(ORDER),
            "customer_id": str(CUSTOMER),
            "request_id": 1,
            "invoice_no": "AB12345678",
            "invoice_date": "2026-11-05",
            "net": 1000,
            "tax": 50,
            "total": 1050,
        },
        "SO-202611-0001",
        {"customer": "好客商行"},
        [("ar", 1050, 0), ("advance_receipts", 0, 1000), ("output_vat", 0, 50)],
        "開立訂金發票 AB12345678 給好客商行：應收 1,050 元，其中預收貨款 1,000 元、銷項稅額 50 元",
        id="deposit_invoiced",
    ),
]


@pytest.mark.parametrize("event_type,payload,doc_no,names,entries,summary", CASES)
def test_rules_table(
    event_type: str,
    payload: dict[str, Any],
    doc_no: str,
    names: dict[str, str],
    entries: list[tuple[str, int, int]],
    summary: str,
):
    out = RULES[event_type](_inp(event_type, payload, doc_no, names))
    assert _entries(out) == entries
    assert out.summary == summary
    assert out.voucher_date == DAY
    assert sum(line.debit for line in out.lines) == sum(line.credit for line in out.lines)


def test_rule_details():
    # 出貨：應收帶客戶、到期日；訂金扣抵沖同訂單的預收
    out = RULES[rules.SHIPMENT](
        _inp(rules.SHIPMENT, _shipment(deposit_applied={"net": 1000, "tax": 50}), "SH-1", {})
    )
    [ar] = [line for line in out.lines if _role_of(line.account_id) == "ar"]
    assert (ar.party_kind, ar.party_id, ar.due_date) == ("customer", CUSTOMER, date(2026, 12, 31))
    assert out.auto_match == [
        rules.AutoMatch("advance_receipts", "customer", CUSTOMER, "sal_order", ORDER)
    ]
    # 通路訂單：應收記在通路帳號、帶平台訂單編號；官網已收款只在項目上註記
    out = RULES[rules.SHIPMENT](
        _inp(
            rules.SHIPMENT,
            _shipment(
                customer_id=None,
                channel_account_id=str(CHANNEL),
                channel_order_no="W-001",
                payment_status="paid",
            ),
            "SH-2",
            {"channel": "官網"},
            extra={"payment_note": "綠界 TX9"},
        )
    )
    [ar] = [line for line in out.lines if _role_of(line.account_id) == "ar"]
    assert (ar.party_kind, ar.party_id, ar.channel_order_no) == ("channel", CHANNEL, "W-001")
    assert out.item_overrides[0].note == "官網已收款（綠界 TX9），等款項入帳後沖銷"
    assert "出貨給官網" in out.summary
    # 進貨：月結 30 天的到期日、應付帶發票號碼
    out = RULES[rules.RECEIPT](_inp(rules.RECEIPT, _receipt(), "GR-1", {}))
    [ap] = [line for line in out.lines if _role_of(line.account_id) == "ap"]
    assert (ap.party_kind, ap.party_id) == ("supplier", SUPPLIER)
    assert (ap.due_date, ap.invoice_no) == (date(2026, 12, 30), "AB12345678")
    # 進貨退出：沖原進貨單的應付
    payload = _receipt(receipt_id=str(RECEIPT))
    out = RULES[rules.PURCHASE_RETURN](_inp(rules.PURCHASE_RETURN, payload, "PR-1", {}))
    assert out.auto_match == [rules.AutoMatch("ap", "supplier", SUPPLIER, "pur_receipt", RECEIPT)]
    # 銷貨退回：沖原出貨單的應收；退回的訂金扣抵掛回訂單
    payload = _shipment(
        shipment_id=str(SHIPMENT),
        goods_net=10000,
        allowance_net=0,
        deposit_applied={"net": 1000, "tax": 50},
    )
    out = RULES[rules.SALES_RETURN](_inp(rules.SALES_RETURN, payload, "SR-1", {"order_no": "SO-1"}))
    assert _entries(out) == [
        ("output_vat", 500, 0),
        ("sales_return", 10000, 0),
        ("advance_receipts", 0, 1000),
        ("ar", 0, 9450),
        ("output_vat", 0, 50),
    ]
    assert out.auto_match == [rules.AutoMatch("ar", "customer", CUSTOMER, "sal_shipment", SHIPMENT)]
    [override] = out.item_overrides.values()
    assert (override.doc_kind, override.doc_id, override.doc_no) == ("sal_order", ORDER, "SO-1")


def test_receipt_rounding_goes_to_largest_line():
    payload = _receipt(
        net_by_tax={"taxable": 8201, "zero_rated": 0, "exempt": 0}, tax=410, total=8611
    )
    out = RULES[rules.RECEIPT](_inp(rules.RECEIPT, payload, "GR-1", {}))
    assert ("inventory_goods", 8001, 0) in _entries(out)
    assert out.warnings == [rules.WARN_LINE_ROUNDING]


def test_incomplete_and_missing_role():
    # 門市：付款合計 20,000 ≠ 銷售額 21,000
    payload = {
        "gross_by_tax": {"taxable": 21000},
        "tax_by_tax": {"taxable": 1000},
        "payments": {"cash": 14000, "card": 6000, "other": 0},
        "invoice_nos": [],
    }
    with pytest.raises(Problem) as err:
        RULES[rules.STORE_SALE](_inp(rules.STORE_SALE, payload, "SS-1", {}))
    assert (err.value.status, err.value.code) == (422, "event_incomplete")
    assert "門市銷售 SS-1" in err.value.message
    # 缺金額、合計不符
    with pytest.raises(Problem) as err:
        RULES[rules.SHIPMENT](_inp(rules.SHIPMENT, _shipment(total=None), "SH-1", {}))
    assert err.value.code == "event_incomplete"
    with pytest.raises(Problem) as err:
        RULES[rules.SHIPMENT](_inp(rules.SHIPMENT, _shipment(total=10400), "SH-1", {}))
    assert err.value.code == "event_incomplete"
    # 缺往來對象
    with pytest.raises(Problem) as err:
        RULES[rules.SHIPMENT](_inp(rules.SHIPMENT, _shipment(customer_id=None), "SH-1", {}))
    assert err.value.code == "event_incomplete"
    # 角色沒有科目
    with pytest.raises(Problem) as err:
        RULES[rules.SHIPMENT](
            _inp(rules.SHIPMENT, _shipment(), "SH-1", {}, roles=FakeRoles(frozenset({"ar"})))
        )
    assert (err.value.status, err.value.code) == (409, "account_role_missing")
    # 手動完成（partial）：不檢查合計，帶入能確定的列
    out = RULES[rules.SHIPMENT](
        _inp(rules.SHIPMENT, _shipment(total=None), "SH-1", {}, extra={"partial": True})
    )
    assert ("sales_revenue", 0, 10000) in _entries(out)


def test_type_sets():
    assert set(RULES) == {
        "purchasing.receipt_posted",
        "purchasing.return_posted",
        "purchasing.subcontract_fee_posted",
        "sales.shipment_posted",
        "sales.return_posted",
        "retail.store_sale_posted",
        "sales.deposit_invoiced",
        # Task 7：月底成本傳票
        "cost.period_closed",
        # SP6 使用者決定 (b)：手動開立的發票與它的折讓
        "invoice.issued",
        "allowance.issued",
    }
    assert rules.REVERSAL_OF == {
        "invoice.voided": "invoice.issued",
        "invoice.cancelled": "invoice.issued",
        "allowance.voided": "allowance.issued",
    }
    assert rules.HANDLED == frozenset({"purchasing.supplier_invoice_set"})


def test_partial_mode_skips_derived_lines():
    partial = {"partial": True}
    # 總額缺少：應收推不出來，不帶入（不會變成貸方應收）
    payload = _shipment(total=None, deposit_applied={"net": 1000, "tax": 50})
    out = RULES[rules.SHIPMENT](_inp(rules.SHIPMENT, payload, "SH-1", {}, extra=partial))
    assert "ar" not in [role for role, _d, _c in _entries(out)]
    # 未稅合計缺少：明細照原金額帶入，不把最大的一列歸零
    payload = _receipt(net_by_tax=None)
    out = RULES[rules.RECEIPT](_inp(rules.RECEIPT, payload, "GR-1", {}, extra=partial))
    assert ("inventory_goods", 8000, 0) in _entries(out)
    assert out.warnings == []
