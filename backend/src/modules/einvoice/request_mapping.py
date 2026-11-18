"""子專案 2 發票請求 → 發票主檔與明細（細部設計 §5.5、§5.9；Task 3）。

- `build_invoice`：一筆 `sale`／`deposit` 請求變成一張 `einvoice`（`queued`，或資料有問題時
  `rejected` 並寫白話原因）與明細。買方有統編時開 B2B，否則 B2C；`source_seq` 是請求的 `seq`；
  存證期限先以請求的 `occurred_at` 計算，開立後以 `issued_at` 重算。扣掉訂金後金額不是正數
  （訂金已涵蓋整張出貨）時回 None，不開發票（裁定 R-20）。實際的組法是 `build_from_content`
  （Task 7：手動開立與通路彙總發票草稿共用，來源欄位以 `Source` 傳入）。
- `b2b_delivery_problem`：有統編的發票（走綠界 B2C API 帶統編，裁定 T6-b2b-route）要有買方名稱與
  地址（列印），或不要紙本時有 Email（會員載具），否則 `b2b_delivery_missing`。Task 7 起在組發票
  時就檢查（模擬與正式一致），綠界轉接器送出前仍保留同一個檢查作為最後防線。
- `resolve_tax_type`：單一稅別 → `1|2|3`；應稅＋免稅 → `9`；零稅率與其他稅別混合、或零稅率
  沒有原因 → 退回。
- `invoice_amounts`：發票金額＝請求金額減訂金扣抵（先從應稅部分扣）；B2C 的 `sales_amount`
  是應稅含稅額、`tax_amount = 0`，B2B 的 `sales_amount` 是應稅未稅額、`tax_amount` 是稅額。
- `net_lines`：負數或調整列（例如通路平台負擔的折扣）依金額比例併入同稅別的商品列（裁定
  R-12；MIG 明細金額不得為負，§10 F5），每列分到的折扣不超過該列金額；某稅別併完不是正數時
  退回（`negative_lines`）。`build_invoice` 把分攤時的任何 `ValueError` 也當成
  `negative_lines`，不在子專案 2 的交易內拋錯。
- `fit_lines`：以 `allocate` 把目標金額依各列金額分到明細（裁定 R-25：混合稅別時每個稅別
  各自分攤），單價改為 `金額 × 100 ÷ 數量`（分，四捨五入）；有訂金扣抵時最後一列加備註。
- `resolve_delivery`：B2C 的交付方式，依序捐贈碼 → 載具 → 要紙本 → 公司預設（加值中心會員
  載具需要 Email、列印需要地址）→ 都不行就退回。B2B 一律沒有載具、不捐贈。

課稅別 `1|2|3|9` 是 MIG 4.1 的代碼，`TAX_CODES` 只是子專案 2 稅別到這個外部規格的翻譯。
載具號碼只在驗證格式時解開，不寫進任何訊息、日誌或發票欄位以外的地方（發票列存請求的密文）。
"""

import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlmodel import select

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem
from src.core.twd import round_half_up
from src.modules.company import tax_id as tax_ids
from src.modules.einvoice.entity import (
    CARRIER_POLICY_PRINT,
    EinvoiceLineRow,
    EinvoiceRow,
    EinvoiceSettingRow,
)
from src.modules.einvoice.periods import store_deadline
from src.modules.erp.common.pricing import allocate
from src.modules.erp.invoice_requests import InvoiceRequestRow
from src.platform import secretbox
from src.platform.context import CommandContext

# 子專案 2 稅別 → MIG 課稅別
TAX_CODES: dict[str, str] = {"taxable": "1", "zero_rated": "2", "exempt": "3"}
TAX_LABELS: dict[str, str] = {"1": "應稅", "2": "零稅率", "3": "免稅"}
MIXED = "9"
DEPOSIT_REMARK = "已扣抵訂金 {amount:,} 元（發票 {numbers}）"
DEFAULT_DESCRIPTION = "商品"

_TAX_ID_RE = re.compile(r"[0-9]{8}", re.ASCII)
NPOBAN_RE = re.compile(r"[0-9]{3,7}", re.ASCII)
MOBILE_BARCODE_RE = re.compile(r"/[0-9A-Z.+-]{7}", re.ASCII)
_CITIZEN_CERT_RE = re.compile(r"[A-Z]{2}[0-9]{14}", re.ASCII)
MOBILE_BARCODE = "3J0002"
CITIZEN_CERT = "CQ0001"
VENDOR = "vendor"

MSG_TAX_ID = "買方統編 {tax_id} 的檢查碼不正確。請確認後修改統編再重送。"
MSG_MIXED_ZERO = "零稅率商品要和其他商品分開開立發票，請把它們拆成兩張出貨單"
MSG_ZERO_REASON = "零稅率發票需要填零稅率原因。請在電子發票設定填寫預設的零稅率原因後再重送。"
MSG_PAPER = "買方要紙本發票，但沒有買方姓名或地址。請補上買方姓名與地址再重送。"
MSG_DELIVERY = "這張發票沒有載具、捐贈碼，也沒有買方 Email 或地址。請補上 Email 或改成捐贈再重送。"
MSG_NEGATIVE = (
    "這張單據扣掉折扣後，{label}商品的金額不是正數，無法開立發票。請確認折扣金額後再重送。"
)
MSG_CARRIER = {
    MOBILE_BARCODE: "手機條碼的格式不正確（應為「/」加 7 碼）。請確認後修改再重送。",
    CITIZEN_CERT: "自然人憑證條碼的格式不正確（應為 2 個英文大寫字母加 14 碼數字）。"
    "請確認後修改再重送。",
}
MSG_CARRIER_TYPE = "不認得的載具類型。請改成手機條碼、自然人憑證或會員載具後再重送。"
MSG_CARRIER_UNREADABLE = "載具號碼無法讀取。請重新填寫載具號碼後再重送。"
MSG_NPOBAN = "捐贈碼的格式不正確（應為 3 到 7 碼數字）。請確認後修改再重送。"
MSG_B2B_DELIVERY = (
    "有統編的發票要列印時需要買方名稱與地址，不列印時需要買方 Email（綠界會員載具）。"
    "請補上後再重送。"
)


class Rejected(Exception):
    """請求的資料不能開立發票；發票建為 `rejected`，`message` 是給人看的白話（含怎麼辦）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Amounts:
    """發票金額（整數元）。`taxable_net`、`taxable_tax` 是應稅部分扣抵後的未稅與稅額。"""

    taxable_net: int
    taxable_tax: int
    zero_tax_sales_amount: int
    free_tax_sales_amount: int
    sales_amount: int
    tax_amount: int
    total_amount: int


@dataclass(frozen=True)
class Delivery:
    carrier_type: str | None
    carrier_id_enc: str | None
    donate_npoban: str | None
    print_mark: str  # "Y"｜"N"


# --- 稅別 ---------------------------------------------------------------------------------


def tax_code(value: str) -> str:
    """明細稅別：子專案 2 的 `taxable|zero_rated|exempt` 或已經是課稅別代碼。"""
    code = TAX_CODES.get(value, value)
    if code not in TAX_LABELS:
        raise ValueError(f"不認得的稅別：{value}")
    return code


def line_tax_code(line: Any) -> str:
    return tax_code(line["tax_type"] if isinstance(line, dict) else line.tax_type)


def resolve_tax_type(lines: list[Any], *, zero_tax_reason: str | None = None) -> str:
    """發票的課稅別；`zero_tax_reason` 是零稅率原因（設定的預設值）。不能開立時拋 `Rejected`。"""
    codes = set(dict.fromkeys(line_tax_code(line) for line in lines))
    if not codes:
        return "1"
    if "2" in codes and len(codes) > 1:
        raise Rejected("mixed_zero_rated", MSG_MIXED_ZERO)
    if codes == {"2"} and not zero_tax_reason:
        raise Rejected("zero_tax_reason_required", MSG_ZERO_REASON)
    return codes.pop() if len(codes) == 1 else MIXED


# --- 金額 ---------------------------------------------------------------------------------


def _type_net(content: dict[str, Any], code: str) -> int:
    return sum(int(line["amount"]) for line in content["lines"] if line_tax_code(line) == code)


def invoice_amounts(content: dict[str, Any], deposits: list[dict[str, Any]], kind: str) -> Amounts:
    """發票金額：請求的未稅、稅額減訂金扣抵（見模組說明）。"""
    zero = _type_net(content, "2")
    exempt = _type_net(content, "3")
    taxable_net = int(content["net"]) - zero - exempt
    taxable_tax = int(content["tax"])
    for dep in deposits:
        net, tax = int(dep["net"]), int(dep["tax"])
        if tax > 0 or (zero <= 0 and exempt <= 0):
            # 應稅訂金：未稅與稅額各自扣；扣過頭的部分改從非應稅部分扣
            taxable_tax -= tax
            taxable_net -= net
            if taxable_tax < 0:
                taxable_net += taxable_tax
                taxable_tax = 0
            excess = -min(taxable_net, 0)
            taxable_net = max(taxable_net, 0)
        else:
            excess = net
        # 非應稅訂金（或應稅扣過頭的部分）：從金額大的非應稅部分扣，不夠再扣另一個
        for _ in range(2):
            if excess <= 0:
                break
            if zero >= exempt:
                take = min(zero, excess)
                zero -= take
            else:
                take = min(exempt, excess)
                exempt -= take
            excess -= take
        if excess > 0:
            taxable_net -= excess
    if kind == "b2b":
        sales, tax_amount = taxable_net, taxable_tax
    else:
        sales, tax_amount = taxable_net + taxable_tax, 0
    return Amounts(
        taxable_net=taxable_net,
        taxable_tax=taxable_tax,
        zero_tax_sales_amount=zero,
        free_tax_sales_amount=exempt,
        sales_amount=sales,
        tax_amount=tax_amount,
        total_amount=sales + tax_amount + zero + exempt,
    )


# --- 明細 ---------------------------------------------------------------------------------


def _is_adjustment(line: dict[str, Any]) -> bool:
    return int(line["amount"]) < 0


def _capped_shares(total: int, amounts: list[int]) -> list[int]:
    """`allocate` 依金額分攤，但每列分到的不超過該列金額（尾差全放最大列時可能超過）：
    超過的部分依金額由大到小補到還有餘額的列。呼叫端保證 `total` ≤ 金額合計。"""
    shares = allocate(total, amounts)
    order = sorted(range(len(amounts)), key=lambda i: (-amounts[i], i))
    overflow = 0
    for i in order:
        if shares[i] > amounts[i]:
            overflow += shares[i] - amounts[i]
            shares[i] = amounts[i]
    for i in order:
        if overflow <= 0:
            break
        take = min(amounts[i] - shares[i], overflow)
        shares[i] += take
        overflow -= take
    return shares


def net_lines(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """負數或調整列依金額比例併入同稅別的正數列（裁定 R-12），回傳新的明細（不改原本的）。"""
    out = [dict(line) for line in lines if not _is_adjustment(line)]
    for code in dict.fromkeys(line_tax_code(line) for line in lines):
        negative = sum(
            int(line["amount"])
            for line in lines
            if _is_adjustment(line) and line_tax_code(line) == code
        )
        if negative == 0:
            continue
        idx = [i for i, line in enumerate(out) if line_tax_code(line) == code]
        positive = sum(int(out[i]["amount"]) for i in idx)
        if positive + negative <= 0:
            raise Rejected("negative_lines", MSG_NEGATIVE.format(label=TAX_LABELS[code]))
        shares = _capped_shares(-negative, [int(out[i]["amount"]) for i in idx])
        for i, share in zip(idx, shares, strict=True):
            out[i]["amount"] = int(out[i]["amount"]) - share
    return out


def _unit_price(amount: int, qty: Decimal) -> int:
    if qty <= 0:
        return amount * 100
    return round_half_up(Decimal(amount) * 100 / qty)


def fit_lines(lines: list[EinvoiceLineRow], target: int | dict[str, int]) -> list[EinvoiceLineRow]:
    """把目標金額依各列金額分到明細：整數 `target` 分到全部的列；`{課稅別: 目標}` 每個稅別
    各自分攤（裁定 R-25）。目標為 0 的稅別的列拿掉；單價依新的金額重算；不產生負數明細。"""
    if isinstance(target, int):
        groups = [(list(lines), target)]
    else:
        groups = [([x for x in lines if x.tax_type == code], goal) for code, goal in target.items()]
    dropped: set[int] = set()
    for group, goal in groups:
        if not group:
            continue
        if goal < 0:
            raise ValueError("發票明細的目標金額不能是負數")
        for line, share in zip(group, allocate(goal, [x.amount for x in group]), strict=True):
            line.amount = share
        if goal == 0:
            dropped.update(id(x) for x in group)
    out = [x for x in lines if id(x) not in dropped]
    for seq, line in enumerate(out, start=1):
        if line.amount < 0:
            raise ValueError("發票明細金額不能是負數")
        line.seq = seq
        line.unit_price_minor = _unit_price(line.amount, Decimal(line.qty))
    return out


def _deposit_numbers(ctx: CommandContext, request_ids: list[int]) -> list[str]:
    """訂金請求開出的發票號碼（依請求順序；同一請求有多張時取最新的有號碼的那張）。"""
    numbers: list[str] = []
    company = ctx.require_workspace()
    for request_id in request_ids:
        number = ctx.db.execute(
            select(EinvoiceRow.number)
            .where(
                EinvoiceRow.company_id == company.id,
                EinvoiceRow.request_id == request_id,
                EinvoiceRow.number.is_not(None),  # type: ignore[union-attr]
                EinvoiceRow.status.not_in(("withdrawn", "cancelled")),  # type: ignore[attr-defined]
            )
            .order_by(EinvoiceRow.created_at.desc())  # type: ignore[attr-defined]
            .limit(1)
        ).scalar_one_or_none()
        if number is None:
            request = ctx.db.get(InvoiceRequestRow, request_id)
            number = request.invoice_no if request is not None else None
        if number and number not in numbers:
            numbers.append(number)
    return numbers


# --- 交付方式 -----------------------------------------------------------------------------


def is_tax_id(value: str) -> bool:
    try:
        tax_ids.validate(value)
    except Problem:
        return False
    return True


def resolve_delivery(
    content: dict[str, Any], setting: EinvoiceSettingRow, settings: Settings
) -> Delivery:
    """B2C 的交付方式（見模組說明）；不能開立時拋 `Rejected`。`settings` 用來解開載具號碼
    以檢查格式（只在記憶體中比對，不保存、不寫進訊息）。"""
    npoban = (content.get("npoban") or "").strip()
    if npoban:
        # 綠界的 LoveCode 只收 3–7 碼數字（一般開立發票文件）；8 碼統編送出也會被退回
        if not NPOBAN_RE.fullmatch(npoban):
            raise Rejected("carrier_invalid", MSG_NPOBAN)
        return Delivery(None, None, npoban, "N")
    carrier_type = content.get("carrier_type")
    enc = content.get("carrier_id_enc")
    if carrier_type:
        if carrier_type not in (MOBILE_BARCODE, CITIZEN_CERT, VENDOR):
            raise Rejected("carrier_invalid", MSG_CARRIER_TYPE)
        if carrier_type != VENDOR:
            if not enc:
                raise Rejected("carrier_invalid", MSG_CARRIER[carrier_type])
            try:
                plain = secretbox.decrypt_text(settings, secretbox.CARRIER_ID, enc)
            except secretbox.DecryptError:
                raise Rejected("carrier_invalid", MSG_CARRIER_UNREADABLE) from None
            pattern = MOBILE_BARCODE_RE if carrier_type == MOBILE_BARCODE else _CITIZEN_CERT_RE
            if pattern.fullmatch(plain) is None:
                raise Rejected("carrier_invalid", MSG_CARRIER[carrier_type])
        return Delivery(carrier_type, enc or None, None, "N")
    name, address = content.get("buyer_name"), content.get("buyer_address")
    if content.get("want_paper"):
        if not name or not address:
            raise Rejected("paper_address_missing", MSG_PAPER)
        return Delivery(None, None, None, "Y")
    vendor_ok = bool(content.get("buyer_email"))
    order = (
        ("print", "vendor")
        if setting.default_carrier_policy == CARRIER_POLICY_PRINT
        else ("vendor", "print")
    )
    for way in order:
        if way == "vendor" and vendor_ok:
            return Delivery(VENDOR, None, None, "N")
        if way == "print" and address:
            return Delivery(None, None, None, "Y")
    raise Rejected("delivery_missing", MSG_DELIVERY)


# --- 建立 ---------------------------------------------------------------------------------


def _occurred_at(content: dict[str, Any], fallback: datetime) -> datetime:
    value = content.get("occurred_at")
    if isinstance(value, str):
        try:
            return clock.parse_instant(value)
        except Problem:
            return fallback
    return fallback


def _uuid(value: object) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _request_lines(invoice_id: uuid.UUID, lines: list[dict[str, Any]]) -> list[EinvoiceLineRow]:
    return [
        EinvoiceLineRow(
            invoice_id=invoice_id,
            seq=i,
            product_id=_uuid(line.get("item_id")),
            description=(line.get("description") or "").strip() or DEFAULT_DESCRIPTION,
            qty=Decimal(str(line.get("qty") or "1")),
            unit_price_minor=int(line.get("unit_price_minor") or 0),
            amount=int(line["amount"]),
            tax_type=line_tax_code(line),
        )
        for i, line in enumerate(lines, start=1)
    ]


@dataclass(frozen=True)
class Source:
    """發票的來源欄位：子專案 2 的請求，或手動開立（`source_kind="manual"`，其他為空）。"""

    request_id: int | None
    request_kind: str | None
    source_kind: str | None
    source_id: uuid.UUID | None
    source_seq: int
    source_doc_no: str | None


def source_of(request: InvoiceRequestRow) -> Source:
    return Source(
        request_id=request.id,
        request_kind=request.kind,
        source_kind=request.source_kind,
        source_id=request.source_id,
        source_seq=request.seq,
        source_doc_no=request.source_doc_no,
    )


def b2b_delivery_problem(
    *, name: str | None, address: str | None, email: str | None, paper: bool
) -> Rejected | None:
    """有統編的發票怎麼交給買方（Task 6 改走綠界 B2C API 帶統編；Task 7 從轉接器移到這裡，模擬與
    正式一致）：買方名稱與地址都有 → 列印；不要紙本且有 Email → 加值中心會員載具；都不行就退回。"""
    if name and address:
        return None
    if not paper and email:
        return None
    return Rejected("b2b_delivery_missing", MSG_B2B_DELIVERY)


def build_invoice(
    ctx: CommandContext, request: InvoiceRequestRow, setting: EinvoiceSettingRow
) -> tuple[EinvoiceRow, list[EinvoiceLineRow]] | None:
    """請求 → 發票與明細（尚未寫入）。訂金已涵蓋整張出貨時回 None（裁定 R-20）。"""
    return build_from_content(ctx, request.content, setting, source_of(request))


def build_from_content(
    ctx: CommandContext,
    content: dict[str, Any],
    setting: EinvoiceSettingRow,
    source: Source,
    *,
    draft: bool = False,
) -> tuple[EinvoiceRow, list[EinvoiceLineRow]] | None:
    """請求內容（形狀同子專案 2 的 `InvoiceRequest`）→ 發票與明細（尚未寫入）。金額不是正數時
    回 None。`draft=True`（通路彙總發票草稿，Task 7）：一律 B2B、狀態 `draft`，檢查到的問題
    記在 `last_error_*` 給畫面看（確認開立時再檢查一次），不檢查交付方式（確認時才填買方）。"""
    buyer_tax_id = (content.get("buyer_tax_id") or "").strip() or None
    kind = "b2b" if buyer_tax_id or draft else "b2c"
    deposits = list(content.get("deposit_applied") or [])
    amounts = invoice_amounts(content, deposits, kind)
    if amounts.total_amount <= 0:
        return None
    problems: list[Rejected] = []
    if buyer_tax_id is not None and not is_tax_id(buyer_tax_id):
        problems.append(Rejected("buyer_tax_id_invalid", MSG_TAX_ID.format(tax_id=buyer_tax_id)))
    invoice_id = uuid.uuid4()
    lines = _request_lines(invoice_id, content["lines"])
    try:
        if min(amounts.sales_amount, amounts.tax_amount, amounts.zero_tax_sales_amount) < 0 or (
            amounts.free_tax_sales_amount < 0
        ):
            raise Rejected("negative_lines", MSG_NEGATIVE.format(label="部分"))
        netted = net_lines(content["lines"])
        present = {line_tax_code(line) for line in netted}
        targets = {
            "1": amounts.sales_amount,
            "2": amounts.zero_tax_sales_amount,
            "3": amounts.free_tax_sales_amount,
        }
        lines = fit_lines(
            _request_lines(invoice_id, netted),
            {code: goal for code, goal in targets.items() if code in present},
        )
    except (Rejected, ValueError) as problem:
        # 資料問題不能讓子專案 2 的命令失敗：一律變成 rejected 等人處理
        problems.append(
            problem
            if isinstance(problem, Rejected)
            else Rejected("negative_lines", MSG_NEGATIVE.format(label="部分"))
        )
        lines = [line for line in lines if line.amount > 0]
        for seq, line in enumerate(lines, start=1):
            line.seq = seq
    try:
        tax_type = resolve_tax_type(lines, zero_tax_reason=setting.default_zero_tax_reason)
    except Rejected as problem:
        problems.append(problem)
        codes = {line.tax_type for line in lines}
        tax_type = codes.pop() if len(codes) == 1 else MIXED
    has_zero = any(line.tax_type == "2" for line in lines)
    delivery = Delivery(None, None, None, "Y" if content.get("want_paper") else "N")
    if kind == "b2c":
        try:
            delivery = resolve_delivery(content, setting, ctx.settings)
        except Rejected as problem:
            problems.append(problem)
            delivery = Delivery(
                content.get("carrier_type"), content.get("carrier_id_enc"), None, "N"
            )
    elif not draft:
        b2b_problem = b2b_delivery_problem(
            name=content.get("buyer_name"),
            address=content.get("buyer_address"),
            email=content.get("buyer_email"),
            paper=bool(content.get("want_paper")),
        )
        if b2b_problem is not None:
            problems.append(b2b_problem)
    if deposits and lines:
        numbers = _deposit_numbers(ctx, [int(d["request_id"]) for d in deposits])
        deducted = sum(int(d["net"]) + int(d["tax"]) for d in deposits)
        lines[-1].remark = DEPOSIT_REMARK.format(
            amount=deducted, numbers="、".join(numbers) or "尚未開立"
        )
    first = problems[0] if problems else None
    occurred = _occurred_at(content, ctx.now)
    invoice = EinvoiceRow(
        id=invoice_id,
        company_id=setting.company_id,
        origin="system",
        provider=setting.provider,
        purpose="sale",
        request_id=source.request_id,
        request_kind=source.request_kind,
        source_kind=source.source_kind,
        source_id=source.source_id,
        source_seq=source.source_seq,
        source_doc_no=source.source_doc_no,
        channel_account_id=_uuid(content.get("channel_account_id")),
        channel_order_no=content.get("channel_order_no"),
        kind=kind,
        buyer_tax_id=buyer_tax_id if buyer_tax_id and _TAX_ID_RE.fullmatch(buyer_tax_id) else None,
        buyer_name=content.get("buyer_name"),
        buyer_email=content.get("buyer_email"),
        buyer_address=content.get("buyer_address"),
        carrier_type=delivery.carrier_type,
        carrier_id_enc=delivery.carrier_id_enc,
        donate_npoban=delivery.donate_npoban,
        print_mark=delivery.print_mark == "Y",
        tax_type=tax_type,
        zero_tax_reason=setting.default_zero_tax_reason if has_zero else None,
        customs_clearance_mark=setting.default_customs_clearance_mark if has_zero else None,
        sales_amount=max(amounts.sales_amount, 0),
        zero_tax_sales_amount=max(amounts.zero_tax_sales_amount, 0),
        free_tax_sales_amount=max(amounts.free_tax_sales_amount, 0),
        tax_amount=max(amounts.tax_amount, 0),
        total_amount=max(amounts.total_amount, 0),
        taxable_net=max(amounts.taxable_net, 0),
        taxable_tax=max(amounts.taxable_tax, 0),
        status="draft" if draft else ("rejected" if first else "queued"),
        store_deadline_at=store_deadline(occurred, kind),  # type: ignore[arg-type]
        last_error_code=first.code if first else None,
        last_error_message=first.message if first else None,
        created_at=ctx.now,
        updated_at=ctx.now,
    )
    return invoice, lines
