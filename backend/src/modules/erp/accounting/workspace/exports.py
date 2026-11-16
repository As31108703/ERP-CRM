"""給記帳士帶回自己軟體的匯出檔（`accounting:read`）。

- `vouchers_csv(db, company_id, date_from, date_to, encoding) -> (bytes, replaced)`：期間內
  （傳票日期）已過帳傳票的每一列明細，欄位依序是 `VOUCHER_COLUMNS`（記帳軟體匯入格式的
  固定欄名）。金額是整數元、沒有千分位；文字格以 `fileimport.reader.csv_guard` 防公式注入。
  `encoding`：
  - `utf-8-sig`（預設）：UTF-8 加 BOM（Excel 直接開啟不會亂碼）；
  - `cp950`：Big5（Windows 繁體中文）；cp950 沒有的字換成「？」，`replaced` 是換掉的字數
    （回應標頭 `X-Encoding-Replaced`）。
- `account_balances(db, company_id, period_from, period_to) -> dict`：科目餘額表（試算表的本期
  發生額：期初、借方、貸方、期末），統一輸出 `{title, period_label, columns, rows}`，由
  `ledger.export.respond` 產生 Excel。
"""

import csv
import io
import uuid
from datetime import date
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.modules.erp.accounting.ledger import books
from src.modules.erp.accounting.voucher import display
from src.platform.fileimport.reader import csv_guard

UTF8 = "utf-8-sig"
CP950 = "cp950"
ENCODINGS = (UTF8, CP950)
REPLACEMENT = "？"
VOUCHER_COLUMNS = (
    "傳票日期",
    "傳票號碼",
    "傳票類別",
    "序號",
    "科目代碼",
    "科目名稱",
    "摘要",
    "借方金額",
    "貸方金額",
    "往來對象統一編號",
    "往來對象名稱",
    "發票號碼",
)
BALANCES_TITLE = "科目餘額表"

_LINES = text(
    """
    SELECT v.voucher_date, v.doc_no, v.display_type, l.seq, a.code, a.name,
           COALESCE(NULLIF(l.memo, ''), v.summary) AS summary, l.debit, l.credit,
           l.party_kind, l.party_id, l.invoice_no
    FROM acc_voucher_line l
    JOIN acc_voucher v ON v.company_id = l.company_id AND v.id = l.voucher_id
    JOIN acc_account a ON a.company_id = l.company_id AND a.id = l.account_id
    WHERE l.company_id = :c AND v.status = 'posted'
      AND v.voucher_date >= :f AND v.voucher_date <= :t
    ORDER BY v.voucher_date, v.seq, l.seq
    """
)


def _tax_ids(db: Session, company_id: uuid.UUID, party_ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not party_ids:
        return {}
    rows = db.execute(
        text(
            "SELECT party_id, tax_id FROM party_trade_profile"
            " WHERE company_id = :c AND party_id = ANY(:ids) AND tax_id IS NOT NULL"
        ),
        {"c": company_id, "ids": list(party_ids)},
    ).all()
    return {pid: tax_id for pid, tax_id in rows}


def _encode_cp950(content: str) -> tuple[bytes, int]:
    try:
        return content.encode(CP950), 0
    except UnicodeEncodeError:
        pass
    out = bytearray()
    replaced = 0
    for ch in content:
        try:
            out += ch.encode(CP950)
        except UnicodeEncodeError:
            out += REPLACEMENT.encode(CP950)
            replaced += 1
    return bytes(out), replaced


def vouchers_csv(
    db: Session, company_id: uuid.UUID, date_from: date, date_to: date, encoding: str
) -> tuple[bytes, int]:
    rows = db.execute(_LINES, {"c": company_id, "f": date_from, "t": date_to}).all()
    keys = {(r.party_kind, r.party_id) for r in rows if r.party_id is not None}
    names = display.party_names(db, company_id, keys)
    tax_ids = _tax_ids(db, company_id, {pid for kind, pid in keys if kind != "channel"})
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(VOUCHER_COLUMNS)
    for r in rows:
        party = (r.party_kind, r.party_id) if r.party_id is not None else None
        writer.writerow(
            [
                r.voucher_date.isoformat(),
                csv_guard(r.doc_no or ""),
                csv_guard(r.display_type),
                r.seq,
                csv_guard(r.code),
                csv_guard(r.name),
                csv_guard(r.summary or ""),
                r.debit,
                r.credit,
                csv_guard(tax_ids.get(r.party_id, "")) if party is not None else "",
                csv_guard(names.get(party, "")) if party is not None else "",
                csv_guard(r.invoice_no or ""),
            ]
        )
    content = buf.getvalue()
    if encoding == CP950:
        return _encode_cp950(content)
    return content.encode(UTF8), 0


def _col(key: str, label: str, numeric: bool = False) -> dict[str, Any]:
    return {"key": key, "label": label, "numeric": numeric}


def account_balances(
    db: Session, company_id: uuid.UUID, period_from: str, period_to: str
) -> dict[str, Any]:
    data = books.trial_balance(db, company_id, period_from, period_to, basis=books.MOVEMENT)
    columns = [
        _col("label", "科目"),
        _col("opening", "期初", True),
        _col("debit", "借方", True),
        _col("credit", "貸方", True),
        _col("closing", "期末", True),
    ]
    rows: list[dict[str, Any]] = []
    for r in data["rows"]:
        a = r["account"]
        rows.append(
            {
                "level": a["level"],
                "kind": "line" if a["postable"] else "subtotal",
                "cells": {
                    "label": f"{a['code']} {a['name']}",
                    "opening": r["opening"],
                    "debit": r["debit"],
                    "credit": r["credit"],
                    "closing": r["closing"],
                },
            }
        )
    totals = data["totals"]
    rows.append(
        {
            "level": 0,
            "kind": "total",
            "cells": {"label": "合計", "debit": totals["debit"], "credit": totals["credit"]},
        }
    )
    return {
        "title": BALANCES_TITLE,
        "period_label": data["period_label"],
        "columns": columns,
        "rows": rows,
    }
