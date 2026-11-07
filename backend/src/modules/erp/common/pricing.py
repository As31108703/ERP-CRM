"""單據金額（子專案 2 §5.2，使用地基 §5.10 的 `core/twd`、`core/tax`）。

- 單價與明細小計以整數「分」計；單據的未稅、稅額、含稅以整數「元」計，依稅別分組，
  各組以 `round_dollars` 取整後，含稅單據用 `split_inclusive`、未稅單據用 `add_tax`。
- 明細折扣：折扣百分比或折扣後單價（有折扣後單價時用它）。
- 明細另可有折扣金額（`discount_minor`，分），只從那一列扣除，在整張折扣之前；
- 整張折扣（元）依各明細的**未稅金額比例**分攤（R-F17），調整列（`adjustment`，例如平台負擔的
  折扣）與金額不為正的列不參與分攤；未稅單據的未稅金額就是明細小計，
  含稅單據的應稅明細以 `小計 ÷ (1 + 稅率)` 換算（四捨五入到分），零稅率與免稅明細不換算。
- 折扣的合法範圍只在這裡檢查（`_check_line_discount`、`_check_order_discount`），不合法時
  422 `discount_invalid`：折扣百分比 0–100、折扣後單價不能是負數、整張折扣不能是負數或超過
  明細合計。
- 稅率是參數（預設 `DEFAULT_TAX_RATE`），換算未稅權重與計算稅額都用同一個稅率。
- 分攤一律用 `allocate`：依權重比例無條件捨去，尾差全部放在權重最大的一列（同值取最前面），
  總和恰好等於要分攤的金額。
"""

from dataclasses import dataclass
from decimal import Decimal

from src.core.problem import Problem
from src.core.tax import DEFAULT_TAX_RATE, TaxType, add_tax, split_inclusive
from src.core.twd import decimal_context, require_int, round_dollars, round_half_up

_HUNDRED = Decimal(100)


def allocate(total: int, weights: list[int]) -> list[int]:
    """把 `total` 依 `weights` 的比例分成整數，總和恰好等於 `total`。

    每列先取 `total × 權重 ÷ 權重合計` 的無條件捨去（向負無限大），尾差全部放在權重最大的
    一列（同值取最前面）。權重合計為 0 時整筆放在那一列；沒有明細時回空清單。"""
    require_int(total)
    if not weights:
        return []
    for w in weights:
        require_int(w, "權重")
    biggest = max(range(len(weights)), key=lambda i: (weights[i], -i))
    whole = sum(weights)
    if whole == 0:
        out = [0] * len(weights)
        out[biggest] = total
        return out
    out = [total * w // whole for w in weights]
    out[biggest] += total - sum(out)
    return out


@dataclass(frozen=True)
class LineAmountIn:
    unit_price_minor: int
    qty: Decimal
    tax_type: TaxType
    discount_pct: Decimal | None = None
    discounted_unit_price_minor: int | None = None
    # 明細的折扣金額（分），只從這一列扣除，在整張折扣分攤之前
    discount_minor: int = 0
    # 調整列（例如平台負擔的折扣，金額為負）：不分攤整張折扣（權重為 0）
    adjustment: bool = False


# --- 折扣檢查（唯一的地方） ------------------------------------------------------------


def _discount_invalid(message: str) -> Problem:
    return Problem(422, "discount_invalid", message)


def _check_line_discount(line: LineAmountIn) -> None:
    pct = line.discount_pct
    if pct is not None:
        # 浮點數與布林值不是合法的百分比；NaN 比較一律不成立，也會被擋下
        valid = (
            not isinstance(pct, bool)
            and isinstance(pct, Decimal | int)
            and Decimal(pct).is_finite()
            and 0 <= pct <= 100
        )
        if not valid:
            raise _discount_invalid("折扣百分比要填 0 到 100 的數字")
    price = line.discounted_unit_price_minor
    if price is not None and require_int(price, "折扣後單價") < 0:
        raise _discount_invalid("折扣後單價不能是負數")
    if require_int(line.discount_minor, "明細折扣") < 0:
        raise _discount_invalid("明細折扣不能是負數")


def _check_order_discount(order_discount: int, gross_cents: int) -> None:
    require_int(order_discount, "整張折扣")
    if order_discount < 0:
        raise _discount_invalid("整張折扣不能是負數")
    if order_discount * 100 > gross_cents:
        raise _discount_invalid("整張折扣不能超過明細合計")


def line_cents(line: LineAmountIn) -> int:
    """明細小計（分）：`round_half_up(單價 × 數量 × (100 − 折扣%) ÷ 100)`；
    有折扣後單價時為 `round_half_up(折扣後單價 × 數量)`。折扣不合法時 422 discount_invalid。"""
    _check_line_discount(line)
    with decimal_context():
        if line.discounted_unit_price_minor is not None:
            price = Decimal(require_int(line.discounted_unit_price_minor, "折扣後單價"))
            return round_half_up(price * line.qty)
        amount = Decimal(require_int(line.unit_price_minor, "單價")) * line.qty
        if line.discount_pct is not None:
            amount = amount * (_HUNDRED - line.discount_pct) / _HUNDRED
        return round_half_up(amount)


def net_weight(
    cents: int, tax_type: TaxType, price_includes_tax: bool, rate: Decimal = DEFAULT_TAX_RATE
) -> int:
    """分攤用的未稅金額（分）：含稅單據的應稅金額以 `÷ (1 + 稅率)` 換算，其他原樣。"""
    if not price_includes_tax or tax_type != "taxable":
        return cents
    with decimal_context():
        return round_half_up(Decimal(cents) / (1 + rate))


def _after_line_discount(line: LineAmountIn) -> int:
    """明細小計扣掉明細折扣金額（分）；折扣不能超過小計（調整列不能有明細折扣）。"""
    cents = line_cents(line)
    if line.discount_minor:
        if line.adjustment or line.discount_minor > cents:
            raise _discount_invalid("明細折扣不能超過這一列的金額")
        cents -= line.discount_minor
    return cents


@dataclass(frozen=True)
class DocTotals:
    # 扣除整張折扣分攤後的明細小計（分）；未扣折扣的小計以 `line_cents(line)` 取得
    line_cents: list[int]
    # 稅別 → (未稅, 稅額, 含稅)，單位為元；只列出單據上有的稅別
    groups: dict[TaxType, tuple[int, int, int]]
    net: int
    tax: int
    total: int


def compute_totals(
    lines: list[LineAmountIn],
    *,
    price_includes_tax: bool,
    order_discount: int = 0,
    rate: Decimal = DEFAULT_TAX_RATE,
) -> DocTotals:
    """單據合計。`order_discount` 是整張折扣（元），依未稅金額比例分攤到明細後扣除；
    `rate` 是營業稅率。折扣不合法時 422 discount_invalid。"""
    gross = [_after_line_discount(line) for line in lines]
    shared = [not line.adjustment and c > 0 for c, line in zip(gross, lines, strict=True)]
    _check_order_discount(order_discount, sum(c for c, ok in zip(gross, shared, strict=True) if ok))
    discount = allocate(
        order_discount * 100,
        [
            net_weight(c, line.tax_type, price_includes_tax, rate) if ok else 0
            for c, line, ok in zip(gross, lines, shared, strict=True)
        ],
    )
    after = [c - d for c, d in zip(gross, discount, strict=True)]
    sums: dict[TaxType, int] = {}
    for cents, line in zip(after, lines, strict=True):
        sums[line.tax_type] = sums.get(line.tax_type, 0) + cents
    groups: dict[TaxType, tuple[int, int, int]] = {}
    for tax_type, cents in sums.items():
        dollars = round_dollars(cents)
        groups[tax_type] = (
            split_inclusive(dollars, tax_type, rate)
            if price_includes_tax
            else add_tax(dollars, tax_type, rate)
        )
    return DocTotals(
        line_cents=after,
        groups=groups,
        net=sum(g[0] for g in groups.values()),
        tax=sum(g[1] for g in groups.values()),
        total=sum(g[2] for g in groups.values()),
    )


def net_cents_by_line(totals: DocTotals, lines: list[LineAmountIn]) -> list[int]:
    """各明細的未稅金額（分）：各稅別組的未稅元 × 100，依組內明細小計以 `allocate` 分攤。
    總和恰好等於 `totals.net × 100`（存貨入帳金額與應付未稅一致）。"""
    out = [0] * len(lines)
    for tax_type, (net, _tax, _total) in totals.groups.items():
        idx = [i for i, line in enumerate(lines) if line.tax_type == tax_type]
        shares = allocate(net * 100, [totals.line_cents[i] for i in idx])
        for i, share in zip(idx, shares, strict=True):
            out[i] = share
    return out
