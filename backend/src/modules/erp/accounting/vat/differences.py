"""帳與發票的差異（細部設計 §5.13 第 4 步）。

`differences(db, company_id, period, result) -> [{kind: "output"|"input", amount, explanation,
needs_review}]`：`amount` 是「帳上 − 申報」（正數是帳上比較多）。

- **銷項**：帳上 `output_vat` 本期（期別內的月份）發生額（貸減借）vs 101。營業稅結轉傳票與它的沖回
  不算。能解釋的差異：
  - 通路 `invoice_by = platform_periodic` 已出貨未開票（每個通路一筆：出貨與退回傳票的銷項稅額，
    減掉本期已開給平台的彙總發票稅額）：「蝦皮代收轉付的訂單在出貨時記了銷項稅額，但發票要到
    下個月開給蝦皮，差 1,250 元，下期會補上」；
  - 門市銷售沒有登錄到外部發票（`invoices_registered = false`）：「門市銷售匯入的發票有 3 張沒有
    登錄到外部發票（那天的收銀機檔案沒有逐張發票資料，請上傳外部發票檔），差 150 元」；
  - 電子發票模組未啟用時整筆帳上金額說明「沒有發票資料可以比對」。
- **進項**：帳上 `input_vat` 本期發生額（借減貸）vs 107。能解釋的差異：還沒對應憑證的平台手續費、
  已過帳但還沒有進項憑證的進貨單、進貨的發票設為不得扣抵但稅額記在進項稅額（Task 10 M11）、
  來源單據已作廢但沖回傳票還沒入帳的憑證（Task 10 M7）。
- 其餘餘額一筆 `needs_review = True`，說明以「請確認」結尾。
"""

import uuid
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.modules.erp.accounting.coa.service import RoleAccounts
from src.modules.erp.accounting.posting import engine, rules
from src.modules.erp.accounting.vat import compute as vat_compute
from src.modules.erp.accounting.vat import input_docs, periods
from src.modules.erp.accounting.vat.compute import VatResult
from src.modules.erp.accounting.voucher import messages
from src.modules.erp.common import docs

OUTPUT = "output"
INPUT = "input"
KIND_LABELS = {OUTPUT: "銷項稅額", INPUT: "進項稅額"}
PLATFORM_PERIODIC = "platform_periodic"


def _yuan(amount: int) -> str:
    return f"{amount:,}"


def _item(kind: str, amount: int, explanation: str, needs_review: bool) -> dict[str, Any]:
    return {
        "kind": kind,
        "amount": amount,
        "explanation": explanation,
        "needs_review": needs_review,
    }


_BOOK = (
    "SELECT COALESCE(SUM(l.debit - l.credit), 0) FROM acc_voucher_line l"
    " JOIN acc_voucher v ON v.company_id = l.company_id AND v.id = l.voucher_id"
    " WHERE l.company_id = :c AND l.account_id = :a AND v.status = :posted"
    " AND v.period = ANY(:m) AND v.kind <> :settle"
    " AND NOT EXISTS (SELECT 1 FROM acc_voucher o WHERE o.company_id = v.company_id"
    "   AND o.id = v.reverses_voucher_id AND o.kind = :settle)"
)


def book_movement(
    db: Session, company_id: uuid.UUID, account_id: uuid.UUID, months: list[str]
) -> int:
    """科目在這些月份的發生額（借減貸），不含營業稅結轉傳票與它的沖回。"""
    return int(
        db.execute(
            text(_BOOK),
            {
                "c": company_id,
                "a": account_id,
                "m": months,
                "posted": messages.POSTED,
                "settle": messages.VAT_SETTLEMENT,
            },
        ).scalar_one()
    )


def _event_vouchers(
    db: Session, company_id: uuid.UUID, account_id: uuid.UUID, months: list[str], types: list[str]
) -> list[Any]:
    """這些月份由業務事件產生、碰到這個科目的傳票：（事件 payload, 單據 id, 是否反向, 貸減借）。"""
    return list(
        db.execute(
            text(
                "SELECT e.payload, e.doc_id, e.reverses_event_id IS NOT NULL AS reversal,"
                " SUM(l.credit - l.debit) AS amount"
                " FROM acc_voucher v"
                " JOIN evt_business_event e ON e.company_id = v.company_id"
                "   AND e.id::text = v.source_id"
                " JOIN acc_voucher_line l ON l.company_id = v.company_id AND l.voucher_id = v.id"
                " WHERE v.company_id = :c AND v.status = :posted AND v.period = ANY(:m)"
                " AND v.source_kind = :src AND v.source_event_type = ANY(:t)"
                " AND l.account_id = :a"
                " GROUP BY v.id, v.voucher_date, e.payload, e.doc_id, e.reverses_event_id"
                " ORDER BY v.voucher_date, v.id"
            ),
            {
                "c": company_id,
                "posted": messages.POSTED,
                "m": months,
                "src": engine.SOURCE_KIND,
                "t": types,
                "a": account_id,
            },
        ).all()
    )


def _channel_names(db: Session, company_id: uuid.UUID, ids: set[str]) -> dict[str, str]:
    if not ids:
        return {}
    rows = db.execute(
        text(
            "SELECT id::text AS id, display_name FROM sal_channel_account"
            " WHERE company_id = :c AND id::text = ANY(:ids)"
        ),
        {"c": company_id, "ids": sorted(ids)},
    ).all()
    return {r.id: r.display_name for r in rows}


def _platform_invoiced(db: Session, company_id: uuid.UUID, months: list[str]) -> dict[str, int]:
    """本期已開給平台的彙總發票（`platform_periodic` 請求有發票號碼、發票日期在期別內）的稅額，
    依通路。"""
    start = docs.month_range(months[0])[0]
    end = docs.month_range(months[-1])[1]
    rows = db.execute(
        text(
            "SELECT content->>'channel_account_id' AS channel,"
            " COALESCE(SUM((content->>'tax')::bigint), 0) AS tax"
            " FROM evt_invoice_request"
            " WHERE company_id = :c AND kind = :k AND invoice_no IS NOT NULL"
            " AND status <> 'withdrawn' AND invoice_date >= :s AND invoice_date < :e"
            " GROUP BY 1"
        ),
        {"c": company_id, "k": PLATFORM_PERIODIC, "s": start, "e": end},
    ).all()
    return {r.channel: int(r.tax) for r in rows if r.channel}


def _registered(
    db: Session, company_id: uuid.UUID, doc_ids: set[uuid.UUID]
) -> dict[uuid.UUID, bool]:
    """門市銷售單目前的 `invoices_registered`（之後補登錄的以單據為準）。"""
    if not doc_ids:
        return {}
    rows = db.execute(
        text(
            "SELECT id, invoices_registered FROM rtl_store_sale"
            " WHERE workspace_id = :c AND id = ANY(:ids)"
        ),
        {"c": company_id, "ids": sorted(doc_ids, key=str)},
    ).all()
    return {r.id: bool(r.invoices_registered) for r in rows}


def _output_explained(
    db: Session, company_id: uuid.UUID, account_id: uuid.UUID, months: list[str], result: VatResult
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    by_channel: dict[str, int] = {}
    for row in _event_vouchers(
        db, company_id, account_id, months, [rules.SHIPMENT, rules.SALES_RETURN]
    ):
        payload = row.payload if isinstance(row.payload, dict) else {}
        if payload.get("invoice_by") != PLATFORM_PERIODIC:
            continue
        channel = str(payload.get("channel_account_id") or "")
        by_channel[channel] = by_channel.get(channel, 0) + int(row.amount)
    if result.source_registered:
        for channel, tax in _platform_invoiced(db, company_id, months).items():
            by_channel[channel] = by_channel.get(channel, 0) - tax
    names = _channel_names(db, company_id, {c for c in by_channel if c})
    for channel, amount in sorted(by_channel.items()):
        if amount == 0:
            continue
        name = names.get(channel, "平台")
        if amount > 0:
            text_ = (
                f"{name}代收轉付的訂單在出貨時記了銷項稅額，但發票要到下個月開給{name}，"
                f"差 {_yuan(amount)} 元，下期會補上"
            )
        else:
            text_ = (
                f"{name}代收轉付的訂單之前出貨時已經記了銷項稅額，發票在這一期才開給{name}，"
                f"差 {_yuan(abs(amount))} 元"
            )
        out.append(_item(OUTPUT, amount, text_, False))
    store = [
        r
        for r in _event_vouchers(db, company_id, account_id, months, [rules.STORE_SALE])
        if isinstance(r.payload, dict)
    ]
    flags = _registered(db, company_id, {r.doc_id for r in store if r.doc_id is not None})
    count = tax = 0
    for row in store:
        registered = flags.get(row.doc_id, bool(row.payload.get("invoices_registered")))
        if registered:
            continue
        numbers = row.payload.get("invoice_nos")
        n = len(numbers) if isinstance(numbers, list) else 0
        count += -n if row.reversal else n
        tax += int(row.amount)
    if tax:
        out.append(
            _item(
                OUTPUT,
                tax,
                f"門市銷售匯入的發票有 {count} 張沒有登錄到外部發票（那天的收銀機檔案沒有逐張"
                f"發票資料，請上傳外部發票檔），差 {_yuan(tax)} 元",
                False,
            )
        )
    return out


def _unlinked_fees(db: Session, company_id: uuid.UUID, months: list[str]) -> int:
    return int(
        db.execute(
            text(
                "SELECT COALESCE(SUM(p.tax), 0) FROM acc_fee_input_pending p"
                " JOIN acc_voucher v ON v.company_id = p.company_id AND v.id = p.voucher_id"
                " WHERE p.company_id = :c AND p.input_doc_id IS NULL AND v.status = :posted"
                " AND v.period = ANY(:m)"
            ),
            {"c": company_id, "posted": messages.POSTED, "m": months},
        ).scalar_one()
    )


def _missing_receipts_tax(
    db: Session, company_id: uuid.UUID, account_id: uuid.UUID, months: list[str]
) -> tuple[int, int]:
    """已過帳、還沒有進項憑證的進貨單（張數, 進貨傳票的進項稅額）。"""
    ids: list[uuid.UUID] = []
    for month in months:
        ids += [
            uuid.UUID(r["receipt_id"])
            for r in input_docs.missing_supplier_invoices(db, company_id, month)
        ]
    if not ids:
        return 0, 0
    tax = db.execute(
        text(
            "SELECT COALESCE(SUM(l.debit - l.credit), 0) FROM acc_voucher v"
            " JOIN acc_voucher_line l ON l.company_id = v.company_id AND l.voucher_id = v.id"
            " WHERE v.company_id = :c AND v.status = :posted AND v.source_doc_kind = 'pur_receipt'"
            " AND v.source_doc_id = ANY(:ids) AND l.account_id = :a"
        ),
        {"c": company_id, "posted": messages.POSTED, "ids": ids, "a": account_id},
    ).scalar_one()
    return len(ids), int(tax)


def _non_deductible_receipts(
    db: Session, company_id: uuid.UUID, period: str, result: VatResult
) -> tuple[list[str], int]:
    """事件自動建立（進貨、委外加工費）但扣抵代號設為 3、4 的憑證：進貨傳票的稅額仍在進項稅額。
    沿用 `compute` 剛算好的計入憑證；讀回的快照沒有時再查一次。"""
    counted = result.counted
    if counted is None:
        counted, _excluded = vat_compute.counted_input_docs(db, company_id, period)
    labels: list[str] = []
    tax = 0
    for c in counted:
        row = c.row
        if not input_docs.merges(row) or row.format_code in ("23", "24"):
            continue
        if input_docs.deductible(row.deduction_code) or not c.tax:
            continue
        labels.append(
            f"{row.doc_no}（{input_docs.source_label(row.source_kind, row.source_doc_no)}）"
        )
        tax += c.tax
    return labels, tax


def _input_explained(
    db: Session,
    company_id: uuid.UUID,
    account_id: uuid.UUID,
    months: list[str],
    period: str,
    result: VatResult,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    fees = _unlinked_fees(db, company_id, months)
    if fees:
        out.append(
            _item(
                INPUT,
                fees,
                "平台手續費的發票還沒對應到進項憑證（匯入大平台進項發票後，金額相符的會自動連結），"
                f"差 {_yuan(fees)} 元",
                False,
            )
        )
    count, missing = _missing_receipts_tax(db, company_id, account_id, months)
    if missing:
        out.append(
            _item(
                INPUT,
                missing,
                f"已過帳但還沒有進項憑證的進貨單 {count} 張，進項稅額 {_yuan(missing)} 元，"
                "補上供應商發票號碼後才能扣抵",
                False,
            )
        )
    labels, tax = _non_deductible_receipts(db, company_id, period, result)
    if tax:
        out.append(
            _item(
                INPUT,
                tax,
                f"發票 {'、'.join(labels)} 設為不得扣抵，但進貨時稅額記在進項稅額，"
                f"差 {_yuan(tax)} 元；"
                "請做一張傳票把這筆稅額轉到進貨成本或費用",
                False,
            )
        )
    for item in result.excluded_inputs:
        if item["tax"]:
            out.append(
                _item(
                    INPUT,
                    int(item["tax"]),
                    f"{item['source']} 已經作廢，但沖回傳票還沒入帳（請到入帳待處理重新入帳），"
                    f"發票 {item['doc_no']} 的稅額 {_yuan(int(item['tax']))} 元不計入本期",
                    False,
                )
            )
    return out


def _residual(kind: str, amount: int, book: int, filed: int) -> dict[str, Any]:
    noun = KIND_LABELS[kind]
    side = "帳上" if amount > 0 else "申報"
    return _item(
        kind,
        amount,
        f"帳上本期{noun} {_yuan(book)} 元，申報 {_yuan(filed)} 元；扣掉上面說明的部分後，"
        f"{side}還多 {_yuan(abs(amount))} 元找不到原因，請確認",
        True,
    )


def differences(
    db: Session, company_id: uuid.UUID, period: str, result: VatResult
) -> list[dict[str, Any]]:
    cycle = input_docs.cycle_of(db, company_id)
    months = periods.months_of(period, cycle)
    roles = RoleAccounts(db, company_id)
    out: list[dict[str, Any]] = []

    output_vat = roles.get("output_vat")
    book_out = -book_movement(db, company_id, output_vat, months)
    filed_out = int(result.output["total_tax"])
    if not result.source_registered:
        if book_out:
            out.append(
                _item(
                    OUTPUT,
                    book_out,
                    f"電子發票模組未啟用，系統沒有發票資料可以比對；帳上本期銷項稅額 "
                    f"{_yuan(book_out)} 元，請記帳士在申報系統核對",
                    False,
                )
            )
    else:
        explained = _output_explained(db, company_id, output_vat, months, result)
        out += explained
        rest = book_out - filed_out - sum(i["amount"] for i in explained)
        if rest:
            out.append(_residual(OUTPUT, rest, book_out, filed_out))

    input_vat = roles.get("input_vat")
    book_in = book_movement(db, company_id, input_vat, months)
    filed_in = int(result.input["deductible_tax"])
    explained = _input_explained(db, company_id, input_vat, months, period, result)
    out += explained
    rest = book_in - filed_in - sum(i["amount"] for i in explained)
    if rest:
        out.append(_residual(INPUT, rest, book_in, filed_in))
    return out
