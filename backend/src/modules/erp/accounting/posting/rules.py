"""業務事件的入帳規則（細部設計 §5.4 表格；產品規則，寫在程式裡）。

規則是**純函式**：輸入事件內容、公司的角色科目（`RoleAccounts`）與事先查好的名稱，輸出分錄與
白話摘要，不讀資料庫。金額一律是事件 payload 的整數元；各列合計與總額對不上、缺少金額或往來
對象時拋 422 `event_incomplete`（列在「入帳待處理」，可以「手動完成這張傳票」）；角色沒有科目時
由 `RoleAccounts.get` 拋 409 `account_role_missing`。

`RuleInput.extra["partial"]` 為 True 時（手動完成）不檢查合計、缺少的金額當 0，只帶入能確定的列。

- `RULES`：有傳票的事件型別 → 規則（`cost.period_closed` 是 `cost_rules.cost_period_closed`）；
- `HANDLED`：沒有傳票、由 `engine.register_after` 的處理完成的事件型別（記為 `handled`）；
- 其他所有型別（`invoice.*`、`allowance.*`、`channel_order.*`、`arap.*`、`sales.order_voided`、
  `inventory.*`、不認得的型別）記為 `skipped`；
- `EVENT_LABELS`：事件型別的白話名稱（入帳待處理的 `event_type_label`）。
"""

import calendar
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from src.core.problem import Problem
from src.modules.erp.accounting.coa.service import RoleAccounts
from src.modules.erp.accounting.posting.summaries import md
from src.modules.erp.accounting.voucher.messages import yuan
from src.modules.erp.accounting.voucher.service import LineIn

RECEIPT = "purchasing.receipt_posted"
PURCHASE_RETURN = "purchasing.return_posted"
SUBCONTRACT_FEE = "purchasing.subcontract_fee_posted"
SUPPLIER_INVOICE = "purchasing.supplier_invoice_set"
SHIPMENT = "sales.shipment_posted"
SALES_RETURN = "sales.return_posted"
STORE_SALE = "retail.store_sale_posted"
DEPOSIT_INVOICED = "sales.deposit_invoiced"
DEPOSIT_VOIDED = "sales.deposit_invoice_voided"
COST_CLOSED = "cost.period_closed"
COST_REOPENED = "cost.period_reopened"

# 事件型別的白話名稱（入帳待處理的 `event_type_label`；沒有名稱時為 None）
EVENT_LABELS: dict[str, str] = {
    RECEIPT: "進貨",
    PURCHASE_RETURN: "進貨退出",
    SUBCONTRACT_FEE: "委外加工費",
    SUPPLIER_INVOICE: "補填供應商發票",
    SHIPMENT: "出貨",
    SALES_RETURN: "銷貨退回",
    STORE_SALE: "門市銷售",
    DEPOSIT_INVOICED: "訂金發票",
    DEPOSIT_VOIDED: "訂金發票作廢",
    COST_CLOSED: "月底成本結算",
    COST_REOPENED: "重新開啟成本結算",
}

HANDLED = frozenset({SUPPLIER_INVOICE})

# 進貨明細的商品種類 → 借方角色（勞務記費用；組合商品不能進貨）
ITEM_TYPE_ROLES: dict[str, str] = {
    "goods": "inventory_goods",
    "material": "inventory_material",
    "semi": "inventory_semi",
    "finished": "inventory_finished",
    "service": "purchase_expense",
}
INVENTORY_ROLES = frozenset(r for r in ITEM_TYPE_ROLES.values() if r != "purchase_expense")

# 規則產生的提醒（`register_warning` 由 engine 登記）
WARN_LINE_ROUNDING = "posting_line_rounding"
WARN_MOVED_PERIOD = "posting_moved_period"
WARNING_LABELS: dict[str, str] = {
    WARN_LINE_ROUNDING: "明細金額合計與單據總額差幾元，差額已併入金額最大的一列",
    WARN_MOVED_PERIOD: "原月份已結帳，這張傳票改記在第一個未結帳月份",
}


@dataclass
class RuleInput:
    event_type: str
    payload: dict[str, Any]
    occurred_on: date
    doc_kind: str | None
    doc_id: uuid.UUID | None
    doc_no: str | None
    roles: RoleAccounts
    names: dict[str, str]
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class AutoMatch:
    """過帳後把這張傳票記到 `role` 科目的項目，與同往來對象、同科目、指定單據（`doc_kind`、
    `doc_id`）的反方向未沖項目沖掉，金額取兩者較小。"""

    role: str
    party_kind: str
    party_id: uuid.UUID
    doc_kind: str
    doc_id: uuid.UUID


@dataclass
class ItemOverride:
    """過帳後補在某一列產生的未沖項目上的資料：`note`（例如官網已收款），或改掛的單據
    （例如退回時退回的訂金扣抵要掛回訂單，之後出貨扣抵才找得到）。"""

    note: str | None = None
    doc_kind: str | None = None
    doc_id: uuid.UUID | None = None
    doc_no: str | None = None


@dataclass
class RuleOutput:
    lines: list[LineIn]
    summary: str
    voucher_date: date
    warnings: list[str] = field(default_factory=list)
    auto_match: list[AutoMatch] = field(default_factory=list)
    # 明細的索引（從 0 起）→ 未沖項目要補的資料
    item_overrides: dict[int, ItemOverride] = field(default_factory=dict)


Rule = Callable[[RuleInput], RuleOutput]


# --- 共用 -------------------------------------------------------------------------------------


def is_partial(inp: RuleInput) -> bool:
    """手動完成（`extra["partial"]`）：不檢查合計、缺少的金額當 0（月底成本規則也用）。"""
    return bool(inp.extra.get("partial"))


def incomplete(inp: RuleInput, what: str) -> Problem:
    label = EVENT_LABELS.get(inp.event_type, "單據")
    no = f" {inp.doc_no}" if inp.doc_no else ""
    return Problem(
        422,
        "event_incomplete",
        f"這筆{label}{no}的資料不完整（{what}），系統沒辦法自動產生傳票。"
        "可以按「手動完成這張傳票」，系統會先帶入能確定的金額，再請你補上其他的部分",
        detail={"missing": what},
    )


def _require(inp: RuleInput, ok: bool, what: str) -> None:
    if not ok and not is_partial(inp):
        raise incomplete(inp, what)


def _amount(inp: RuleInput, value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        if is_partial(inp):
            return 0
        raise incomplete(inp, f"缺少{what}")
    return value


def _key(inp: RuleInput, source: object, key: str, what: str) -> int:
    value = source.get(key) if isinstance(source, dict) else None
    return _amount(inp, value, what)


def _sum(inp: RuleInput, source: object, what: str) -> int:
    if not isinstance(source, dict):
        if is_partial(inp):
            return 0
        raise incomplete(inp, f"缺少{what}")
    return sum(_amount(inp, v, what) for v in source.values())


def _is_amount(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _has_amounts(source: object) -> bool:
    return isinstance(source, dict) and all(_is_amount(v) for v in source.values())


def _known(inp: RuleInput, source: dict[str, Any], key: str) -> bool:
    """手動完成（partial）時這個金額是否真的有給；一般模式一律 True（缺少時早已拋錯）。"""
    return not is_partial(inp) or _is_amount(source.get(key))


def _uuid(value: object) -> uuid.UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _date(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


Party = tuple[str, uuid.UUID] | None


class _Lines:
    """依序加入分錄；金額 0 的列不加入，負數改記到另一邊。回傳加入列的索引（沒加入時 None）。"""

    def __init__(self, inp: RuleInput) -> None:
        self.inp = inp
        self.lines: list[LineIn] = []

    def add(
        self,
        role: str,
        amount: int,
        *,
        debit: bool,
        party: Party = None,
        due_date: date | None = None,
        invoice_no: str | None = None,
        channel_order_no: str | None = None,
        memo: str | None = None,
    ) -> int | None:
        if amount == 0:
            return None
        if amount < 0:
            amount, debit = -amount, not debit
        self.lines.append(
            LineIn(
                account_id=self.inp.roles.get(role),
                debit=amount if debit else 0,
                credit=0 if debit else amount,
                party_kind=party[0] if party else None,
                party_id=party[1] if party else None,
                memo=memo,
                invoice_no=invoice_no,
                due_date=due_date,
                channel_order_no=channel_order_no,
            )
        )
        return len(self.lines) - 1

    def dr(self, role: str, amount: int, **kw: Any) -> int | None:
        return self.add(role, amount, debit=True, **kw)

    def cr(self, role: str, amount: int, **kw: Any) -> int | None:
        return self.add(role, amount, debit=False, **kw)


def _party(inp: RuleInput, kind: str, key: str, what: str) -> Party:
    party_id = _uuid(inp.payload.get(key))
    if party_id is None:
        _require(inp, False, f"缺少{what}")
        return None
    return (kind, party_id)


def due_from_terms(doc_date: date, terms: object) -> date:
    """付款條件 `{kind, terms_days}`：`monthly` 為當月最後一天加天數，其他（`cash`）為單據日期。"""
    if isinstance(terms, dict) and terms.get("kind") == "monthly":
        days = terms.get("terms_days")
        last = calendar.monthrange(doc_date.year, doc_date.month)[1]
        extra = days if isinstance(days, int) and not isinstance(days, bool) else 0
        return date(doc_date.year, doc_date.month, last) + timedelta(days=extra)
    return doc_date


def _name(inp: RuleInput, key: str, fallback: str) -> str:
    return inp.names.get(key) or fallback


# --- 採購 -------------------------------------------------------------------------------------


def _purchase_parts(inp: RuleInput) -> tuple[dict[str, int], int, list[str]]:
    """進貨明細依商品種類合計到角色；合計與 `Σ net_by_tax` 不同時差額加到金額最大的一列。
    回傳（角色 → 金額, 未稅合計, 提醒）。"""
    p = inp.payload
    net = _sum(inp, p.get("net_by_tax"), "未稅金額")
    parts: dict[str, int] = {}
    lines = p.get("lines")
    _require(inp, isinstance(lines, list), "缺少明細")
    for line in lines if isinstance(lines, list) else []:
        item_type = line.get("item_type") if isinstance(line, dict) else None
        role = ITEM_TYPE_ROLES.get(item_type) if isinstance(item_type, str) else None
        if role is None:
            _require(inp, False, f"不認得的商品種類 {item_type}")
            continue
        parts[role] = parts.get(role, 0) + _key(inp, line, "net", "明細金額")
    ordered = {r: parts[r] for r in ITEM_TYPE_ROLES.values() if r in parts}
    warnings: list[str] = []
    diff = net - sum(ordered.values())
    # 手動完成時未稅合計缺少：不從明細推差額（否則最大的一列會被歸零）
    if diff and not (is_partial(inp) and not _has_amounts(p.get("net_by_tax"))):
        if ordered:
            biggest = max(ordered, key=lambda r: abs(ordered[r]))
            ordered[biggest] += diff
            warnings.append(WARN_LINE_ROUNDING)
        else:
            _require(inp, False, "明細合計與單據總額對不上")
    return ordered, net, warnings


def _purchase_totals(inp: RuleInput, net: int) -> tuple[int, int]:
    p = inp.payload
    tax = _key(inp, p, "tax", "稅額")
    total = _key(inp, p, "total", "總額")
    _require(inp, net + tax == total, "未稅金額加稅額不等於總額")
    return tax, total


def _inventory_text(parts: dict[str, int]) -> tuple[int, int]:
    inventory = sum(v for r, v in parts.items() if r in INVENTORY_ROLES)
    return inventory, parts.get("purchase_expense", 0)


def receipt(inp: RuleInput) -> RuleOutput:
    p = inp.payload
    parts, net, warnings = _purchase_parts(inp)
    tax, total = _purchase_totals(inp, net)
    supplier = _party(inp, "supplier", "supplier_id", "供應商")
    out = _Lines(inp)
    for role, amount in parts.items():
        out.dr(role, amount)
    out.dr("input_vat", tax)
    out.cr(
        "ap",
        total,
        party=supplier,
        due_date=due_from_terms(inp.occurred_on, p.get("payment_terms")),
        invoice_no=_text(p.get("supplier_invoice_no")),
    )
    inventory, service = _inventory_text(parts)
    name = _name(inp, "supplier", "供應商")
    pieces = [f"存貨增加 {yuan(inventory)} 元"] if inventory or not service else []
    if service:
        pieces.append(f"運費等費用 {yuan(service)} 元")
    pieces += [f"進項稅額 {yuan(tax)} 元", f"欠供應商 {yuan(total)} 元"]
    summary = f"向 {name} 進貨 {inp.doc_no or ''}，還沒付錢：" + "，".join(pieces)
    return RuleOutput(out.lines, summary, inp.occurred_on, warnings=warnings)


def purchase_return(inp: RuleInput) -> RuleOutput:
    p = inp.payload
    parts, net, warnings = _purchase_parts(inp)
    tax, total = _purchase_totals(inp, net)
    supplier = _party(inp, "supplier", "supplier_id", "供應商")
    out = _Lines(inp)
    out.dr("ap", total, party=supplier, invoice_no=_text(p.get("supplier_invoice_no")))
    for role, amount in parts.items():
        out.cr(role, amount)
    out.cr("input_vat", tax)
    matches: list[AutoMatch] = []
    receipt_id = _uuid(p.get("receipt_id"))
    if supplier is not None and receipt_id is not None:
        matches.append(AutoMatch("ap", supplier[0], supplier[1], "pur_receipt", receipt_id))
    inventory, _service = _inventory_text(parts)
    name = _name(inp, "supplier", "供應商")
    summary = (
        f"退貨給 {name}（{inp.doc_no or ''}）：存貨減少 {yuan(inventory)} 元，"
        f"應付減少 {yuan(total)} 元"
    )
    return RuleOutput(out.lines, summary, inp.occurred_on, warnings=warnings, auto_match=matches)


def subcontract_fee(inp: RuleInput) -> RuleOutput:
    p = inp.payload
    net = _key(inp, p, "net", "加工費")
    tax, total = _purchase_totals(inp, net)
    supplier = _party(inp, "supplier", "supplier_id", "供應商")
    out = _Lines(inp)
    out.dr("subcontract_wip", net)
    out.dr("input_vat", tax)
    out.cr(
        "ap",
        total,
        party=supplier,
        due_date=due_from_terms(inp.occurred_on, p.get("payment_terms")),
        invoice_no=_text(p.get("supplier_invoice_no")),
    )
    name = _name(inp, "supplier", "供應商")
    summary = (
        f"{name} 委外加工費 {_text(p.get('work_order_no')) or ''}：{yuan(net)} 元，"
        f"進項稅額 {yuan(tax)} 元，欠供應商 {yuan(total)} 元"
    )
    return RuleOutput(out.lines, summary, inp.occurred_on)


# --- 銷售 -------------------------------------------------------------------------------------


def _sales_party(inp: RuleInput) -> tuple[Party, str]:
    """應收的往來對象：有通路帳號時是通路帳號（`channel`），否則是客戶。回傳（對象, 名稱）。"""
    channel = _uuid(inp.payload.get("channel_account_id"))
    if channel is not None:
        return ("channel", channel), _name(inp, "channel", "通路")
    return _party(inp, "customer", "customer_id", "客戶"), _name(inp, "customer", "客戶")


def _sales_totals(inp: RuleInput) -> tuple[int, int, int, int, int]:
    """（未稅合計, 稅額, 總額, 訂金扣抵未稅, 訂金扣抵稅額）。"""
    p = inp.payload
    net = _sum(inp, p.get("net_by_tax"), "未稅金額")
    tax = _key(inp, p, "tax", "稅額")
    total = _key(inp, p, "total", "總額")
    _require(inp, net + tax == total, "未稅金額加稅額不等於總額")
    deposit = p.get("deposit_applied")
    if deposit is None:
        return net, tax, total, 0, 0
    dep_net = _key(inp, deposit, "net", "訂金扣抵")
    dep_tax = _key(inp, deposit, "tax", "訂金扣抵稅額")
    return net, tax, total, dep_net, dep_tax


def _customer(inp: RuleInput, needed: bool) -> Party:
    if not needed:
        return None
    return _party(inp, "customer", "customer_id", "訂金的客戶")


def shipment(inp: RuleInput) -> RuleOutput:
    p = inp.payload
    net, tax, total, dep_net, dep_tax = _sales_totals(inp)
    party, who = _sales_party(inp)
    customer = _customer(inp, dep_net != 0 or dep_tax != 0)
    # 手動完成時總額缺少：應收推不出來，不帶入（否則會變成負數改記另一邊）
    ar = total - dep_net - dep_tax if _known(inp, p, "total") else 0
    _require(inp, ar >= 0, "訂金扣抵大於出貨總額")
    order_no = _text(p.get("channel_order_no"))
    out = _Lines(inp)
    ar_line = out.dr(
        "ar", ar, party=party, due_date=_date(p.get("due_date")), channel_order_no=order_no
    )
    out.dr("advance_receipts", dep_net, party=customer)
    out.dr("output_vat", dep_tax)
    out.cr("sales_revenue", net)
    out.cr("output_vat", tax)
    matches: list[AutoMatch] = []
    order_id = _uuid(p.get("order_id"))
    if dep_net and customer is not None and order_id is not None:
        matches.append(
            AutoMatch("advance_receipts", customer[0], customer[1], "sal_order", order_id)
        )
    overrides: dict[int, ItemOverride] = {}
    if p.get("payment_status") == "paid" and ar_line is not None:
        paid_note = _text(inp.extra.get("payment_note"))
        what = f"官網已收款（{paid_note}）" if paid_note else "官網已收款"
        overrides[ar_line] = ItemOverride(note=f"{what}，等款項入帳後沖銷")
    summary = (
        f"出貨單 {inp.doc_no or ''} 出貨給{who}，還沒收錢：記一筆應收帳款 {yuan(ar)} 元，"
        f"其中銷貨收入 {yuan(net)} 元、銷項稅額 {yuan(tax)} 元"
    )
    if dep_net or dep_tax:
        summary += f"；訂金抵 {yuan(dep_net + dep_tax)} 元"
    return RuleOutput(
        out.lines, summary, inp.occurred_on, auto_match=matches, item_overrides=overrides
    )


def sales_return(inp: RuleInput) -> RuleOutput:
    p = inp.payload
    net, tax, total, dep_net, dep_tax = _sales_totals(inp)
    goods = _key(inp, p, "goods_net", "退貨未稅金額")
    allowance = _key(inp, p, "allowance_net", "折讓未稅金額")
    _require(inp, goods + allowance == net, "退貨與折讓合計不等於未稅金額")
    party, who = _sales_party(inp)
    customer = _customer(inp, dep_net != 0 or dep_tax != 0)
    ar = total - dep_net - dep_tax if _known(inp, p, "total") else 0
    out = _Lines(inp)
    out.dr("sales_return", goods)
    out.dr("sales_allowance", allowance)
    out.dr("output_vat", tax)
    out.cr("ar", ar, party=party, channel_order_no=_text(p.get("channel_order_no")))
    advance = out.cr("advance_receipts", dep_net, party=customer)
    out.cr("output_vat", dep_tax)
    matches: list[AutoMatch] = []
    shipment_id = _uuid(p.get("shipment_id"))
    if party is not None and shipment_id is not None:
        matches.append(AutoMatch("ar", party[0], party[1], "sal_shipment", shipment_id))
    overrides: dict[int, ItemOverride] = {}
    order_id = _uuid(p.get("order_id"))
    if advance is not None and order_id is not None:
        # 退回的訂金扣抵回到訂單的預收，之後再出貨扣抵時找得到
        overrides[advance] = ItemOverride(
            doc_kind="sal_order", doc_id=order_id, doc_no=inp.names.get("order_no")
        )
    shipment_no = inp.names.get("shipment_no") or ""
    summary = (
        f"{who} 退貨／折讓（{inp.doc_no or ''}，原出貨 {shipment_no}）：應收減少 {yuan(ar)} 元"
    )
    if dep_net or dep_tax:
        summary += f"；退回訂金扣抵 {yuan(dep_net + dep_tax)} 元"
    return RuleOutput(
        out.lines, summary, inp.occurred_on, auto_match=matches, item_overrides=overrides
    )


def store_sale(inp: RuleInput) -> RuleOutput:
    p = inp.payload
    gross = _sum(inp, p.get("gross_by_tax"), "含稅銷售額")
    tax = _sum(inp, p.get("tax_by_tax"), "稅額")
    payments = p.get("payments")
    cash = _key(inp, payments, "cash", "現金收款")
    card = _key(inp, payments, "card", "信用卡收款")
    other = _key(inp, payments, "other", "其他收款")
    _require(inp, cash + card + other == gross, "收款合計不等於銷售額")
    out = _Lines(inp)
    out.dr("cash", cash + other)
    out.dr("card_receivable", card)
    out.cr("sales_revenue", gross - tax)
    out.cr("output_vat", tax)
    day = _date(p.get("business_date")) or inp.occurred_on
    numbers = p.get("invoice_nos")
    voided = p.get("voided_invoice_nos")
    # 收銀機標示作廢的發票不是銷售，不算筆數（裁定 R-33；舊的事件沒有這個鍵）
    valid = set(numbers) if isinstance(numbers, list) else set()
    if isinstance(voided, list):
        valid -= set(voided)
    count = f" {len(valid)} 筆" if valid else ""
    store = _name(inp, "warehouse", "門市")
    summary = (
        f"{store} {md(day)} 門市銷售{count}：收現金 {yuan(cash + other)} 元、"
        f"信用卡 {yuan(card)} 元，銷貨收入 {yuan(gross - tax)} 元，銷項稅額 {yuan(tax)} 元"
    )
    returns = p.get("returns_total")
    if isinstance(returns, int) and not isinstance(returns, bool) and returns:
        summary += f"（含退貨 {yuan(returns)} 元）"
    return RuleOutput(out.lines, summary, inp.occurred_on)


def deposit_invoiced(inp: RuleInput) -> RuleOutput:
    p = inp.payload
    net = _key(inp, p, "net", "訂金未稅金額")
    tax = _key(inp, p, "tax", "訂金稅額")
    total = _key(inp, p, "total", "訂金總額")
    _require(inp, net + tax == total, "未稅金額加稅額不等於總額")
    customer = _party(inp, "customer", "customer_id", "客戶")
    number = _text(p.get("invoice_no"))
    out = _Lines(inp)
    out.dr(
        "ar",
        total,
        party=customer,
        due_date=_date(p.get("invoice_date")) or inp.occurred_on,
        invoice_no=number,
    )
    out.cr("advance_receipts", net, party=customer, invoice_no=number)
    out.cr("output_vat", tax, invoice_no=number)
    who = _name(inp, "customer", "客戶")
    summary = (
        f"開立訂金發票 {number or ''} 給{who}：應收 {yuan(total)} 元，"
        f"其中預收貨款 {yuan(net)} 元、銷項稅額 {yuan(tax)} 元"
    )
    return RuleOutput(out.lines, summary, inp.occurred_on)


def _cost_period_closed(inp: RuleInput) -> RuleOutput:
    # cost_rules 使用本檔的型別，在呼叫時才載入（避免循環 import）
    from src.modules.erp.accounting.posting import cost_rules

    return cost_rules.cost_period_closed(inp)


RULES: dict[str, Rule] = {
    RECEIPT: receipt,
    PURCHASE_RETURN: purchase_return,
    SUBCONTRACT_FEE: subcontract_fee,
    SHIPMENT: shipment,
    SALES_RETURN: sales_return,
    STORE_SALE: store_sale,
    DEPOSIT_INVOICED: deposit_invoiced,
    COST_CLOSED: _cost_period_closed,
}


def event_label(event_type: str, *, reversal: bool = False) -> str | None:
    label = EVENT_LABELS.get(event_type)
    if label is None:
        return None
    return f"{label}（作廢）" if reversal and not event_type.endswith("_voided") else label
