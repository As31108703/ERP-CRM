"""匯出給當事人（子專案 6 Task 20；命令 `privacy.export_subject`，「匯出當事人資料」）。

`{request_id, key_kind, key_value}`：請求要未結案，查找鍵要是建立請求時的當事人。產生只含這個人
資料的 xlsx（每個來源一頁；每一列是一筆命中，欄位是那一列的資料，去掉公司欄位、標為密鑰與加密的
欄位），存 24 小時；下載代碼只在命令的回應出現一次（`reveal.download_token`），資料庫只存雜湊。
稽核記筆數（`rows`）與來源數；下載時另由匯出稽核中介層記 `data.exported`。

`GET /api/v1/privacy/exports/{token}`：下載（`privacy:manage`）；別家公司或不存在 404
`privacy_export_missing`，超過 24 小時 410 `privacy_export_expired`。
"""

import hashlib
import io
import json
import secrets
import uuid
from datetime import timedelta
from typing import Any

from openpyxl import Workbook
from sqlmodel import Session, select

from src.core import clock
from src.core.problem import Problem
from src.modules.privacy import requests, sources
from src.modules.privacy.entity import PrivacyExportRow
from src.platform import audit, company_data
from src.platform.context import CommandContext
from src.platform.fileimport.reader import csv_guard

EXPORT = "privacy.export_subject"
TARGET = "privacy_export"
TTL = timedelta(hours=24)
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
SHEET_MAX = 31
CELL_MAX = 32_000


def download_note() -> str:
    """匯出給當事人之後畫面上的說明（下載代碼的期限取自 `TTL`）。"""
    hours = int(TTL.total_seconds() // 3600)
    return f"已開始下載當事人資料檔，請交給當事人。下載代碼 {hours} 小時內有效，過期請重新匯出。"


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _cell(value: Any) -> Any:
    if value is None or isinstance(value, bool | int | float):
        return value
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return csv_guard(text[:CELL_MAX])


def _sheet_title(label: str, used: set[str]) -> str:
    base = "".join(c for c in label if c not in "[]:*?/\\")[:SHEET_MAX] or "資料"
    title, n = base, 2
    while title in used:
        suffix = f"（{n}）"
        title = base[: SHEET_MAX - len(suffix)] + suffix
        n += 1
    used.add(title)
    return title


def build(db: Session, company_id: uuid.UUID, hits: list[sources.Hit]) -> tuple[bytes, int]:
    """xlsx 內容與資料列數。沒有任何命中時只有一頁說明。"""
    schema = company_data.discover(db)
    secret = {name: t.secret for name, t in schema.tables.items()}
    groups: dict[str, list[dict[str, Any]]] = {}
    labels: dict[str, str] = {}
    for hit in hits:
        row = sources.export_row(db, company_id, hit, secret)
        if row is None:
            continue
        groups.setdefault(hit.source, []).append(row)
        labels[hit.source] = hit.label
    book = Workbook(write_only=True)
    used: set[str] = set()
    total = 0
    if not groups:
        sheet = book.create_sheet(_sheet_title("說明", used))
        sheet.append(["沒有找到這個人的資料"])
    for name, rows in groups.items():
        sheet = book.create_sheet(_sheet_title(labels[name], used))
        columns: list[str] = []
        for row in rows:
            columns.extend(k for k in row if k not in columns)
        sheet.append(columns)
        for row in rows:
            sheet.append([_cell(row.get(c)) for c in columns])
            total += 1
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue(), total


def export_subject(ctx: CommandContext, body: dict[str, Any]) -> str:
    request, key = requests.subject_of(ctx, body)
    company_id = ctx.require_workspace().id
    hits = sources.find_subject(ctx.db, company_id, key)
    data, rows = build(ctx.db, company_id, hits)
    token = secrets.token_urlsafe(32)
    row = PrivacyExportRow(
        company_id=company_id,
        request_id=request.id or 0,
        token_hash=token_hash(token),
        file_data=data,
        row_count=rows,
        created_by=ctx.account.id if ctx.account is not None else None,
        created_at=ctx.now,
        expires_at=ctx.now + TTL,
    )
    ctx.db.add(row)
    ctx.db.flush()
    ctx.reveal = {"download_token": token}
    audit.note(
        ctx,
        target_kind=TARGET,
        target_id=str(row.id),
        changes={"request_id": request.id, "rows": rows, "sources": len({h.source for h in hits})},
    )
    return str(row.id)


def load_download(ctx: CommandContext, token: str) -> PrivacyExportRow:
    missing = Problem(404, "privacy_export_missing", "找不到這份匯出檔")
    if not token or len(token) > 100:
        raise missing
    row = ctx.db.exec(
        select(PrivacyExportRow).where(PrivacyExportRow.token_hash == token_hash(token))
    ).first()
    if row is None or row.company_id != ctx.require_workspace().id:
        raise missing
    if row.file_data is None or row.expires_at <= clock.utcnow():
        raise Problem(410, "privacy_export_expired", "這份匯出檔已經超過 24 小時，請重新匯出")
    return row
