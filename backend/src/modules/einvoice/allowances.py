"""折讓證明單與折讓作廢（細部設計 §5.5、§5.6；Task 5）。

- `create_allowance(ctx, inv, …)`：鎖住發票列（FOR UPDATE）後檢查剩餘可折讓額
  （`adjust.remaining_allowable`），兩筆同時折讓同一張發票時只有一筆能通過。超過時：
  - 手動（`auto=False`）→ 422 `allowance_exceeds`「這張發票還能折讓 {剩餘:,} 元，這次要折讓
    {本次:,} 元」；發票不是已開立 → 409 `allowance_not_allowed`。
  - 退回自動產生（`auto=True`，在子專案 2 過帳的同一個交易內）不拋錯（裁定 R-31）：超過的金額
    不超過每個稅別 1 元時扣到剛好等於剩餘額（尾差，單價跟著重算）；剩餘額已是 0、或金額本來就是
    0 時不建立（沒有東西可以折讓）；超過更多、或發票已不能折讓時建立 `rejected` 的折讓並寫白話
    原因，等人處理。
  折讓單號 `next_doc_no(ctx, "AL", 今天)`（例如 `AL-202611-0001`，14 字），存證期限先以建立時間
  計算，開立後以開立時間重算。
- 明細：`amount` 是未稅額、`tax` 是稅額（MIG G0401）。
  - `request_lines`：退回的 `adjustment` 請求 → 明細與金額。請求的 `net/tax` 是含訂金的總額，
    先以 `invoice_amounts` 扣掉 `deposit_applied`（裁定 R-24）；負數調整列以 `net_lines` 併入
    同稅別的列（裁定 R-12）；純折讓列（數量 0）改成數量 1、單價＝金額。
  - `deposit_lines`：訂金扣抵沖回的部分，在訂金發票上折讓一列。
  - `full_lines`：全額折讓（`{full: true}`，Task 13）由剩餘的各稅別金額組成，見函式說明。
  - `manual_lines`：`POST …/allowances` 的明細；單價與發票相同口徑（B2C 含稅、B2B 未稅），
    稅額以整張計算後依金額分攤。
- 送出工作（三段，同 Task 3）：`einvoice.allowance` 開立折讓、`einvoice.void_allowance` 作廢折讓。
  折讓開立成功 → `issued`、事件 `allowance.issued`；由退回觸發時回呼
  `invoice_adjusted(請求, "allowance", 折讓單號, 日期)`（同一請求在銷貨發票上有作廢或折讓時，
  訂金發票上的折讓不回呼，裁定 R-24）。作廢成功 → `voided`、事件 `allowance.voided`。
- **折讓送出沒有確定結果時的復原（Task 4 交接）**：下一次先查詢。模擬加值中心以我方折讓單號查得到；
  綠界只能以它自己的折讓單號查，送出沒有回應時沒有這個號碼，查詢回 `unsupported`。這時**不重送**
  （可能已經開出，重送會重複折讓），改為 `rejected`、保留 `needs_query`、
  `last_error_code = "allowance_unconfirmed"`，請人到綠界廠商後台確認。這張折讓仍計入已折讓金額。
  （不採用「以發票號碼列出折讓、依金額與時間比對」：同一張發票同金額的折讓可能有多張，比對不唯一。）
- 綠界回了折讓單號但沒有折讓時間時，以該單號查詢折讓時間（`GetAllowanceList`），查不到才用現在。
- 折讓作廢的原因只在送出時需要，放在工作 payload（使用者輸入的文字，不含任何密鑰或載具號碼）。
- **人工確認（Task 7）**：`resolve_issue` 處理 `allowance_unconfirmed`——確認已開立（使用者從
  廠商後台抄加值中心的折讓單號與折讓日期，照開立成功記錄、發事件、回呼）或確認沒有開出
  （保持 `rejected`、`needs_query = false`、`allowance_not_issued`，不再計入已折讓金額；由退回
  產生的可依裁定 R-14 補充撤回）；`resolve_void` 處理 `allowance_void_unconfirmed`——確認已作廢
  （`voided`、事件 `allowance.voided`，日期由使用者填）或沒有作廢（清掉提醒，維持已開立）。
  原因必填，寫進稽核。
"""

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlmodel import select

from src.core.problem import Problem
from src.core.tax import add_tax, split_inclusive
from src.core.twd import round_half_up
from src.modules.einvoice import adjust, events, issuing
from src.modules.einvoice.entity import (
    EinvoiceAllowanceLineRow,
    EinvoiceAllowanceRow,
    EinvoiceLineRow,
    EinvoiceRow,
    EinvoiceVoidRow,
)
from src.modules.einvoice.periods import invoice_period, store_deadline, taipei_date
from src.modules.einvoice.providers.base import (
    AllowanceRequest,
    AllowanceResult,
    IssueLine,
    ProviderAck,
    ProviderError,
    VoidAllowanceRequest,
)
from src.modules.einvoice.request_mapping import (
    DEFAULT_DESCRIPTION,
    MSG_NEGATIVE,
    TAX_LABELS,
    Rejected,
    invoice_amounts,
    line_tax_code,
    net_lines,
    tax_code,
)
from src.modules.erp.common import sequence
from src.modules.erp.common.pricing import allocate
from src.platform import audit, jobs
from src.platform.context import CommandContext

ALLOWANCE_KIND = "einvoice.allowance"
VOID_ALLOWANCE_KIND = "einvoice.void_allowance"
RETRY_VOID_ACTION = "einvoice.allowance.void_retry"
DOC_CODE = "AL"
ISSUED_STATUSES = ("issued", "stored")
UNCONFIRMED = "allowance_unconfirmed"
VOID_UNCONFIRMED = "allowance_void_unconfirmed"
MSG_EXCEEDS = "這張發票還能折讓 {remaining:,} 元，這次要折讓 {requested:,} 元"
MSG_EXCEEDS_AUTO = (
    "這張發票還能折讓 {remaining:,} 元，這次退回要折讓 {requested:,} 元，系統沒有開出折讓單。"
    "請確認退回單的金額，或改開手動折讓。"
)
MSG_NOT_ISSUED = "這張發票還沒開立或已經作廢，不能開折讓單"
MSG_NOT_ISSUED_AUTO = (
    "原發票已經作廢或註銷，系統沒有開出這張退回的折讓單。請確認這張退回單是否重複。"
)
MSG_UNCONFIRMED = (
    "送出折讓後沒有收到加值中心的回應，也無法向加值中心查詢這張折讓。"
    "請到加值中心的廠商後台確認是否已經開立，確認前不要重送。"
)
MSG_VOID_UNCONFIRMED = (
    "送出折讓作廢後沒有收到加值中心的回應，也無法向加值中心查詢結果。"
    "請到加值中心的廠商後台確認這張折讓是否已經作廢；還沒作廢的話再作廢一次。"
)
MSG_VOID_NOT_STALLED = "這張折讓單的作廢仍在處理中（或已經有結果），不需要重新送出"
MSG_ZERO = "折讓金額要大於 0 元"
MSG_LINES = "折讓明細的格式不正確"
DEPOSIT_DESCRIPTION = "訂金"
_DESCRIPTION_MAX = 256


@dataclass
class AllowanceLine:
    description: str
    qty: Decimal
    unit_price_minor: int
    amount: int  # 未稅額（元）
    tax: int
    tax_type: str


def _unit_price(amount: int, qty: Decimal) -> tuple[Decimal, int]:
    """純折讓列（數量 0）改成數量 1、單價＝金額；其他依金額 ÷ 數量（分，四捨五入）。"""
    if qty <= 0:
        return Decimal(1), amount * 100
    return qty, round_half_up(Decimal(amount) * 100 / qty)


def _line(description: str, qty: Decimal, amount: int, tax: int, tax_type: str) -> AllowanceLine:
    qty, price = _unit_price(amount, qty)
    return AllowanceLine(description, qty, price, amount, tax, tax_type)


def _tax_type(lines: list[AllowanceLine], fallback: str) -> str:
    codes = {line.tax_type for line in lines}
    if len(codes) == 1:
        return codes.pop()
    if not codes:
        return fallback if fallback in TAX_LABELS else "1"
    return "9"


# --- 明細 ---------------------------------------------------------------------------------


def request_lines(content: dict[str, Any], deposits: list[dict[str, Any]]) -> list[AllowanceLine]:
    """`adjustment` 請求在銷貨發票上的折讓明細（扣掉訂金沖回的部分）；不能折讓時拋 `Rejected`。"""
    amounts = invoice_amounts(content, deposits, "b2b")
    targets = {
        "1": amounts.taxable_net,
        "2": amounts.zero_tax_sales_amount,
        "3": amounts.free_tax_sales_amount,
    }
    if min(*targets.values(), amounts.taxable_tax) < 0:
        raise Rejected("negative_lines", MSG_NEGATIVE.format(label="部分"))
    try:
        netted = net_lines(list(content.get("lines") or []))
    except ValueError:
        raise Rejected("negative_lines", MSG_NEGATIVE.format(label="部分")) from None
    out: list[AllowanceLine] = []
    for code, goal in targets.items():
        group = [line for line in netted if line_tax_code(line) == code]
        if goal <= 0 and (code != "1" or amounts.taxable_tax <= 0):
            continue
        if not group:
            group = [{"description": DEFAULT_DESCRIPTION, "qty": "1", "amount": max(goal, 1)}]
        shares = allocate(goal, [max(int(line["amount"]), 0) for line in group])
        taxes = allocate(amounts.taxable_tax, shares) if code == "1" else [0] * len(shares)
        for line, share, tax in zip(group, shares, taxes, strict=True):
            if share <= 0 and tax <= 0:
                continue
            description = (line.get("description") or "").strip() or DEFAULT_DESCRIPTION
            out.append(_line(description, Decimal(str(line.get("qty") or "0")), share, tax, code))
    return out


def deposit_lines(
    ctx: CommandContext, dep_inv: EinvoiceRow, net: int, tax: int
) -> list[AllowanceLine]:
    first = ctx.db.execute(
        select(EinvoiceLineRow)
        .where(EinvoiceLineRow.invoice_id == dep_inv.id)
        .order_by(EinvoiceLineRow.seq)  # type: ignore[arg-type]
        .limit(1)
    ).scalar_one_or_none()
    description = first.description if first is not None else DEPOSIT_DESCRIPTION
    code = "1" if tax > 0 else (first.tax_type if first is not None else "1")
    return [_line(description, Decimal(1), net, tax, code)]


def _decimal(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise Problem(422, "payload_invalid", MSG_LINES)
    try:
        out = Decimal(str(value))
    except ArithmeticError:
        raise Problem(422, "payload_invalid", MSG_LINES) from None
    if not out.is_finite() or out <= 0 or out > Decimal("999999999"):
        raise Problem(422, "payload_invalid", "折讓明細的數量要大於 0")
    return out


def manual_lines(inv: EinvoiceRow, raw: object) -> list[AllowanceLine]:
    """`[{description, qty, unit_price_minor, tax_type}]` → 明細。單價口徑同發票：B2C 含稅、B2B
    未稅；應稅部分的稅額以整張計算，依金額分攤到各列。"""
    if not isinstance(raw, list) or not raw or len(raw) > 200:
        raise Problem(422, "payload_invalid", MSG_LINES)
    parsed: list[tuple[str, Decimal, int, str, int]] = []
    for n, item in enumerate(raw, start=1):
        if not isinstance(item, dict) or not set(item) <= {
            "description",
            "qty",
            "unit_price_minor",
            "tax_type",
        }:
            raise Problem(422, "payload_invalid", f"折讓明細第 {n} 列的欄位不正確")
        description = item.get("description")
        if not isinstance(description, str) or not description.strip():
            raise Problem(422, "payload_invalid", f"折讓明細第 {n} 列要填品名")
        if len(description) > _DESCRIPTION_MAX:
            raise Problem(422, "payload_invalid", f"折讓明細第 {n} 列的品名太長")
        qty = _decimal(item.get("qty"))
        price = item.get("unit_price_minor")
        if isinstance(price, bool) or not isinstance(price, int) or not 0 <= price <= 10**13:
            raise Problem(422, "payload_invalid", f"折讓明細第 {n} 列的單價不正確")
        try:
            code = tax_code(str(item.get("tax_type") or "taxable"))
        except ValueError:
            raise Problem(422, "payload_invalid", f"折讓明細第 {n} 列的稅別不正確") from None
        amount = round_half_up(qty * price / 100)
        parsed.append((description.strip(), qty, price, code, amount))
    taxable = [p[4] for p in parsed if p[3] == "1"]
    if inv.kind == "b2c":
        _net, tax_total, _ = split_inclusive(sum(taxable), "taxable")
    else:
        _net, tax_total, _ = add_tax(sum(taxable), "taxable")
    taxes = iter(allocate(tax_total, taxable))
    out: list[AllowanceLine] = []
    for description, qty, price, code, amount in parsed:
        tax = next(taxes) if code == "1" else 0
        net = amount - tax if inv.kind == "b2c" else amount
        out.append(AllowanceLine(description, qty, price, net, tax, code))
    return out


FULL_DESCRIPTION = "全額折讓"


def full_lines(ctx: CommandContext, inv: EinvoiceRow) -> list[AllowanceLine]:
    """全額折讓（`POST …/allowances {full: true}`，Task 13）：每個稅別的剩餘未稅額與稅額＝發票保存
    的金額減去仍然有效的折讓明細（`adjust.live_allowances_filter`），依發票明細的金額分攤到同稅別
    的各列（沒有明細時一列「全額折讓」）。不重算稅額，合計等於剩餘可折讓額；單價口徑同手動折讓
    （B2C 含稅、B2B 未稅）。發票不是已開立或沒有可折讓的金額時由 `create_allowance` 擋下。"""
    remaining = {
        "1": [inv.taxable_net, inv.taxable_tax],
        "2": [inv.zero_tax_sales_amount, 0],
        "3": [inv.free_tax_sales_amount, 0],
    }
    used = ctx.db.execute(
        select(
            EinvoiceAllowanceLineRow.tax_type,
            EinvoiceAllowanceLineRow.amount,
            EinvoiceAllowanceLineRow.tax,
        )
        .join(
            EinvoiceAllowanceRow,
            EinvoiceAllowanceRow.id == EinvoiceAllowanceLineRow.allowance_id,  # type: ignore[arg-type]
        )
        .where(EinvoiceAllowanceRow.invoice_id == inv.id, *adjust.live_allowances_filter())
    ).all()
    for code, amount, tax in used:
        if code in remaining:
            remaining[code][0] -= int(amount)
            remaining[code][1] -= int(tax)
    invoice_lines = list(
        ctx.db.execute(
            select(EinvoiceLineRow)
            .where(EinvoiceLineRow.invoice_id == inv.id)
            .order_by(EinvoiceLineRow.seq)  # type: ignore[arg-type]
        ).scalars()
    )
    out: list[AllowanceLine] = []
    for code, (net, tax) in remaining.items():
        net, tax = max(net, 0), max(tax, 0)
        if net <= 0 and tax <= 0:
            continue
        group = [line for line in invoice_lines if line.tax_type == code and line.amount > 0]
        names = [line.description for line in group] or [FULL_DESCRIPTION]
        weights = [line.amount for line in group] or [1]
        for name, share_net, share_tax in zip(
            names, allocate(net, weights), allocate(tax, weights), strict=True
        ):
            if share_net <= 0 and share_tax <= 0:
                continue
            price = share_net + share_tax if inv.kind == "b2c" else share_net
            out.append(AllowanceLine(name, Decimal(1), price * 100, share_net, share_tax, code))
    return out


# --- 建立 ---------------------------------------------------------------------------------


def lock_allowance(ctx: CommandContext, allowance_id: uuid.UUID) -> EinvoiceAllowanceRow | None:
    company = ctx.require_workspace()
    return ctx.db.execute(
        select(EinvoiceAllowanceRow)
        .where(
            EinvoiceAllowanceRow.company_id == company.id,
            EinvoiceAllowanceRow.id == allowance_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _touch(ctx: CommandContext, row: EinvoiceAllowanceRow) -> None:
    row.updated_at = ctx.now
    row.row_version += 1
    ctx.db.add(row)


def _clamp(lines: list[AllowanceLine], excess: int) -> None:
    """自動折讓的尾差：從金額大的列扣掉 `excess` 元（先扣未稅額，不夠再扣稅額），並重算單價。"""
    for field in ("amount", "tax"):
        for line in sorted(lines, key=lambda x: -(x.amount + x.tax)):
            if excess <= 0:
                break
            take = min(getattr(line, field), excess)
            setattr(line, field, getattr(line, field) - take)
            excess -= take
    for line in lines:
        line.qty, line.unit_price_minor = _unit_price(line.amount, line.qty)


def create_allowance(
    ctx: CommandContext,
    inv: EinvoiceRow,
    *,
    source_kind: str,
    source_id: uuid.UUID | None,
    request_id: int | None,
    lines: list[AllowanceLine],
    amount: int,
    tax_amount: int,
    reason: str | None,
    auto: bool = False,
    problem: Rejected | None = None,
) -> uuid.UUID | None:
    """建立折讓並排入開立（見模組說明）；`problem` 不是 None 時直接建為 `rejected`。自動折讓
    沒有東西可以折讓（金額是 0，或扣掉尾差後是 0）時不建立，回 None。"""
    locked = issuing.lock_invoice(ctx, inv.id)
    if locked is None:
        raise Problem(404, "record_missing", "找不到這張發票")
    if problem is None and locked.status not in ISSUED_STATUSES:
        if not auto:
            raise Problem(409, "allowance_not_allowed", MSG_NOT_ISSUED)
        problem = Rejected("invoice_not_issued", MSG_NOT_ISSUED_AUTO)
    total = amount + tax_amount
    if problem is None and total <= 0:
        if auto:
            return None
        raise Problem(422, "payload_invalid", MSG_ZERO)
    remaining = adjust.remaining_allowable(ctx.db, locked)
    if problem is None and total > remaining:
        excess = total - remaining
        if not auto:
            raise Problem(
                422,
                "allowance_exceeds",
                MSG_EXCEEDS.format(remaining=remaining, requested=total),
                detail={"remaining": remaining, "requested": total},
            )
        if excess <= max(len({line.tax_type for line in lines}), 1):
            if remaining <= 0:
                return None  # 尾差而已，已經沒有可以折讓的金額
            _clamp(lines, excess)
            amount = sum(line.amount for line in lines)
            tax_amount = sum(line.tax for line in lines)
            total = amount + tax_amount
        else:
            problem = Rejected(
                "allowance_exceeds", MSG_EXCEEDS_AUTO.format(remaining=remaining, requested=total)
            )
    lines = [line for line in lines if line.amount > 0 or line.tax > 0]
    row = EinvoiceAllowanceRow(
        company_id=locked.company_id,
        invoice_id=locked.id,
        allowance_number=sequence.next_doc_no(ctx, DOC_CODE, taipei_date(ctx.now)),
        source_kind=source_kind,
        source_id=source_id,
        request_id=request_id,
        tax_type=_tax_type(lines, locked.tax_type),
        amount=max(amount, 0),
        tax_amount=max(tax_amount, 0),
        total=max(amount, 0) + max(tax_amount, 0),
        reason=reason,
        status="rejected" if problem else "queued",
        store_deadline_at=store_deadline(ctx.now, locked.kind),  # type: ignore[arg-type]
        last_error_code=problem.code if problem else None,
        last_error_message=problem.message if problem else None,
        created_at=ctx.now,
        updated_at=ctx.now,
    )
    ctx.db.add(row)
    ctx.db.flush()
    for seq, line in enumerate(lines, start=1):
        ctx.db.add(
            EinvoiceAllowanceLineRow(
                allowance_id=row.id,
                seq=seq,
                description=line.description,
                qty=line.qty,
                unit_price_minor=line.unit_price_minor,
                amount=line.amount,
                tax=line.tax,
                tax_type=line.tax_type,
            )
        )
    ctx.db.flush()
    if row.status == "queued":
        enqueue(ctx, row)
    return row.id


# --- 排入 ---------------------------------------------------------------------------------


def job_key(kind: str, allowance_id: uuid.UUID, generation: int, attempt: int, step: str) -> str:
    return f"{kind}:{allowance_id}:{generation}:{attempt}:{step}"


def enqueue(
    ctx: CommandContext, row: EinvoiceAllowanceRow, kind: str = ALLOWANCE_KIND, **extra: Any
) -> None:
    """開立（`einvoice.allowance`）或作廢（`einvoice.void_allowance`，`extra` 帶作廢原因）。"""
    row.send_generation += 1
    ctx.db.add(row)
    ctx.db.flush()
    jobs.enqueue(
        ctx,
        kind,
        {
            "company_id": str(row.company_id),
            "allowance_id": str(row.id),
            "generation": row.send_generation,
            **extra,
        },
        dedup_key=f"{kind}:{row.id}:{row.send_generation}",
    )


# 提醒裡的下一步只寫做得到的動作：折讓作廢不會回寫退回單（退回單仍記著已開立折讓、不能再作廢），
# 所以要調整時另開庫存調整單或訂單（SP6 審查 I-1）。前端照登這一句，不另寫說明。
MSG_AUTO_VOID_WARNING = (
    "這張折讓單是系統依{doc}自動開立的。作廢折讓單只會作廢電子發票上的折讓："
    "庫存與銷貨不會自動調整，退回單也維持原狀（不能再作廢）。"
    "如需調整庫存，請另開庫存調整單；如需重新認列銷貨，請另開訂單並出貨"
)


def request_doc_no(db: Any, request_id: int) -> str | None:
    """調整請求（銷貨退回）的來源單號。"""
    from src.modules.erp.invoice_requests import InvoiceRequestRow

    request = db.get(InvoiceRequestRow, request_id)
    return request.source_doc_no if request is not None else None


def void_warning(db: Any, row: EinvoiceAllowanceRow) -> str | None:
    """系統自動開立的折讓（由銷貨退回的調整請求產生，`request_id` 有值）作廢前的提醒：作廢不會
    調整庫存與銷貨（SP6 使用者決定）。使用者自己開的折讓回 None。"""
    if row.request_id is None:
        return None
    doc_no = request_doc_no(db, row.request_id)
    return MSG_AUTO_VOID_WARNING.format(doc=f"銷貨退回 {doc_no} " if doc_no else "銷貨退回")


def void_dedup_key(row: EinvoiceAllowanceRow) -> str:
    """目前這一世代的折讓作廢工作的 `dedup_key`。"""
    return f"{VOID_ALLOWANCE_KIND}:{row.id}:{row.send_generation}"


def void_stalled(db: Any, row: EinvoiceAllowanceRow) -> bool:
    """作廢中（`void_pending`）而作廢工作已停止重試（`dead` 或不存在）。"""
    if row.status != "void_pending":
        return False
    return bool(issuing.stalled_jobs(db, row.company_id, [void_dedup_key(row)]))


def retry_void(ctx: CommandContext, row: EinvoiceAllowanceRow) -> None:
    """重新送出停止重試的折讓作廢（呼叫端已依序鎖住發票與折讓；SP4 最終審查 I-1）：以新的世代
    排入，作廢原因沿用上一次的工作，`needs_query` 保留（先查詢）。"""
    from src.platform.jobs import JobRow

    if not void_stalled(ctx.db, row):
        raise Problem(409, "allowance_status", MSG_VOID_NOT_STALLED)
    payload = ctx.db.execute(
        select(JobRow.payload).where(
            JobRow.company_id == row.company_id, JobRow.dedup_key == void_dedup_key(row)
        )
    ).scalar_one_or_none()
    reason = str((payload or {}).get("reason") or "")
    _touch(ctx, row)
    enqueue(ctx, row, VOID_ALLOWANCE_KIND, reason=reason)
    audit.note(
        ctx,
        target_kind="einvoice_allowance",
        target_id=str(row.id),
        changes={"send_generation": row.send_generation},
    )


def request_void(ctx: CommandContext, row: EinvoiceAllowanceRow, reason: str) -> None:
    """折讓作廢：呼叫端已鎖住發票與折讓。`issued|stored` → `void_pending` 並排入作廢。"""
    before = row.status
    row.status = "void_pending"
    row.needs_query = False
    _touch(ctx, row)
    ctx.db.flush()
    enqueue(ctx, row, VOID_ALLOWANCE_KIND, reason=reason)
    audit.note(
        ctx,
        target_kind="einvoice_allowance",
        target_id=str(row.id),
        changes={"status": {"from": before, "to": row.status}, "reason": reason},
    )


# --- 開始段與結果段 -----------------------------------------------------------------------


def _lock_pair(
    ctx: CommandContext, allowance_id: uuid.UUID
) -> tuple[EinvoiceRow, EinvoiceAllowanceRow] | None:
    """先鎖發票、再鎖折讓（與命令同一個順序）。"""
    company = ctx.require_workspace()
    invoice_id = ctx.db.execute(
        select(EinvoiceAllowanceRow.invoice_id).where(
            EinvoiceAllowanceRow.company_id == company.id,
            EinvoiceAllowanceRow.id == allowance_id,
        )
    ).scalar_one_or_none()
    if invoice_id is None:
        return None
    inv = issuing.lock_invoice(ctx, invoice_id)
    row = lock_allowance(ctx, allowance_id)
    if inv is None or row is None:
        return None
    return inv, row


def _begin(ctx: CommandContext, row: EinvoiceAllowanceRow) -> str:
    if row.needs_query:
        if row.status == "queued":
            row.status = "issuing"
            _touch(ctx, row)
            ctx.db.flush()
        return issuing.QUERY
    if row.status == "queued":
        row.status = "issuing"
    row.attempts += 1
    row.needs_query = True
    _touch(ctx, row)
    ctx.db.flush()
    return issuing.SEND


def begin_issue(ctx: CommandContext, allowance_id: uuid.UUID, generation: int) -> str:
    pair = _lock_pair(ctx, allowance_id)
    if pair is None:
        return issuing.SKIP
    _inv, row = pair
    if row.send_generation != generation or row.status not in ("queued", "issuing"):
        return issuing.SKIP
    return _begin(ctx, row)


def begin_void(ctx: CommandContext, allowance_id: uuid.UUID, generation: int) -> str:
    pair = _lock_pair(ctx, allowance_id)
    if pair is None:
        return issuing.SKIP
    _inv, row = pair
    if row.send_generation != generation or row.status != "void_pending":
        return issuing.SKIP
    return _begin(ctx, row)


def _failure(ctx: CommandContext, row: EinvoiceAllowanceRow, err: ProviderError, step: str) -> str:
    status, needs_query = issuing.failure_state(err, step)
    if err.code == UNCONFIRMED:
        needs_query = True
    row.needs_query = needs_query
    row.last_error_code = err.code
    row.last_error_message = issuing.mask(ctx, err.message)
    return status


def finish_issue(
    ctx: CommandContext,
    allowance_id: uuid.UUID,
    outcome: AllowanceResult | ProviderError,
    step: str = issuing.SEND,
) -> str | None:
    pair = _lock_pair(ctx, allowance_id)
    if pair is None:
        return None
    inv, row = pair
    if row.status != "issuing":
        return None
    before = row.status
    if isinstance(outcome, AllowanceResult):
        record_issued(ctx, inv, row, outcome)
    else:
        row.status = _failure(ctx, row, outcome, step)
        _touch(ctx, row)
        ctx.db.flush()
    _note(ctx, row, before)
    return str(row.id)


def finish_void(
    ctx: CommandContext,
    allowance_id: uuid.UUID,
    outcome: ProviderAck | ProviderError,
    step: str = issuing.SEND,
) -> str | None:
    pair = _lock_pair(ctx, allowance_id)
    if pair is None:
        return None
    _inv, row = pair
    if row.status != "void_pending":
        return None
    before = row.status
    if isinstance(outcome, ProviderAck):
        row.status = "voided"
        row.needs_query = False
        row.last_error_code = None
        row.last_error_message = None
        _touch(ctx, row)
        ctx.db.flush()
        events.emit_allowance_voided(ctx, row, taipei_date(ctx.now))
    else:
        status = _failure(ctx, row, outcome, step)
        # 作廢沒有成功：仍是待作廢（重試）或回到已開立（被退回，等人處理；已確認存證的回到
        # stored，T5 M-5）
        restored = "stored" if row.stored_at is not None else "issued"
        row.status = restored if status == "rejected" else "void_pending"
        _touch(ctx, row)
        ctx.db.flush()
    _note(ctx, row, before)
    return str(row.id)


def record_stored(ctx: CommandContext, allowance_id: uuid.UUID) -> str | None:
    """加值中心已上傳大平台（Task 13 存證確認）：`issued` → `stored`、寫 `stored_at`；作廢處理中
    收到的只記下 `stored_at`（作廢被退件時依它回到 `stored`，T5 M-5）。"""
    pair = _lock_pair(ctx, allowance_id)
    if pair is None:
        return None
    _inv, row = pair
    if row.stored_at is not None or row.status not in ("issued", "void_pending"):
        return None
    before = row.status
    row.stored_at = ctx.now
    if row.status == "issued":
        row.status = "stored"
    _touch(ctx, row)
    ctx.db.flush()
    _note(ctx, row, before)
    return str(row.id)


def _note(ctx: CommandContext, row: EinvoiceAllowanceRow, before: str) -> None:
    changes = {"status": {"from": before, "to": row.status}} if before != row.status else None
    audit.note(ctx, target_kind="einvoice_allowance", target_id=str(row.id), changes=changes)


def record_issued(
    ctx: CommandContext, inv: EinvoiceRow, row: EinvoiceAllowanceRow, result: AllowanceResult
) -> None:
    assert result.issued_at is not None
    issued_on = taipei_date(result.issued_at)
    row.provider_allowance_no = result.provider_allowance_no or row.provider_allowance_no
    row.issued_at = result.issued_at
    row.recorded_at = ctx.now
    row.period = invoice_period(issued_on)
    row.store_deadline_at = store_deadline(result.issued_at, inv.kind)  # type: ignore[arg-type]
    row.status = "issued"
    row.needs_query = False
    row.last_error_code = None
    row.last_error_message = None
    _touch(ctx, row)
    ctx.db.flush()
    events.emit_allowance_issued(ctx, row, inv)
    if row.request_id is not None and _reports_adjustment(ctx, inv, row):
        issuing.enqueue_callback(
            ctx, row.request_id, "adjusted", row.allowance_number, issued_on, "allowance"
        )


def _reports_adjustment(ctx: CommandContext, inv: EinvoiceRow, row: EinvoiceAllowanceRow) -> bool:
    """`invoice_adjusted` 只回報一個結果（裁定 R-24）：銷貨發票上的折讓；銷貨發票上沒有這個請求的
    作廢或折讓時（訂金涵蓋整張出貨），回報這個請求在訂金發票上的第一張折讓。"""
    if inv.request_kind != "deposit":
        return True
    company_id = row.company_id
    sale_void = ctx.db.execute(
        select(EinvoiceVoidRow.id)
        .where(
            EinvoiceVoidRow.company_id == company_id,
            EinvoiceVoidRow.request_id == row.request_id,
            EinvoiceVoidRow.status.not_in(("withdrawn", "rejected")),  # type: ignore[attr-defined]
        )
        .limit(1)
    ).first()
    if sale_void is not None:
        return False
    siblings = ctx.db.execute(
        select(EinvoiceAllowanceRow.id, EinvoiceRow.request_kind)
        .join(EinvoiceRow, EinvoiceRow.id == EinvoiceAllowanceRow.invoice_id)  # type: ignore[arg-type]
        .where(
            EinvoiceAllowanceRow.company_id == company_id,
            EinvoiceAllowanceRow.request_id == row.request_id,
            EinvoiceAllowanceRow.status != "withdrawn",
        )
        .order_by(EinvoiceAllowanceRow.created_at, EinvoiceAllowanceRow.id)  # type: ignore[arg-type]
    ).all()
    if any(kind != "deposit" for _id, kind in siblings):
        return False
    return bool(siblings) and siblings[0][0] == row.id


# --- 人工確認沒有確定結果的折讓（Task 7）-------------------------------------------------

RESOLVE_ISSUED, RESOLVE_NOT_ISSUED = "issued", "not_issued"
RESOLVE_VOIDED, RESOLVE_NOT_VOIDED = "voided", "not_voided"
NOT_ISSUED = "allowance_not_issued"
MSG_CONFIRMED_NOT_ISSUED = (
    "已確認加值中心沒有開出這張折讓單，不計入已折讓金額。還需要折讓的話請重新開立折讓單"
    "（由退回產生的，可以作廢退回單後重新過帳）。"
)
MSG_NOT_UNCONFIRMED = "這張折讓單目前不是「等人確認是否已開立」的狀態"
MSG_NOT_VOID_UNCONFIRMED = "這張折讓單目前不是「等人確認是否已作廢」的狀態"


def unconfirmed(row: EinvoiceAllowanceRow) -> bool:
    """送出後沒有確定結果、也查不到：等人到加值中心後台確認是否已開立。"""
    return row.status == "rejected" and row.needs_query and row.last_error_code == UNCONFIRMED


def void_unconfirmed(row: EinvoiceAllowanceRow) -> bool:
    """作廢送出後沒有確定結果、也查不到：等人確認是否已作廢（折讓仍是已開立）。"""
    return row.status in ISSUED_STATUSES and row.last_error_code == VOID_UNCONFIRMED


def void_requested_at(db: Any, row: EinvoiceAllowanceRow) -> Any:
    """這張折讓目前這一次作廢是什麼時候送出的：作廢工作（`dedup_key` 含世代）的建立時間。"""
    from src.platform.jobs import JobRow

    return db.execute(
        select(JobRow.created_at).where(
            JobRow.company_id == row.company_id, JobRow.dedup_key == void_dedup_key(row)
        )
    ).scalar_one_or_none()


def check_period_open(ctx: CommandContext, day: Any, what: str) -> None:
    """人工確認的日期不能落在已結帳的月份或已申報的營業稅期（公司有啟用會計時；用子專案 3 的
    檢查）。"""
    company = ctx.require_workspace()
    if "accounting" not in (company.modules or []):
        return
    from src.modules.erp.accounting import api as acc_api
    from src.modules.erp.accounting.vat import periods as vat_periods

    if acc_api.period_locked_for_command(ctx.db, company.id, day.strftime("%Y%m")):
        raise Problem(
            409,
            "period_locked",
            f"{what}所在的 {day.month} 月已經結帳，請記帳士重新開啟該期間後再確認",
        )
    period = vat_periods.period_of(day, adjust.vat_cycle(ctx.db, company.id))
    if vat_periods.is_filed(ctx.db, company.id, period, lock=True):
        raise Problem(
            409,
            "vat_period_filed",
            f"{what}所在的營業稅期已經申報，請記帳士重新開啟該期間後再確認",
            detail={"vat_period": period},
        )


def resolve_issue(
    ctx: CommandContext,
    inv: EinvoiceRow,
    row: EinvoiceAllowanceRow,
    *,
    outcome: str,
    reason: str,
    provider_allowance_no: str | None = None,
    issued_at: Any = None,
) -> None:
    """`allowance_unconfirmed` 的人工確認（呼叫端已依序鎖住發票與折讓）：
    - `issued`：照加值中心開出處理（折讓單號、折讓日期由使用者從廠商後台抄來），`issued`、事件
      `allowance.issued`，由退回產生的照常回呼子專案 2；
    - `not_issued`：確定沒有開出 → 保持 `rejected`、`needs_query = false`（不計入已折讓金額；
      由退回產生的，依裁定 R-14 補充可以撤回）。"""
    if not unconfirmed(row):
        raise Problem(409, "allowance_status", MSG_NOT_UNCONFIRMED)
    before = row.status
    if outcome == RESOLVE_ISSUED:
        record_issued(ctx, inv, row, AllowanceResult(provider_allowance_no, issued_at))
    else:
        row.needs_query = False
        row.last_error_code = NOT_ISSUED
        row.last_error_message = MSG_CONFIRMED_NOT_ISSUED
        _touch(ctx, row)
        ctx.db.flush()
    audit.note(
        ctx,
        target_kind="einvoice_allowance",
        target_id=str(row.id),
        changes={
            "status": {"from": before, "to": row.status},
            "outcome": outcome,
            "reason": reason,
            "provider_allowance_no": provider_allowance_no,
        },
    )


def resolve_void(
    ctx: CommandContext,
    row: EinvoiceAllowanceRow,
    *,
    outcome: str,
    reason: str,
    voided_on: Any = None,
) -> None:
    """`allowance_void_unconfirmed` 的人工確認（呼叫端已依序鎖住發票與折讓）：
    - `voided`：加值中心已作廢 → `voided`、事件 `allowance.voided`（日期由使用者填）；
    - `not_voided`：沒有作廢 → 清掉提醒，折讓維持已開立（要作廢再按一次作廢）。"""
    if not void_unconfirmed(row):
        raise Problem(409, "allowance_status", MSG_NOT_VOID_UNCONFIRMED)
    before = row.status
    row.needs_query = False
    row.last_error_code = None
    row.last_error_message = None
    if outcome == RESOLVE_VOIDED:
        row.status = "voided"
    _touch(ctx, row)
    ctx.db.flush()
    if outcome == RESOLVE_VOIDED:
        events.emit_allowance_voided(ctx, row, voided_on)
    audit.note(
        ctx,
        target_kind="einvoice_allowance",
        target_id=str(row.id),
        changes={
            "status": {"from": before, "to": row.status},
            "outcome": outcome,
            "reason": reason,
        },
    )


# --- 送出前 -------------------------------------------------------------------------------


def to_allowance_request(
    lines: list[EinvoiceAllowanceLineRow], inv: EinvoiceRow, row: EinvoiceAllowanceRow
) -> AllowanceRequest:
    assert inv.number is not None and inv.issued_at is not None
    return AllowanceRequest(
        allowance_number=row.allowance_number,
        kind=inv.kind,  # type: ignore[arg-type]
        invoice_number=inv.number,
        invoice_issued_on=taipei_date(inv.issued_at),
        buyer_tax_id=inv.buyer_tax_id,
        buyer_name=inv.buyer_name,
        buyer_email=inv.buyer_email,
        lines=[
            IssueLine(
                seq=line.seq,
                description=line.description,
                qty=Decimal(line.qty),
                unit=issuing.LINE_UNIT,
                unit_price=(Decimal(line.unit_price_minor) / 100).quantize(Decimal("0.01")),
                amount=line.amount,
                tax_type=line.tax_type,  # type: ignore[arg-type]
            )
            for line in lines
        ],
        amount=row.amount,
        tax_amount=row.tax_amount,
        issued_via=inv.issue_api,
    )


def to_void_request(
    inv: EinvoiceRow, row: EinvoiceAllowanceRow, reason: str
) -> VoidAllowanceRequest:
    assert inv.number is not None
    return VoidAllowanceRequest(
        kind=inv.kind,  # type: ignore[arg-type]
        invoice_number=inv.number,
        allowance_number=row.allowance_number,
        provider_allowance_no=row.provider_allowance_no,
        reason=reason,
        issued_via=inv.issue_api,
    )
