"""帳簿、報表與對帳單共用的 HTTP 輸出：同一個網址加 `format=xlsx|pdf` 就是下載檔。

- `parse_format(value)`：沒填是 `json`；不是 `json`、`xlsx`、`pdf` 時 422 `query_invalid`；
- `respond(ctx, ascii_name, out, fmt)`：`out` 是統一輸出 `{title, period_label, columns, rows}`
  （帳簿與報表的 HTTP 形狀），`json` 時原樣回傳，否則產生檔案；頁首的公司名稱、統一編號、
  期間、列印時間（台北時間）與列印者取自目前的公司與身分。
"""

import re
from typing import Any
from urllib.parse import quote

from fastapi import Response

from src.core import clock
from src.core.problem import Problem
from src.modules.erp.accounting.ledger import pdf, xlsx
from src.platform.context import CommandContext

JSON = "json"
XLSX = "xlsx"
PDF = "pdf"
_FORMAT_RE = re.compile(r"json|xlsx|pdf", re.ASCII)


def parse_format(value: str | None) -> str:
    if value is None or value == "":
        return JSON
    if _FORMAT_RE.fullmatch(value) is None:
        raise Problem(422, "query_invalid", "查詢條件不正確")
    return value


def header(ctx: CommandContext, period_label: str) -> dict[str, Any]:
    company = ctx.require_workspace()
    printed_by = ctx.account.display_name if ctx.account is not None else ""
    return {
        "company": company.company_name,
        "tax_id": company.tax_id,
        "period": period_label,
        "printed_at": ctx.now.astimezone(clock.TAIPEI).strftime("%Y-%m-%d %H:%M"),
        "printed_by": printed_by,
    }


def _file_name(out: dict[str, Any]) -> str:
    name = "_".join(p for p in (out.get("title"), out.get("period_label")) if p)
    return re.sub(r"[\\/:*?\"<>|\s]+", "_", name) or "報表"


def respond(ctx: CommandContext, ascii_name: str, out: dict[str, Any], fmt: str) -> Any:
    if fmt == JSON:
        return out
    title = out["title"]
    head = header(ctx, out.get("period_label", ""))
    # 報表的第一欄（鍵 `label`）的值是列的 `label`
    rows = [
        {**r, "cells": {"label": r["label"], **r["cells"]}} if "label" in r else r
        for r in out["rows"]
    ]
    if fmt == XLSX:
        content = xlsx.render(title, head, out["columns"], rows)
        media = xlsx.MEDIA_TYPE
    else:
        content = pdf.render(title, head, out["columns"], rows, font_path=ctx.settings.app.pdf_font)
        media = pdf.MEDIA_TYPE
    name = f"{_file_name(out)}.{fmt}"
    disposition = f"attachment; filename=\"{ascii_name}.{fmt}\"; filename*=UTF-8''{quote(name)}"
    return Response(content, media_type=media, headers={"Content-Disposition": disposition})
