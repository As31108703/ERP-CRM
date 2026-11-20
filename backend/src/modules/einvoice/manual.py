"""手動開立、重新送出與修正被退回的發票（細部設計 §5.11、§5.13「手動開立」；Task 7）。

- `issue_manual(ctx, body)`（`einvoice.issue_manual`「手動開立發票」）：給沒有訂單的銷售（例如
  服務收入）。設定不是 `live` → 409 `einvoice_not_live`。金額以子專案 2 的
  `pricing.compute_totals` 計算（含稅或未稅單價），組成與子專案 2 請求相同形狀的內容後交給
  `request_mapping.build_from_content`，所以稅別、統編、載具、捐贈碼與交付方式的檢查與自動開立
  完全相同；檢查不通過時直接回 422（代碼是 `request_mapping` 的退回代碼，訊息是同一句白話），不建
  `rejected` 發票——使用者正在畫面上，可以馬上改。`source_kind = "manual"`、`source_id = NULL`、
  沒有請求；載具號碼以 `secretbox`（`CARRIER_ID`）加密後才存。使用者明確要開，所以不看
  `auto_issue`（暫停自動開立只影響出貨），建立後 `queued` 並排入。命令結果是發票 id。
- `retry(ctx, inv)`（`einvoice.retry`「重新送出發票」）：`queued`、有失敗紀錄
  （`last_error_code`）而且沒有被暫停（`held_reason`）；或 `rejected` 但 `needs_query`（可能已在
  加值中心開出，例如 `duplicate_number`：原樣改回 `queued`，下一次先查詢，修正回合 1 I-1）。
  其他 409 `invoice_status`。
  `send_generation + 1` 後排入（舊世代還在退避的工作在開始段直接結束）；`needs_query` 不動，
  上一次可能已經開出時仍會先查詢。上一次的錯誤（`last_error_code/message`）清掉，所以排入後到
  工作執行前不能再按（也不在需要處理清單）。
- `fix_rejected(ctx, inv, body)`（`einvoice.fix_rejected`「修正被退回的發票」）：只限 `rejected`，
  否則 409 `invoice_status`；`needs_query`（可能已開出）時不能改欄位（409 `invoice_not_fixable`），
  空的 body 等同重新送出；通路彙總發票不能拿掉統編（422 `draft_buyer_required`）；交付方式依發票
  自己的列印註記重新判斷（裁定 T7-c4）；來源單據的金額問題（負數明細、零稅率與其他稅別混在
  一起）改不了，409 `invoice_not_fixable` 請回到來源單據。套用更正的欄位後以 `request_mapping`
  的規則重新檢查（統編、零稅率原因、B2C 交付方式、有統編的交付方式），不通過 422（退回代碼）。
  有沒有統編改變時發票種類跟著改，金額與明細依新的種類重算（B2C 含稅、B2B 未稅）。通過後 `queued`，
  `held_reason` 照公司設定（設定不是 live 時先暫停，啟用後送出），沒有暫停就排入。
"""

from decimal import Decimal, InvalidOperation
from typing import Any

from sqlmodel import select

from src.core import clock
from src.core.problem import Problem
from src.core.tax import TaxType
from src.modules.einvoice import issuing
from src.modules.einvoice.entity import LIVE, EinvoiceLineRow, EinvoiceRow, EinvoiceSettingRow
from src.modules.einvoice.periods import store_deadline
from src.modules.einvoice.request_mapping import (
    CITIZEN_CERT,
    MOBILE_BARCODE,
    MSG_TAX_ID,
    VENDOR,
    Rejected,
    Source,
    b2b_delivery_problem,
    build_from_content,
    fit_lines,
    is_tax_id,
    resolve_delivery,
    resolve_tax_type,
)
from src.modules.erp.common.pricing import LineAmountIn, allocate, compute_totals
from src.platform import audit, secretbox
from src.platform.context import CommandContext

TAX_TYPES: tuple[TaxType, ...] = ("taxable", "zero_rated", "exempt")
CARRIER_TYPES = (MOBILE_BARCODE, CITIZEN_CERT, VENDOR)
LINES_MAX = 200
DESCRIPTION_MAX = 256
TEXT_MAX = 200
CARRIER_ID_MAX = 64
ISSUE_KEYS = frozenset(
    {
        "buyer_tax_id",
        "buyer_name",
        "buyer_email",
        "buyer_address",
        "price_includes_tax",
        "lines",
        "carrier_type",
        "carrier_id",
        "npoban",
        "want_paper",
        "remark",
    }
)
FIX_KEYS = frozenset(
    {
        "buyer_tax_id",
        "buyer_name",
        "buyer_email",
        "buyer_address",
        "carrier_type",
        "carrier_id",
        "npoban",
        "zero_tax_reason",
        "customs_clearance_mark",
    }
)
# 來源單據的金額問題：修正買方或載具改不了，要回到來源單據
NOT_FIXABLE = frozenset({"negative_lines", "mixed_zero_rated"})
ZERO_REASONS = tuple(f"7{n}" for n in range(1, 10))
CLEARANCE_MARKS = ("1", "2")
ACCOUNTING = "accounting"
MSG_NOT_LIVE = "電子發票還沒啟用，請先完成『電子發票設定』"
RETRY_ACTION = "einvoice.retry"
MSG_RETRY = "只有等待重新送出、而且送出失敗過的發票可以重新送出"
MSG_FIX = "只有被退回的發票可以修正"
MSG_NOT_FIXABLE = "這張發票的問題在來源單據的金額，請回到來源單據修改"
MSG_MAYBE_ISSUED = (
    "這張發票可能已在加值中心開出，不能修改內容。請先到加值中心的廠商後台確認，"
    "再按「重新送出」讓系統查詢結果"
)
MSG_PLATFORM_BUYER = "請填入要開給的平台統一編號"
MSG_LINES = "請至少填一列品項（最多 200 列）"


def _invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


def _rejected(problem: Rejected) -> Problem:
    return Problem(422, problem.code, problem.message)


def _text(body: dict[str, Any], key: str, what: str, max_len: int = TEXT_MAX) -> str | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > max_len:
        raise _invalid(f"{what}的格式不正確")
    return value.strip() or None


def _carrier_type(body: dict[str, Any]) -> str | None:
    value = _text(body, "carrier_type", "載具類型", 20)
    if value is not None and value not in CARRIER_TYPES:
        raise Problem(422, "carrier_type_invalid", "載具類型只能是手機條碼、自然人憑證或會員載具")
    return value


# 金鑰輪換（`rotate-secret`）：發票的載具號碼，以及註銷重開的更正內容（`corrections`）裡的
# 載具號碼；已送出的發票與作廢紀錄在 `erpcrm.rotate_secret` 下只放行這個值改變（migration 000511）
secretbox.register_column(
    secretbox.EncryptedColumn(
        table="einvoice", column="carrier_id_enc", purpose=secretbox.CARRIER_ID
    )
)
secretbox.register_column(
    secretbox.EncryptedColumn(
        table="einvoice_void",
        column="corrections",
        purpose=secretbox.CARRIER_ID,
        json_key="carrier_id_enc",
    )
)


def _carrier_enc(ctx: CommandContext, body: dict[str, Any]) -> str | None:
    plain = _text(body, "carrier_id", "載具號碼", CARRIER_ID_MAX)
    return secretbox.encrypt_text(ctx.settings, secretbox.CARRIER_ID, plain) if plain else None


def _setting(ctx: CommandContext) -> EinvoiceSettingRow:
    setting = ctx.db.get(EinvoiceSettingRow, ctx.require_workspace().id)
    if setting is None or setting.status != LIVE:
        raise Problem(409, "einvoice_not_live", MSG_NOT_LIVE)
    return setting


def invoice_status(message: str) -> Problem:
    return Problem(409, "invoice_status", message)


# --- 手動開立 -----------------------------------------------------------------------------


def manual_notes(ctx: CommandContext) -> list[str]:
    """手動開立頁的提醒（`GET /einvoice/manual-notes`）：公司啟用會計時，手動開立的發票會自動
    入帳（SP6 使用者決定 (b)），而且第一張傳票過帳後開帳日就不能再改。"""
    company = ctx.require_workspace()
    if ACCOUNTING not in company.modules:
        return []
    from src.modules.erp.common.settings import opening_date

    day = opening_date(ctx.db, company.id)
    return [
        "這張發票開出後會自動記銷貨收入與銷項稅額（應收記在統編相同的客戶）。"
        "出貨單已經記過的銷售請不要再手動開立，以免重複記收入。",
        f"發票的傳票過帳後，開帳日（{clock.slash_date(day)}）就不能再改。"
        "還在搬資料、開帳日還沒確定時，請先在「從舊系統搬資料」設定開帳日。",
    ]


def _qty(value: object, n: int) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise _invalid(f"第 {n} 列的數量不正確")
    try:
        out = Decimal(str(value))
    except InvalidOperation:
        raise _invalid(f"第 {n} 列的數量不正確") from None
    if not out.is_finite() or out <= 0 or out > Decimal("999999999"):
        raise _invalid(f"第 {n} 列的數量要大於 0")
    return out


def _parse_lines(raw: object) -> list[tuple[str, Decimal, int, TaxType]]:
    if not isinstance(raw, list) or not raw or len(raw) > LINES_MAX:
        raise _invalid(MSG_LINES)
    out: list[tuple[str, Decimal, int, TaxType]] = []
    for n, item in enumerate(raw, start=1):
        if not isinstance(item, dict) or not set(item) <= {
            "description",
            "qty",
            "unit_price_minor",
            "tax_type",
        }:
            raise _invalid(f"第 {n} 列的欄位不正確")
        description = item.get("description")
        if not isinstance(description, str) or not description.strip():
            raise _invalid(f"第 {n} 列要填品名")
        if len(description) > DESCRIPTION_MAX:
            raise _invalid(f"第 {n} 列的品名太長")
        price = item.get("unit_price_minor")
        if isinstance(price, bool) or not isinstance(price, int) or not 0 <= price <= 10**13:
            raise _invalid(f"第 {n} 列的單價不正確")
        tax_type = item.get("tax_type", "taxable")
        if tax_type not in TAX_TYPES:
            raise _invalid(f"第 {n} 列的稅別只能是應稅、零稅率或免稅")
        out.append((description.strip(), _qty(item.get("qty"), n), price, tax_type))
    return out


def manual_content(ctx: CommandContext, body: dict[str, Any]) -> dict[str, Any]:
    """表單 → 子專案 2 `InvoiceRequest` 形狀的內容（金額以 `compute_totals` 計算）。"""
    if not set(body) <= ISSUE_KEYS:
        raise _invalid("欄位不正確")
    includes_tax = body.get("price_includes_tax")
    if not isinstance(includes_tax, bool):
        raise _invalid("請選擇單價是含稅或未稅")
    parsed = _parse_lines(body.get("lines"))
    inputs = [
        LineAmountIn(unit_price_minor=price, qty=qty, tax_type=tax_type)
        for _d, qty, price, tax_type in parsed
    ]
    totals = compute_totals(inputs, price_includes_tax=includes_tax)
    if totals.total <= 0:
        raise _invalid("發票金額要大於 0 元")
    # 每列金額（元）：各稅別的含稅（含稅單價）或未稅（未稅單價）合計依明細小計分攤；零稅率與
    # 免稅列合計等於該稅別的金額（組發票時以它們計算零稅率與免稅銷售額）
    amounts = [0] * len(parsed)
    for tax_type, (net, _tax, gross) in totals.groups.items():
        idx = [i for i, p in enumerate(parsed) if p[3] == tax_type]
        goal = gross if includes_tax else net
        for i, share in zip(idx, allocate(goal, [totals.line_cents[i] for i in idx]), strict=True):
            amounts[i] = share
    want_paper = body.get("want_paper")
    if want_paper is not None and not isinstance(want_paper, bool):
        raise _invalid("要不要紙本發票的格式不正確")
    return {
        "buyer_tax_id": _text(body, "buyer_tax_id", "買方統編", 20),
        "buyer_name": _text(body, "buyer_name", "買方名稱"),
        "buyer_email": _text(body, "buyer_email", "買方 Email"),
        "buyer_address": _text(body, "buyer_address", "買方地址"),
        "carrier_type": _carrier_type(body),
        "carrier_id_enc": _carrier_enc(ctx, body),
        "npoban": _text(body, "npoban", "捐贈碼", 20),
        "want_paper": bool(want_paper),
        "lines": [
            {
                "description": description,
                "qty": str(qty),
                "unit_price_minor": price,
                "tax_type": tax_type,
                "amount": amounts[i],
            }
            for i, (description, qty, price, tax_type) in enumerate(parsed)
        ],
        "price_includes_tax": includes_tax,
        "net": totals.net,
        "tax": totals.tax,
        "total": totals.total,
        "deposit_applied": [],
    }


def issue_manual(ctx: CommandContext, body: dict[str, Any]) -> str:
    setting = _setting(ctx)
    content = manual_content(ctx, body)
    remark = _text(body, "remark", "備註")
    source = Source(
        request_id=None,
        request_kind=None,
        source_kind="manual",
        source_id=None,
        source_seq=0,
        source_doc_no=None,
    )
    built = build_from_content(ctx, content, setting, source)
    if built is None:
        raise _invalid("發票金額要大於 0 元")
    inv, lines = built
    if inv.status == "rejected":
        assert inv.last_error_code is not None and inv.last_error_message is not None
        raise Problem(422, inv.last_error_code, inv.last_error_message)
    inv.remark = remark
    inv.created_by = ctx.account.id if ctx.account is not None else None
    ctx.db.add(inv)
    ctx.db.flush()
    # 發票列已寫入並由本交易持有（明細的 trigger 以 FOR SHARE 讀它），再寫明細
    for line in lines:
        ctx.db.add(line)
    ctx.db.flush()
    issuing.enqueue_issue(ctx, inv)
    audit.note(
        ctx,
        target_kind="einvoice",
        target_id=str(inv.id),
        changes={"kind": inv.kind, "total_amount": inv.total_amount},
    )
    return str(inv.id)


# --- 重新送出 -----------------------------------------------------------------------------


def may_retry(inv: EinvoiceRow) -> bool:
    """可以重新送出：等待送出、送出失敗過而且沒有被暫停；或被退回但可能已在加值中心開出
    （`needs_query`，例如 `duplicate_number`）——這種只能原樣重新排入，下一次先查詢。"""
    if inv.status == "rejected":
        return inv.needs_query
    return inv.status == "queued" and inv.last_error_code is not None and inv.held_reason is None


def may_fix(inv: EinvoiceRow) -> bool:
    """可以修正欄位：被退回、確定沒有開出（不是 `needs_query`），問題不在來源單據的金額。"""
    return (
        inv.status == "rejected" and not inv.needs_query and inv.last_error_code not in NOT_FIXABLE
    )


def _requeue(ctx: CommandContext, inv: EinvoiceRow) -> None:
    """被退回、可能已開出的發票原樣重新排入（不改任何欄位；送出工作會先查詢）。"""
    from src.modules.einvoice.handler import held_reason

    setting = ctx.db.get(EinvoiceSettingRow, inv.company_id)
    assert setting is not None
    inv.status = "queued"
    inv.held_reason = held_reason(setting)
    issuing.touch(ctx, inv)
    ctx.db.flush()


def retry(ctx: CommandContext, inv: EinvoiceRow) -> None:
    """呼叫端已鎖住發票。"""
    if not may_retry(inv):
        raise invoice_status(MSG_RETRY)
    before = inv.status
    # 清掉上一次的錯誤：需要處理清單與『重試』按鈕在新的工作執行前不再出現（再失敗時重新記下）
    inv.last_error_code = None
    inv.last_error_message = None
    if inv.status == "rejected":
        _requeue(ctx, inv)
    else:
        issuing.touch(ctx, inv)
    if inv.held_reason is None:
        issuing.enqueue_issue(ctx, inv)
    audit.note(
        ctx,
        target_kind="einvoice",
        target_id=str(inv.id),
        changes={
            "status": {"from": before, "to": inv.status},
            "send_generation": inv.send_generation,
        },
    )


# --- 修正被退回的發票 -----------------------------------------------------------------------


def _fix_fields(ctx: CommandContext, body: dict[str, Any]) -> dict[str, Any]:
    if not set(body) <= FIX_KEYS:
        raise _invalid("欄位不正確")
    out: dict[str, Any] = {}
    for key, what, max_len in (
        ("buyer_tax_id", "買方統編", 20),
        ("buyer_name", "買方名稱", TEXT_MAX),
        ("buyer_email", "買方 Email", TEXT_MAX),
        ("buyer_address", "買方地址", TEXT_MAX),
        ("npoban", "捐贈碼", 20),
    ):
        if key in body:
            out[key] = _text(body, key, what, max_len)
    if "carrier_type" in body:
        out["carrier_type"] = _carrier_type(body)
    if "carrier_id" in body:
        out["carrier_id_enc"] = _carrier_enc(ctx, body)
    if "zero_tax_reason" in body:
        reason = _text(body, "zero_tax_reason", "零稅率原因", 2)
        if reason is not None and reason not in ZERO_REASONS:
            raise _invalid("零稅率原因要是 71 到 79")
        out["zero_tax_reason"] = reason
    if "customs_clearance_mark" in body:
        mark = _text(body, "customs_clearance_mark", "通關方式", 1)
        if mark is not None and mark not in CLEARANCE_MARKS:
            raise _invalid("通關方式要是 1（非經海關出口）或 2（經海關出口）")
        out["customs_clearance_mark"] = mark
    return out


def _lines(ctx: CommandContext, inv: EinvoiceRow) -> list[EinvoiceLineRow]:
    return list(
        ctx.db.execute(
            select(EinvoiceLineRow)
            .where(EinvoiceLineRow.invoice_id == inv.id)
            .order_by(EinvoiceLineRow.seq)  # type: ignore[arg-type]
        ).scalars()
    )


def fix_rejected(ctx: CommandContext, inv: EinvoiceRow, body: dict[str, Any]) -> None:
    """呼叫端已鎖住發票。見模組說明。"""
    from src.modules.einvoice.handler import held_reason

    fields = _fix_fields(ctx, body)
    if inv.status != "rejected":
        raise invoice_status(MSG_FIX)
    if inv.needs_query:
        # 可能已在加值中心開出（例如 duplicate_number）：改了欄位會和加值中心那張對不上
        if fields:
            raise Problem(409, "invoice_not_fixable", MSG_MAYBE_ISSUED)
        retry(ctx, inv)
        return
    if inv.last_error_code in NOT_FIXABLE:
        raise Problem(409, "invoice_not_fixable", MSG_NOT_FIXABLE)
    setting = ctx.db.get(EinvoiceSettingRow, inv.company_id)
    assert setting is not None
    merged: dict[str, Any] = {
        "buyer_tax_id": inv.buyer_tax_id,
        "buyer_name": inv.buyer_name,
        "buyer_email": inv.buyer_email,
        "buyer_address": inv.buyer_address,
        "carrier_type": inv.carrier_type,
        "carrier_id_enc": inv.carrier_id_enc,
        "npoban": inv.donate_npoban,
        "zero_tax_reason": inv.zero_tax_reason,
        "customs_clearance_mark": inv.customs_clearance_mark,
        **fields,
    }
    if "npoban" in fields and fields["npoban"]:
        merged["carrier_type"], merged["carrier_id_enc"] = None, None
    if ("carrier_type" in fields or "carrier_id_enc" in fields) and merged["carrier_type"]:
        merged["npoban"] = None
    if "carrier_type" in fields and merged["carrier_type"] in (None, VENDOR):
        merged["carrier_id_enc"] = None
    # 交付方式依發票自己的列印註記重新判斷（裁定 T7-c4）；改了載具或捐贈碼時不再要紙本
    paper = inv.print_mark and not ({"carrier_type", "carrier_id_enc", "npoban"} & set(fields))
    merged["want_paper"] = paper
    tax_id = merged["buyer_tax_id"]
    if tax_id is None and inv.request_kind == "platform_periodic":
        # 通路彙總發票一定開給平台（統編），不能改成開給消費者
        raise Problem(422, "draft_buyer_required", MSG_PLATFORM_BUYER)
    if tax_id is not None:
        if not is_tax_id(tax_id):
            raise Problem(422, "buyer_tax_id_invalid", MSG_TAX_ID.format(tax_id=tax_id))
    kind = "b2b" if tax_id else "b2c"
    lines = _lines(ctx, inv)
    has_zero = any(line.tax_type == "2" for line in lines)
    try:
        tax_type = resolve_tax_type(
            lines, zero_tax_reason=merged["zero_tax_reason"] or setting.default_zero_tax_reason
        )
    except Rejected as problem:
        raise _rejected(problem) from None
    if kind == "b2c":
        try:
            delivery = resolve_delivery(merged, setting, ctx.settings)
        except Rejected as problem:
            raise _rejected(problem) from None
        carrier = (delivery.carrier_type, delivery.carrier_id_enc, delivery.donate_npoban)
        print_mark = delivery.print_mark == "Y"
    else:
        problem = b2b_delivery_problem(
            name=merged["buyer_name"],
            address=merged["buyer_address"],
            email=merged["buyer_email"],
            paper=paper,
        )
        if problem is not None:
            raise _rejected(problem)
        carrier, print_mark = (None, None, None), paper
    before = inv.status
    if kind != inv.kind:
        sales = inv.taxable_net if kind == "b2b" else inv.taxable_net + inv.taxable_tax
        tax_amount = inv.taxable_tax if kind == "b2b" else 0
        targets = {"1": sales, "2": inv.zero_tax_sales_amount, "3": inv.free_tax_sales_amount}
        present = {line.tax_type for line in lines}
        fitted = [
            EinvoiceLineRow(
                invoice_id=inv.id,
                seq=line.seq,
                product_id=line.product_id,
                description=line.description,
                qty=line.qty,
                unit_price_minor=line.unit_price_minor,
                amount=line.amount,
                tax_type=line.tax_type,
                remark=line.remark,
            )
            for line in lines
        ]
        fitted = fit_lines(fitted, {c: goal for c, goal in targets.items() if c in present})
        # 明細整份取代（序號是主鍵的一部分，不在原列上改）
        for line in lines:
            ctx.db.delete(line)
        ctx.db.flush()
        for line in fitted:
            ctx.db.add(line)
        inv.kind = kind
        inv.sales_amount, inv.tax_amount = sales, tax_amount
        inv.total_amount = sales + tax_amount + inv.zero_tax_sales_amount
        inv.total_amount += inv.free_tax_sales_amount
    inv.buyer_tax_id = tax_id
    inv.buyer_name = merged["buyer_name"]
    inv.buyer_email = merged["buyer_email"]
    inv.buyer_address = merged["buyer_address"]
    inv.carrier_type, inv.carrier_id_enc, inv.donate_npoban = carrier
    inv.print_mark = print_mark
    inv.tax_type = tax_type
    inv.zero_tax_reason = (
        (merged["zero_tax_reason"] or setting.default_zero_tax_reason) if has_zero else None
    )
    inv.customs_clearance_mark = (
        (merged["customs_clearance_mark"] or setting.default_customs_clearance_mark)
        if has_zero
        else None
    )
    inv.store_deadline_at = store_deadline(ctx.now, kind)  # type: ignore[arg-type]
    inv.status = "queued"
    inv.held_reason = held_reason(setting)
    inv.last_error_code = None
    inv.last_error_message = None
    issuing.touch(ctx, inv)
    ctx.db.flush()
    if inv.held_reason is None:
        issuing.enqueue_issue(ctx, inv)
    audit.note(
        ctx,
        target_kind="einvoice",
        target_id=str(inv.id),
        changes={"status": {"from": before, "to": inv.status}, "fields": sorted(body)},
    )
