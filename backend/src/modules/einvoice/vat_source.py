"""401 銷項資料來源（細部設計 §5.10「401 申報資料」；Task 12）。

實作子專案 3 的 `VatOutputSource`（契約與各欄的意思見 `accounting.vat.output_sources`），由
`module.py` 以 `output_sources.register(EInvoiceVatSource())` 註冊。只讀 `einvoice`、
`einvoice_allowance` 與 `einvoice_allowance_line`；測試環境試開的 `einvoice_trial` 從不讀。

**適用的公司**：`enabled(db, company_id)`——公司的模組有 `einvoice` 時才適用；沒有的公司子專案 3
視同沒有註冊來源（`output_sources.for_company`，提醒「電子發票模組未啟用」）。

**期別**：`period` 是民國年＋期末月（例如 `"11512"`），包含的月份依公司會計設定的 `vat_cycle`
以 `vat.periods.months_of` 取得。發票與折讓的日期是 `issued_at` 的臺灣日期（外部登錄的發票，
`issued_at` 是發票日期）。

**計入的發票**：日期在期別內、有號碼、狀態不是 `draft|queued|issuing|rejected|withdrawn`（還沒
開出、被退件或撤回的都沒有開出）。`voided`、`cancelled`（作廢、註銷）計入張數與作廢清單，
金額一律不算；`void_pending`、`cancel_pending` 在加值中心確認前仍是有效發票。

**金額欄**（系統開立與外部登錄相同，一律讀發票保存的值，不在這裡重算）：
- 應稅：`taxable_net`／`taxable_tax`（B2C 也是每張發票保存的未稅與稅額）；
- 零稅率：`zero_tax_sales_amount`，通關註記 `2` 是經海關出口，其他（`1` 或未填）是非經海關；
- 免稅：`free_tax_sales_amount`。
混合稅別（課稅別 9）的發票三欄各自有值（外部登錄的門市發票依裁定 R-17 寫入），明細依稅別拆成多列、
同一個號碼；三欄都是 0 的發票仍列一列（稅別取發票的課稅別，課稅別 9 時當應稅）。

**發票種類**：系統開立是 `e_invoice`（有統編的 `kind='b2b'` 也是電子發票），外部登錄依
`external_kind`。`einvoice_taxable_*` 是 `e_invoice` 與 `cash_register_triplicate`，
`b2c_inclusive_total` 是其中沒有買方統編者的應稅含稅額；`triplicate_*` 是 `triplicate` 與
`computer`；`duplicate_register_inclusive` 是 `cash_register_duplicate` 的應稅含稅額。
`external_by_kind` 是外部登錄未作廢者依種類的明細（`net` 含零稅率與免稅，`total = net + tax`）。

**折讓**：折讓日期在期別內、有開立時間、狀態不是 `queued|issuing|rejected|withdrawn|voided`。
課稅別 9 的折讓依 `einvoice_allowance_line.tax_type` 拆開（裁定 R-17），其他用折讓本身的
`amount`／`tax_amount`。`returns` 依稅別 `taxable`／`zero_rated`／`exempt` 加總；明細的種類是
`e_invoice_allowance`、號碼是原發票號碼、買方統編取原發票。已作廢的折讓不列明細。

**申報前的提醒**（`filing_warnings`，Task 13，T12 concern 2、M-3）：建立時間在期別內、送出後
沒有確定結果的發票（`issuing` + `needs_query`）與折讓（`allowance_unconfirmed`、`issuing` +
`needs_query`）——它們有可能已在加值中心開出，卻還沒計入 401；以及折讓日期在期別內、送出作廢後
沒有確定結果的折讓（`allowance_void_unconfirmed`，401 仍計入它們）。只提醒、不擋下申報（綠界可能
一直查不到，擋下會讓公司無法申報）。準備時（`compute`）與標記已申報時（`filing.mark_filed_command`
的回應 `warnings`）各檢查一次；申報之後才記下開立結果、而開立時間落在已申報期別的系統發票與折讓
（`recorded_at` 晚於申報時間），需要處理清單列為 `filed_period_changed`（`attention`）。

**明細分頁**：每頁 `PAGE_SIZE` 列，依（日期, 號碼）排序（同號碼時發票在折讓之前，再依折讓單號
與稅別）；`next_cursor` 是最後一列的排序鍵（JSON），以鍵值往後接續，不是位移。
`source_ref` 是 `{source_kind}:{source_doc_no}`（折讓是 `{source_kind}:{折讓單號}`），
沒有來源時是 None。
"""

import json
import uuid
from datetime import date, datetime, time
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.modules.einvoice.periods import TAIPEI
from src.modules.erp.accounting import settings as acc_settings
from src.modules.erp.accounting.vat import periods as vat_periods
from src.modules.erp.accounting.vat.output_sources import (
    Page,
    VatDetailRow,
    VatPeriodSummary,
)
from src.platform.context import WorkspaceRow

PAGE_SIZE = 500

MODULE = "einvoice"

SYSTEM_KIND = "e_invoice"
ALLOWANCE_KIND = "e_invoice_allowance"
# 沒有開出（或撤回）的發票與折讓
NOT_ISSUED = ("draft", "queued", "issuing", "rejected", "withdrawn")
ALLOWANCE_EXCLUDED = ("queued", "issuing", "rejected", "withdrawn", "voided")
VOIDED_STATUSES = ("voided", "cancelled")
EINVOICE_ROW_KINDS = ("e_invoice", "cash_register_triplicate")
TRIPLICATE_KINDS = ("triplicate", "computer")
DUPLICATE_KIND = "cash_register_duplicate"
CUSTOMS = "2"
NON_CUSTOMS = "1"
VOIDED_CATEGORY = "F"
RETURN_KEYS = {"1": "taxable", "2": "zero_rated", "3": "exempt"}
MSG_BAD_CURSOR = "明細的分頁位置不正確"


def _in(values: tuple[str, ...]) -> str:
    """模組常數組成的 SQL 清單（不是使用者輸入）。"""
    return ", ".join(f"'{v}'" for v in values)


# 期別內計入的發票（一張一列）
_INVOICES = f"""
inv AS (
    SELECT e.number, e.origin, e.buyer_tax_id, e.tax_type, e.customs_clearance_mark AS customs,
        (e.issued_at AT TIME ZONE 'Asia/Taipei')::date AS d,
        CASE WHEN e.origin = 'system' THEN '{SYSTEM_KIND}' ELSE e.external_kind END AS ikind,
        e.taxable_net AS t_net, e.taxable_tax AS t_tax,
        e.zero_tax_sales_amount AS zero, e.free_tax_sales_amount AS free,
        e.status IN ({_in(VOIDED_STATUSES)}) AS voided,
        e.source_kind, e.source_doc_no
    FROM einvoice e
    WHERE e.company_id = :c AND e.number IS NOT NULL
        AND e.issued_at >= :start AND e.issued_at < :end
        AND e.status NOT IN ({_in(NOT_ISSUED)})
)"""

# 期別內計入的折讓（一張一列）與依稅別拆開的金額
_ALLOWANCES = f"""
alw AS (
    SELECT a.id, a.allowance_number, a.source_kind, a.tax_type, a.amount, a.tax_amount,
        (a.issued_at AT TIME ZONE 'Asia/Taipei')::date AS d,
        o.number AS orig_no, o.buyer_tax_id
    FROM einvoice_allowance a
    JOIN einvoice o ON o.id = a.invoice_id
    WHERE a.company_id = :c AND a.issued_at IS NOT NULL
        AND a.issued_at >= :start AND a.issued_at < :end
        AND a.status NOT IN ({_in(ALLOWANCE_EXCLUDED)})
),
alw_part AS (
    SELECT id, tax_type AS cat, amount AS net, tax_amount AS tax FROM alw WHERE tax_type <> '9'
    UNION ALL
    SELECT l.allowance_id, l.tax_type, sum(l.amount), sum(l.tax)
    FROM einvoice_allowance_line l JOIN alw ON alw.id = l.allowance_id
    WHERE alw.tax_type = '9'
    GROUP BY l.allowance_id, l.tax_type
)"""

_SUMMARY = f"""
WITH {_INVOICES}
SELECT
    count(*) AS used,
    count(*) FILTER (WHERE voided) AS voided,
    coalesce(sum(t_net) FILTER (WHERE NOT voided AND ikind IN ({_in(EINVOICE_ROW_KINDS)})), 0)
        AS e_net,
    coalesce(sum(t_tax) FILTER (WHERE NOT voided AND ikind IN ({_in(EINVOICE_ROW_KINDS)})), 0)
        AS e_tax,
    coalesce(sum(t_net + t_tax) FILTER (
        WHERE NOT voided AND ikind IN ({_in(EINVOICE_ROW_KINDS)}) AND buyer_tax_id IS NULL
    ), 0) AS b2c_inclusive,
    coalesce(sum(t_net) FILTER (WHERE NOT voided AND ikind IN ({_in(TRIPLICATE_KINDS)})), 0)
        AS tri_net,
    coalesce(sum(t_tax) FILTER (WHERE NOT voided AND ikind IN ({_in(TRIPLICATE_KINDS)})), 0)
        AS tri_tax,
    coalesce(sum(t_net + t_tax) FILTER (WHERE NOT voided AND ikind = '{DUPLICATE_KIND}'), 0)
        AS dup,
    coalesce(sum(zero) FILTER (WHERE NOT voided AND customs = '{CUSTOMS}'), 0) AS zero_customs,
    coalesce(sum(zero) FILTER (WHERE NOT voided AND customs IS DISTINCT FROM '{CUSTOMS}'), 0)
        AS zero_non_customs,
    coalesce(sum(free) FILTER (WHERE NOT voided), 0) AS exempt
FROM inv
"""

_VOIDED_NOS = f"""
WITH {_INVOICES}
SELECT number FROM inv WHERE voided ORDER BY d, number
"""

_EXTERNAL = f"""
WITH {_INVOICES}
SELECT ikind, count(*) AS n, sum(t_net + zero + free) AS net, sum(t_tax) AS tax
FROM inv WHERE origin = 'external' AND NOT voided
GROUP BY ikind ORDER BY ikind
"""

_RETURNS = f"""
WITH {_ALLOWANCES}
SELECT cat, sum(net) AS net, sum(tax) AS tax FROM alw_part GROUP BY cat ORDER BY cat
"""

# 明細：作廢的發票一列（F、金額 0）；其他發票依稅別拆成多列；折讓依稅別拆成多列。
# 排序鍵（d, no, grp, sub, cat）唯一：號碼在公司內唯一（撤回的除外，已排除），grp 0 是發票、
# 1 是折讓，sub 是折讓單號。
_DETAILS = f"""
WITH {_INVOICES}, {_ALLOWANCES},
detail AS (
    SELECT d, number AS no, 0 AS grp, '' AS sub, '{VOIDED_CATEGORY}' AS cat, ikind AS kind,
        buyer_tax_id, 0::bigint AS net, 0::bigint AS tax, NULL::text AS customs, true AS voided,
        source_kind, source_doc_no AS doc_no
    FROM inv WHERE voided
    UNION ALL
    SELECT i.d, i.number, 0, '', p.cat, i.ikind, i.buyer_tax_id, p.net, p.tax,
        CASE WHEN p.cat = '2' THEN coalesce(i.customs, '{NON_CUSTOMS}') END, false,
        i.source_kind, i.source_doc_no
    FROM inv i
    CROSS JOIN LATERAL (
        VALUES ('1', i.t_net, i.t_tax), ('2', i.zero, 0::bigint), ('3', i.free, 0::bigint)
    ) AS p (cat, net, tax)
    WHERE NOT i.voided AND (
        p.net + p.tax > 0
        OR (i.t_net + i.t_tax + i.zero + i.free = 0
            AND p.cat = CASE WHEN i.tax_type = '9' THEN '1' ELSE i.tax_type END)
    )
    UNION ALL
    SELECT a.d, a.orig_no, 1, a.allowance_number, p.cat, '{ALLOWANCE_KIND}', a.buyer_tax_id,
        p.net, p.tax, NULL, false, a.source_kind, a.allowance_number
    FROM alw a JOIN alw_part p ON p.id = a.id
)
SELECT * FROM detail
{{after}}
ORDER BY d, no, grp, sub, cat
LIMIT :limit
"""
_AFTER = "WHERE (d, no, grp, sub, cat) > (:a_d, :a_no, :a_grp, :a_sub, :a_cat)"


_UNCERTAIN = """
SELECT
    (SELECT count(*) FROM einvoice WHERE company_id = :c AND status = 'issuing' AND needs_query
        AND created_at >= :start AND created_at < :end) AS invoices,
    (SELECT count(*) FROM einvoice_allowance WHERE company_id = :c
        AND ((status = 'rejected' AND needs_query AND last_error_code = 'allowance_unconfirmed')
            OR (status = 'issuing' AND needs_query))
        AND created_at >= :start AND created_at < :end) AS allowances,
    (SELECT count(*) FROM einvoice_allowance WHERE company_id = :c
        AND status IN ('issued', 'stored') AND last_error_code = 'allowance_void_unconfirmed'
        AND issued_at >= :start AND issued_at < :end) AS allowance_voids
"""
MSG_UNCERTAIN_INVOICES = (
    "本期有 {n} 張發票送出後還沒確定是否已經開出，確定前不在 401 裡；請先到電子發票的"
    "「需要處理」確認再申報"
)
MSG_UNCERTAIN_ALLOWANCE_VOIDS = (
    "本期有 {n} 張折讓單送出作廢後還沒確定是否已經作廢，401 的退回及折讓仍計入它們；請先到"
    "電子發票的「需要處理」確認再申報"
)
MSG_UNCERTAIN_ALLOWANCES = (
    "本期有 {n} 張折讓單還沒確定是否已經開出，確定前不在 401 的退回及折讓裡；請先到電子發票的"
    "「需要處理」確認再申報"
)


def _bounds(db: Session, company_id: uuid.UUID, period: str) -> dict[str, Any]:
    """期別的起訖時間點（臺灣時間的月初，訖點不含）。"""
    cycle = acc_settings.get(db, company_id).vat_cycle
    months = vat_periods.months_of(period, cycle)
    first = date(int(months[0][:4]), int(months[0][4:]), 1)
    year, month = int(months[-1][:4]), int(months[-1][4:])
    after = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return {
        "c": company_id,
        "start": datetime.combine(first, time(), tzinfo=TAIPEI),
        "end": datetime.combine(after, time(), tzinfo=TAIPEI),
    }


def _cursor(row: Any) -> str:
    return json.dumps([row.d.isoformat(), row.no, row.grp, row.sub, row.cat], ensure_ascii=False)


def _parse_cursor(cursor: str) -> dict[str, Any]:
    try:
        d, no, grp, sub, cat = json.loads(cursor)
        return {
            "a_d": date.fromisoformat(d),
            "a_no": str(no),
            "a_grp": int(grp),
            "a_sub": str(sub),
            "a_cat": str(cat),
        }
    except (ValueError, TypeError) as exc:
        raise ValueError(MSG_BAD_CURSOR) from exc


def _source_ref(kind: str | None, doc_no: str | None) -> str | None:
    if kind is None or doc_no is None:
        return None
    return f"{kind}:{doc_no}"


class EInvoiceVatSource:
    """子專案 3 `VatOutputSource` 的電子發票實作。"""

    def enabled(self, db: Session, company_id: uuid.UUID) -> bool:
        """公司有啟用電子發票模組時，這個來源才適用。"""
        workspace = db.get(WorkspaceRow, company_id)
        return workspace is not None and MODULE in (workspace.modules or [])

    def filing_warnings(self, db: Session, company_id: uuid.UUID, period: str) -> list[str]:
        """申報前的提醒（見模組說明）。"""
        params = _bounds(db, company_id, period)
        row = db.execute(text(_UNCERTAIN), params).one()
        out = []
        if int(row.invoices):
            out.append(MSG_UNCERTAIN_INVOICES.format(n=int(row.invoices)))
        if int(row.allowances):
            out.append(MSG_UNCERTAIN_ALLOWANCES.format(n=int(row.allowances)))
        if int(row.allowance_voids):
            out.append(MSG_UNCERTAIN_ALLOWANCE_VOIDS.format(n=int(row.allowance_voids)))
        return out

    def period_summary(self, db: Session, company_id: uuid.UUID, period: str) -> VatPeriodSummary:
        params = _bounds(db, company_id, period)
        s = db.execute(text(_SUMMARY), params).one()
        voided_nos = [r.number for r in db.execute(text(_VOIDED_NOS), params)]
        external = {
            r.ikind: {
                "count": int(r.n),
                "net": int(r.net),
                "tax": int(r.tax),
                "total": int(r.net) + int(r.tax),
            }
            for r in db.execute(text(_EXTERNAL), params)
        }
        returns = {
            RETURN_KEYS[r.cat]: {"net": int(r.net), "tax": int(r.tax)}
            for r in db.execute(text(_RETURNS), params)
        }
        return VatPeriodSummary(
            invoices_used=int(s.used),
            voided_count=int(s.voided),
            einvoice_taxable_net=int(s.e_net),
            einvoice_taxable_tax=int(s.e_tax),
            b2c_inclusive_total=int(s.b2c_inclusive),
            triplicate_net=int(s.tri_net),
            triplicate_tax=int(s.tri_tax),
            duplicate_register_inclusive=int(s.dup),
            zero_rated_non_customs=int(s.zero_non_customs),
            zero_rated_customs=int(s.zero_customs),
            exempt=int(s.exempt),
            returns=returns,
            voided_invoice_nos=voided_nos,
            external_by_kind=external,
        )

    def period_details(
        self, db: Session, company_id: uuid.UUID, period: str, cursor: str | None
    ) -> Page:
        params = _bounds(db, company_id, period)
        params["limit"] = PAGE_SIZE + 1
        after = ""
        if cursor is not None:
            params.update(_parse_cursor(cursor))
            after = _AFTER
        rows = list(db.execute(text(_DETAILS.format(after=after)), params))
        more = len(rows) > PAGE_SIZE
        rows = rows[:PAGE_SIZE]
        items = [
            VatDetailRow(
                invoice_kind=r.kind,
                invoice_no=r.no,
                invoice_date=r.d,
                buyer_tax_id=r.buyer_tax_id,
                net=int(r.net),
                tax=int(r.tax),
                tax_category=r.cat,
                customs=r.customs,
                voided=bool(r.voided),
                source_ref=_source_ref(r.source_kind, r.doc_no),
            )
            for r in rows
        ]
        return Page(items=items, next_cursor=_cursor(rows[-1]) if more else None)
