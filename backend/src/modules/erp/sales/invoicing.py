"""出貨與銷貨退回共用的金額、會計事件與發票請求內容（子專案 2 §5.11、§5.12）。

**金額**（`proportional`）：出貨明細的金額來自訂單明細，退回明細的金額來自出貨明細（扣掉明細
折扣、整張折扣分攤後的 `amount_minor`／`net_minor`，以及過帳事件的未稅、稅額元），一律依「這次
數量 ÷ 來源數量」比例計算，不重新分攤折扣：
- 一般的列：小計分、未稅分以 `round_half_up` 依比例計算；各稅別的元以小計分合計後
  `round_dollars`，含稅單據 `split_inclusive`、未稅單據 `add_tax`，再依小計分 `allocate` 到列；
  每列不超過來源列剩下的金額（「來源 − 已出（已退）− 這張前面的列」），不會讓最後一張變成負數；
- 把來源列出到（退到）全數的那一列（同一來源列有多列時是最後一列）：小計分、未稅分、未稅元、
  稅額元都是「來源 − 已出（已退）− 這張其他列」，累計恰好等於來源列。
直接開的出貨明細（沒有訂單）以 `compute_totals` 計算（單據層級四捨五入）。

**事件與發票請求**：同一份 `Amounts` 同時用在事件 payload 與發票請求內容，兩者金額完全相同。
明細的 `amount`（元）依單據含稅與否：含稅單據是「未稅 + 稅額」，未稅單據是未稅金額。
`due_date`：現金為單據日期，月結為單據日期當月最後一天加客戶交易資料的 `terms_days` 天。
"""

import calendar
import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from src.core import clock
from src.core.tax import TAX_TYPES, add_tax, split_inclusive
from src.core.twd import round_dollars, round_half_up
from src.modules.erp.common.pricing import allocate
from src.modules.erp.common.qty import format_qty
from src.modules.erp.parties.entity import ProfileRow
from src.modules.erp.sales import lines as sl
from src.modules.erp.sales.entity import SalesOrderRow
from src.platform.context import CommandContext

# --- 金額 -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Source:
    """來源列（訂單明細或出貨明細）的數量與全額。"""

    qty: Decimal
    amount: int  # 小計（分，依單據含稅與否）
    net_cents: int  # 未稅（分）
    net: int  # 未稅（元）
    tax: int  # 稅額（元）


ZERO = Source(Decimal(0), 0, 0, 0, 0)


@dataclass
class Amounts:
    """各列的小計分、未稅分、未稅元、稅額元；`groups` 是各稅別的 (未稅, 稅額, 含稅) 元。"""

    cents: list[int]
    net_cents: list[int]
    net: list[int]
    tax: list[int]
    tax_types: list[str]
    groups: dict[str, tuple[int, int, int]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.groups = group_sums(self.tax_types, self.net, self.tax)

    @property
    def total_net(self) -> int:
        return sum(g[0] for g in self.groups.values())

    @property
    def total_tax(self) -> int:
        return sum(g[1] for g in self.groups.values())

    @property
    def total(self) -> int:
        return sum(g[2] for g in self.groups.values())

    def amount(self, i: int, includes_tax: bool) -> int:
        """第 i 列的金額（元）：含稅單據為未稅 + 稅額，未稅單據為未稅。"""
        return self.net[i] + self.tax[i] if includes_tax else self.net[i]


def group_sums(
    tax_types: list[str], net: list[int], tax: list[int]
) -> dict[str, tuple[int, int, int]]:
    out: dict[str, tuple[int, int, int]] = {}
    for kind, n, t in zip(tax_types, net, tax, strict=True):
        gn, gt, _ = out.get(kind, (0, 0, 0))
        out[kind] = (gn + n, gt + t, gn + n + gt + t)
    return out


def split_dollars(
    cents: list[int], tax_types: list[str], includes_tax: bool
) -> tuple[list[int], list[int]]:
    """各列小計分 → 各列未稅元、稅額元：各稅別合計後取整、拆稅，再依小計分分攤。"""
    net = [0] * len(cents)
    tax = [0] * len(cents)
    for kind in dict.fromkeys(tax_types):
        idx = [i for i, t in enumerate(tax_types) if t == kind]
        dollars = round_dollars(sum(cents[i] for i in idx))
        split = split_inclusive if includes_tax else add_tax
        g_net, g_tax, _ = split(dollars, kind)  # type: ignore[arg-type]
        weights = [cents[i] for i in idx]
        for part, target in ((g_net, net), (g_tax, tax)):
            for i, share in zip(idx, allocate(part, weights), strict=True):
                target[i] = share
    return net, tax


def _cap(value: int, remaining: int) -> int:
    """不超過來源列剩下的金額，也不變號（調整列的金額是負數）。"""
    if remaining >= 0:
        return max(0, min(value, remaining))
    return min(0, max(value, remaining))


def proportional(
    rows: list[tuple[uuid.UUID, Decimal, str]],
    source: dict[uuid.UUID, Source],
    done: dict[uuid.UUID, Source],
    includes_tax: bool,
) -> Amounts:
    """`rows` 是 (來源列 id, 這次數量, 稅別)；`done` 是來源列已出（已退）的數量與金額
    （已過帳的其他單據）。見模組說明。"""
    n = len(rows)
    wanted: dict[uuid.UUID, Decimal] = {}
    last: dict[uuid.UUID, int] = {}
    for i, (key, qty, _kind) in enumerate(rows):
        wanted[key] = wanted.get(key, Decimal(0)) + qty
        last[key] = i
    final = {
        last[key] for key, qty in wanted.items() if done.get(key, ZERO).qty + qty >= source[key].qty
    }
    cents = [0] * n
    net_cents = [0] * n
    plain = [i for i in range(n) if i not in final]
    for i in plain:
        key, qty, _kind = rows[i]
        src = source[key]
        ratio = qty / src.qty if src.qty else Decimal(0)
        cents[i] = round_half_up(Decimal(src.amount) * ratio)
        net_cents[i] = round_half_up(Decimal(src.net_cents) * ratio)
    plain_net, plain_tax = split_dollars(
        [cents[i] for i in plain], [rows[i][2] for i in plain], includes_tax
    )
    net = [0] * n
    tax = [0] * n
    for i, a, b in zip(plain, plain_net, plain_tax, strict=True):
        net[i], tax[i] = a, b
    # 依序扣掉這張前面的列；一般的列不超過剩下的金額，最後一列取餘額
    left: dict[uuid.UUID, list[int]] = {}
    for i, (key, _qty, _kind) in enumerate(rows):
        src, prior = source[key], done.get(key, ZERO)
        rem = left.setdefault(
            key,
            [
                src.amount - prior.amount,
                src.net_cents - prior.net_cents,
                src.net - prior.net,
                src.tax - prior.tax,
            ],
        )
        values = [cents, net_cents, net, tax]
        for slot, target in enumerate(values):
            target[i] = rem[slot] if i in final else _cap(target[i], rem[slot])
            rem[slot] -= target[i]
    return Amounts(cents, net_cents, net, tax, [r[2] for r in rows])


def allowance_amounts(
    allowance_cents: list[int], tax_types: list[str], includes_tax: bool
) -> tuple[list[int], list[int]]:
    """純折讓列的未稅元、稅額元（依單據含稅與否，同 `split_dollars`）。"""
    return split_dollars(allowance_cents, tax_types, includes_tax)


# --- 買方與付款條件 -----------------------------------------------------------------------


@dataclass(frozen=True)
class Party:
    """出貨或退回的買方與條件：來自訂單（有的話）與客戶交易資料。"""

    order: SalesOrderRow | None
    customer_id: uuid.UUID | None
    customer_name: str | None
    profile: ProfileRow | None

    @property
    def tax_id(self) -> str | None:
        if self.order is not None and self.order.buyer_tax_id:
            return self.order.buyer_tax_id
        return self.profile.tax_id if self.profile is not None else None

    @property
    def terms_days(self) -> int:
        return self.profile.terms_days if self.profile is not None else 0

    def buyer(self) -> dict[str, Any]:
        """發票請求的買方欄位。"""
        order = self.order
        buyer = (order.buyer if order is not None else None) or {}
        title = (order.invoice_title if order is not None else None) or (
            self.profile.invoice_title if self.profile is not None else None
        )
        address = buyer.get("address") or (
            self.profile.billing_address if self.profile is not None else None
        )
        return {
            "buyer_tax_id": self.tax_id,
            "buyer_name": title or self.customer_name or buyer.get("name"),
            "buyer_email": buyer.get("email"),
            "buyer_address": address,
            "carrier_type": order.carrier_type if order is not None else None,
            "carrier_id_enc": order.carrier_id_enc if order is not None else None,
            "npoban": order.npoban if order is not None else None,
            "want_paper": order.want_paper if order is not None else False,
        }


def party(ctx: CommandContext, customer_id: uuid.UUID | None, order: SalesOrderRow | None) -> Party:
    if order is not None and order.customer_id is not None:
        customer_id = order.customer_id
    name = sl.customer_names(ctx, {customer_id}).get(customer_id) if customer_id else None
    return Party(order, customer_id, name, sl.profile_of(ctx, customer_id))


def due_date(doc_date: date, payment_terms: str, terms_days: int) -> date:
    if payment_terms != "monthly":
        return doc_date
    last = calendar.monthrange(doc_date.year, doc_date.month)[1]
    return date(doc_date.year, doc_date.month, last) + timedelta(days=terms_days)


def common_payload(
    doc_date: date,
    payment_terms: str,
    includes_tax: bool,
    invoice_by: str,
    who: Party,
    amounts: Amounts,
) -> dict[str, Any]:
    """出貨與退回事件共同的鍵（`schema` 到 `total`）。"""
    order = who.order
    return {
        "schema": 1,
        "order_id": str(order.id) if order is not None else None,
        "customer_id": str(who.customer_id) if who.customer_id else None,
        "customer_tax_id": who.tax_id,
        "channel_account_id": (
            str(order.channel_account_id) if order and order.channel_account_id else None
        ),
        "channel_order_no": order.channel_order_no if order is not None else None,
        "invoice_by": invoice_by,
        "payment_status": order.payment_status if order is not None else "unpaid",
        "payment_terms": {"kind": payment_terms, "terms_days": who.terms_days},
        "due_date": due_date(doc_date, payment_terms, who.terms_days).isoformat(),
        "price_includes_tax": includes_tax,
        "net_by_tax": {kind: amounts.groups.get(kind, (0, 0, 0))[0] for kind in TAX_TYPES},
        "tax": amounts.total_tax,
        "total": amounts.total,
    }


def request_content(
    ctx: CommandContext,
    who: Party,
    includes_tax: bool,
    lines: list[dict[str, Any]],
    amounts: Amounts,
    *,
    deposit_applied: list[dict[str, int]] | None = None,
    original_invoice_no: str | None = None,
) -> dict[str, Any]:
    """發票請求內容（§5.12 `InvoiceRequest`）；金額與事件相同。"""
    order = who.order
    return {
        "channel_account_id": (
            str(order.channel_account_id) if order and order.channel_account_id else None
        ),
        "channel_order_no": order.channel_order_no if order is not None else None,
        "occurred_at": clock.iso(ctx.now),
        **who.buyer(),
        "lines": lines,
        "price_includes_tax": includes_tax,
        "net": amounts.total_net,
        "tax": amounts.total_tax,
        "total": amounts.total,
        "deposit_applied": deposit_applied or [],
        "original_invoice_no": original_invoice_no,
    }


def negate_qty(value: str) -> str:
    return format_qty(-Decimal(value))
