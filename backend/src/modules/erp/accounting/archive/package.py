"""年度封存包、保存年限與「匯出全部年度封存包」（細部設計 §5.16）。

- `build(ctx, fiscal_year) -> ArchiveInfo`：年結命令內產生 `{storage_dir}/archives/{company_id}/
  {fiscal_year}.zip`，內容是日記簿、總分類帳、明細分類帳（應收、應付、各銀行帳戶）、試算表、損益表、
  資產負債表、權益變動表的 PDF（與帳簿、報表的下載檔同一個產生方式），全部傳票（`傳票.csv`）與
  明細（`傳票明細.csv`，記帳軟體匯入格式），這個年度的傳票與它們的業務單據掛著的原始憑證附件，
  以及 `manifest.json`（`files: [{path, sha256, size}]`、`generated_at`、`generated_by`、
  `coa_template`；檔案不見的附件列在 `missing_attachments`）。`manifest_sha256` 是 manifest.json
  內容的 SHA-256（年結把它記在年度列並寫進稽核紀錄）。

  **檔案與交易**：先寫到同一個目錄的暫存檔（`.build-*`），在命令的資料庫交易**提交之後**才改名為
  正式的封存包；交易回滾（命令後面的步驟失敗、鎖衝突重試）或沒有提交就結束時刪掉暫存檔。所以
  回滾的年結不會留下（或蓋掉）正式的封存包；重新開啟後再年結時，新的封存包也是提交後才取代舊的。
  提交後改名失敗（例如磁碟滿）只記日誌：下載時發現檔案不見或 manifest 雜湊與年度列不符會回
  404 `file_missing`，請重新開啟年度再年結。
- `retention(fiscal_year_end) -> {vouchers_until, books_until}`：憑證保存至年度決算終了後 5 年、
  帳簿保存至 10 年的年底（商業會計法第 26、27 條、稅捐稽徵機關管理營利事業會計帳簿憑證辦法
  第 9 條；起算日以年度最後一天所在的年度計）。
- `export_all(ctx) -> str`：命令 `archive.export_all`（`accounting:read`，「匯出全部年度封存包」），
  把已年結年度的封存包（不重新產生）合成一個 zip，存在 `{storage_dir}/archive-exports/
  {company_id}/{account_id}/{export_id}.zip`（同樣提交後才改名），回傳 export id；
  `export_file(ctx, export_id)` 只給建立它的帳號下載（其他人 404 `record_missing`），24 小時後
  過期，`purge_exports(storage_dir, now)` 由每日清理工作刪除。
- `download(ctx, fiscal_year)`：年度封存包的下載（檢查 manifest 雜湊與年度列相符）。

下載與匯出只讀目前公司的資料夾，不會含其他公司的資料。
"""

import csv
import hashlib
import io
import json
import logging
import os
import re
import tempfile
import time
import uuid
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi.responses import FileResponse
from sqlalchemy import event, text
from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem
from src.modules.erp.accounting import settings as acc_settings
from src.modules.erp.accounting.closing import month as closing_month
from src.modules.erp.accounting.closing import year as closing_year
from src.modules.erp.accounting.coa import service as coa
from src.modules.erp.accounting.ledger import common, export
from src.modules.erp.accounting.ledger import router as ledger_router
from src.modules.erp.accounting.voucher import messages, periods
from src.modules.erp.accounting.workspace import exports
from src.platform.context import CommandContext, WorkspaceRow
from src.platform.fileimport.reader import csv_guard

_log = logging.getLogger(__name__)

ARCHIVE_DIR = "archives"
EXPORT_DIR = "archive-exports"
EXPORT_TTL = timedelta(hours=24)
TMP_PREFIX = ".build-"
MANIFEST = "manifest.json"
ZIP_MEDIA = "application/zip"
VOUCHERS_YEARS = 5
BOOKS_YEARS = 10

_SAFE_RE = re.compile(r"[\\/:*?\"<>|\s]+")


@dataclass(frozen=True)
class ArchiveInfo:
    path: Path
    manifest_sha256: str
    size: int
    files: list[dict[str, Any]]


# --- 路徑與名稱 -------------------------------------------------------------------------------


def _root(ctx: CommandContext) -> Path:
    return Path(ctx.settings.app.storage_dir)


def archive_path(root: Path, company_id: uuid.UUID, fiscal_year: int) -> Path:
    return root / ARCHIVE_DIR / str(company_id) / f"{fiscal_year}.zip"


def _safe(name: str) -> str:
    return _SAFE_RE.sub("_", name).strip("._") or "檔案"


def file_name(db: Session, company_id: uuid.UUID, fiscal_year: int) -> str:
    """下載檔名：「04595257_2025_年度封存包.zip」（沒有統一編號時用公司名稱）。"""
    company = db.get(WorkspaceRow, company_id)
    who = (company.tax_id or company.company_name) if company is not None else ""
    return f"{_safe(who)}_{fiscal_year}_年度封存包.zip"


def retention(fiscal_year_end: date) -> dict[str, date]:
    return {
        "vouchers_until": date(fiscal_year_end.year + VOUCHERS_YEARS, 12, 31),
        "books_until": date(fiscal_year_end.year + BOOKS_YEARS, 12, 31),
    }


def _storage_error() -> Problem:
    return Problem(
        503,
        "storage_unavailable",
        "封存包的存放空間沒辦法寫入，請系統管理員確認 APP__STORAGE_DIR 的目錄存在而且可以寫入",
    )


# --- 暫存檔與交易 -----------------------------------------------------------------------------


def _temp_for(target: Path) -> Path:
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=TMP_PREFIX, suffix=".zip")
    except OSError:
        raise _storage_error() from None
    os.close(fd)
    return Path(tmp)


def _discard(tmp: Path) -> None:
    try:
        tmp.unlink(missing_ok=True)
    except OSError:
        _log.warning("刪不掉封存包的暫存檔 %s", tmp.name)


def publish_on_commit(db: Session, tmp: Path, target: Path) -> None:
    """交易提交後把暫存檔改名為 `target`；交易沒有提交就結束（回滾、關閉）時刪掉暫存檔。
    掛在這個 session 上，只處理目前這個最外層交易。"""
    state = {"finished": False}

    def after_commit(_session: Session) -> None:
        if state["finished"]:
            return
        state["finished"] = True
        try:
            os.replace(tmp, target)
        except OSError:
            # 資料庫已經提交，不能再讓命令失敗；下載時會發現檔案不見（`download`）
            _log.error("封存包提交後改名失敗：%s", target.name)
            _discard(tmp)

    def after_transaction_end(_session: Session, transaction: Any) -> None:
        if transaction.parent is not None or state["finished"]:
            return
        state["finished"] = True
        _discard(tmp)

    event.listen(db, "after_commit", after_commit)
    event.listen(db, "after_transaction_end", after_transaction_end)


# --- 內容 -------------------------------------------------------------------------------------


def _pdf(ctx: CommandContext, name: str, out: Any) -> bytes:
    """帳簿與報表的 PDF：路由回傳的 Response（`format=pdf`），或統一輸出 dict 交給 `export`。"""
    if isinstance(out, dict):
        out = export.respond(ctx, name, out, export.PDF)
    return bytes(out.body)


def _section(title: str) -> dict[str, Any]:
    return {"voucher_id": None, "kind": "section", "cells": {"summary": title}}


def _strip_title(title: str) -> str:
    return title.split("—", 1)[1] if "—" in title else title


def _accounts_with_data(db: Session, company_id: uuid.UUID, until: str) -> list[uuid.UUID]:
    """到 `until`（含）為止有過帳金額的科目，依科目樹順序。"""
    cal = common.Calendar(db, company_id)
    wanted = cal.periods(None, cal.key(until))
    if not wanted:
        return []
    found = set(
        db.execute(
            text(
                "SELECT DISTINCT account_id FROM acc_balance WHERE company_id = :c"
                " AND period = ANY(:p) AND (debit_total <> 0 OR credit_total <> 0)"
            ),
            {"c": company_id, "p": wanted},
        ).scalars()
    )
    chart = common.Chart(db, company_id)
    return [a for a in chart.order() if a in found]


def _general_ledger(ctx: CommandContext, d_from: str, d_to: str, adj: str) -> bytes:
    company_id = ctx.require_workspace().id
    rows: list[dict[str, Any]] = []
    columns: list[dict[str, Any]] = []
    period_label = ""
    for account_id in _accounts_with_data(ctx.db, company_id, adj):
        out = ledger_router.general(
            ctx, account_id=str(account_id), from_=d_from, to=d_to, fmt=None
        )
        columns, period_label = out["columns"], out["period_label"]
        rows += [_section(_strip_title(out["title"])), *out["rows"]]
    if not columns:
        columns = ledger_router._MOVE_COLUMNS
        period_label = f"{d_from} 至 {d_to}"
    data = {"title": "總分類帳", "period_label": period_label, "columns": columns, "rows": rows}
    return _pdf(ctx, "general-ledger", data)


def _subsidiary_accounts(db: Session, company_id: uuid.UUID) -> list[uuid.UUID]:
    """明細分類帳：應收、應付，與每個銀行帳戶（`bank` 角色母科目的細項）。"""
    role_map = coa.role_map(db, company_id)
    chart = common.Chart(db, company_id)
    out = [role_map[r] for r in ("ar", "ap") if r in role_map]
    bank = role_map.get("bank")
    if bank is not None:
        out += list(chart.children.get(bank, [])) or [bank]
    return [a for a in out if a in chart.by_id]


def _subsidiary_ledger(ctx: CommandContext, d_from: str, d_to: str) -> bytes:
    company_id = ctx.require_workspace().id
    rows: list[dict[str, Any]] = []
    columns: list[dict[str, Any]] = ledger_router._MOVE_COLUMNS
    for account_id in _subsidiary_accounts(ctx.db, company_id):
        out = ledger_router.subsidiary(
            ctx,
            account_id=str(account_id),
            party_kind=None,
            party_id=None,
            from_=d_from,
            to=d_to,
            fmt=None,
        )
        columns = out["columns"]
        rows += [_section(_strip_title(out["title"])), *out["rows"]]
    data = {
        "title": "明細分類帳",
        "period_label": f"{d_from} 至 {d_to}",
        "columns": columns,
        "rows": rows,
    }
    return _pdf(ctx, "subsidiary-ledger", data)


VOUCHER_HEADER = (
    "傳票號碼",
    "傳票日期",
    "期間",
    "種類",
    "狀態",
    "摘要",
    "金額",
    "沖回的傳票",
    "沖回這張的傳票",
    "原因",
    "來源單據",
)


def _vouchers_csv(db: Session, company_id: uuid.UUID, year_periods: list[str]) -> bytes:
    """這個年度（各月與決算調整期）已過帳與已作廢的傳票，一張一列。"""
    rows = db.execute(
        text(
            """
            SELECT v.id, v.doc_no, v.voucher_date, v.period, v.kind, v.status, v.summary,
                   v.reason, v.source_doc_no, r1.doc_no AS reverses, r2.doc_no AS reversed_by,
                   COALESCE((SELECT SUM(l.debit) FROM acc_voucher_line l
                             WHERE l.company_id = v.company_id AND l.voucher_id = v.id), 0) AS total
            FROM acc_voucher v
            LEFT JOIN acc_voucher r1
              ON r1.company_id = v.company_id AND r1.id = v.reverses_voucher_id
            LEFT JOIN acc_voucher r2
              ON r2.company_id = v.company_id AND r2.id = v.reversed_by_voucher_id
            WHERE v.company_id = :c AND v.period = ANY(:p) AND v.status <> 'draft'
            ORDER BY v.voucher_date, v.seq
            """
        ),
        {"c": company_id, "p": year_periods},
    ).all()
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(VOUCHER_HEADER)
    for r in rows:
        writer.writerow(
            [
                csv_guard(r.doc_no or ""),
                r.voucher_date.isoformat(),
                r.period,
                messages.KIND_LABELS.get(r.kind, r.kind),
                messages.STATUS_LABELS.get(r.status, r.status),
                csv_guard(r.summary or ""),
                int(r.total),
                csv_guard(r.reverses or ""),
                csv_guard(r.reversed_by or ""),
                csv_guard(r.reason or ""),
                csv_guard(r.source_doc_no or ""),
            ]
        )
    return buf.getvalue().encode(exports.UTF8)


_ATTACHMENTS = """
WITH v AS (
    SELECT id, source_doc_id FROM acc_voucher
    WHERE company_id = :c AND period = ANY(:p) AND status <> 'draft'
)
SELECT DISTINCT a.id, a.sha256, a.file_name, a.path
FROM acc_attachment_link k
JOIN acc_attachment a ON a.company_id = k.company_id AND a.id = k.attachment_id
WHERE k.company_id = :c AND (
    (k.owner_kind = 'voucher' AND k.owner_id IN (SELECT id FROM v))
    OR (k.owner_kind <> 'voucher'
        AND k.owner_id IN (SELECT source_doc_id FROM v WHERE source_doc_id IS NOT NULL))
)
ORDER BY a.sha256
"""


def _attachments(
    ctx: CommandContext, year_periods: list[str]
) -> tuple[list[tuple[str, Path]], list[dict[str, str]]]:
    """這個年度的傳票（與傳票的業務單據）掛著的原始憑證：（封存包內的路徑, 檔案），以及檔案不見的
    附件（只記檔名與雜湊）。"""
    company_id = ctx.require_workspace().id
    root = _root(ctx)
    rows = ctx.db.execute(text(_ATTACHMENTS), {"c": company_id, "p": year_periods}).all()
    found: list[tuple[str, Path]] = []
    missing: list[dict[str, str]] = []
    for r in rows:
        path = root / r.path
        if path.is_file():
            found.append((f"原始憑證/{r.sha256[:12]}_{_safe(r.file_name)}", path))
        else:
            missing.append({"file_name": r.file_name, "sha256": r.sha256})
    return found, missing


def _documents(ctx: CommandContext, fiscal_year: int) -> list[tuple[str, bytes]]:
    db = ctx.db
    company_id = ctx.require_workspace().id
    start, end = acc_settings.year_range(db, company_id, fiscal_year)
    d_from, d_to = start.isoformat(), end.isoformat()
    first, last = periods.period_of(start), periods.period_of(end)
    adj = periods.adjustment_period(fiscal_year)
    year_periods = closing_year.year_periods(db, company_id, fiscal_year)
    journal = ledger_router.journal(ctx, from_=d_from, to=d_to, fmt=None)
    return [
        ("帳簿/日記簿.pdf", _pdf(ctx, "journal", journal)),
        ("帳簿/總分類帳.pdf", _general_ledger(ctx, d_from, d_to, adj)),
        ("帳簿/明細分類帳.pdf", _subsidiary_ledger(ctx, d_from, d_to)),
        (
            "報表/試算表.pdf",
            _pdf(
                ctx,
                "trial-balance",
                ledger_router.trial_balance(
                    ctx, from_=first, to=last, basis=None, include_adjustments=None, fmt="pdf"
                ),
            ),
        ),
        (
            "報表/損益表.pdf",
            _pdf(
                ctx,
                "income-statement",
                ledger_router.income(
                    ctx,
                    from_=first,
                    to=last,
                    compare_last_year=None,
                    include_adjustments=None,
                    fmt="pdf",
                ),
            ),
        ),
        (
            "報表/資產負債表.pdf",
            _pdf(
                ctx,
                "balance-sheet",
                ledger_router.balance_sheet(ctx, as_of=last, include_adjustments=None, fmt="pdf"),
            ),
        ),
        (
            "報表/權益變動表.pdf",
            _pdf(
                ctx,
                "equity-changes",
                ledger_router.equity(ctx, fiscal_year=str(fiscal_year), fmt="pdf"),
            ),
        ),
        ("傳票/傳票.csv", _vouchers_csv(db, company_id, year_periods)),
        (
            "傳票/傳票明細.csv",
            exports.vouchers_csv(db, company_id, start, end, exports.UTF8)[0],
        ),
    ]


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def build(ctx: CommandContext, fiscal_year: int) -> ArchiveInfo:
    db = ctx.db
    company = ctx.require_workspace()
    company_id = company.id
    documents = _documents(ctx, fiscal_year)
    year_periods = closing_year.year_periods(db, company_id, fiscal_year)
    attachments, missing = _attachments(ctx, year_periods)
    files: list[dict[str, Any]] = [
        {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        for path, data in documents
    ]
    for path, source in attachments:
        digest, size = _sha256_file(source)
        files.append({"path": path, "sha256": digest, "size": size})
    files.sort(key=lambda f: f["path"])
    _role, actor = closing_month.actor(ctx)
    start, end = acc_settings.year_range(db, company_id, fiscal_year)
    manifest: dict[str, Any] = {
        "company": {"name": company.company_name, "tax_id": company.tax_id},
        "fiscal_year": fiscal_year,
        "date_from": start.isoformat(),
        "date_to": end.isoformat(),
        "files": files,
        "generated_at": clock.iso(ctx.now),
        "generated_by": actor,
        "coa_template": acc_settings.get(db, company_id).coa_template,
        "retention": {k: v.isoformat() for k, v in retention(end).items()},
    }
    if missing:
        manifest["missing_attachments"] = missing
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
    target = archive_path(_root(ctx), company_id, fiscal_year)
    tmp = _temp_for(target)
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for path, data in documents:
                zf.writestr(path, data)
            for path, source in attachments:
                zf.write(source, path)
            zf.writestr(MANIFEST, manifest_bytes)
        size = tmp.stat().st_size
    except BaseException:
        _discard(tmp)
        raise
    publish_on_commit(db, tmp, target)
    return ArchiveInfo(path=target, manifest_sha256=manifest_sha, size=size, files=files)


# --- 下載 -------------------------------------------------------------------------------------


def _file_missing() -> Problem:
    return Problem(
        404,
        "file_missing",
        "年度封存包的檔案不見了或與年結紀錄不符；請系統管理員從備份還原，"
        "或重新開啟年度後再年結一次",
    )


def manifest_sha_of(path: Path) -> str | None:
    """封存包內 manifest.json 的 SHA-256；檔案不見或讀不了時 None。"""
    try:
        with zipfile.ZipFile(path) as zf:
            return hashlib.sha256(zf.read(MANIFEST)).hexdigest()
    except (OSError, KeyError, zipfile.BadZipFile):
        return None


def _ready_archive(ctx: CommandContext, fiscal_year: int) -> tuple[Path, str]:
    company_id = ctx.require_workspace().id
    row = closing_year.get(ctx.db, company_id, fiscal_year)
    if row is None or row.status != closing_year.CLOSED or row.manifest_sha256 is None:
        raise Problem(404, "record_missing", "這個年度還沒年結，沒有封存包")
    path = archive_path(_root(ctx), company_id, fiscal_year)
    if manifest_sha_of(path) != row.manifest_sha256:
        raise _file_missing()
    return path, file_name(ctx.db, company_id, fiscal_year)


def _attachment_response(path: Path, name: str) -> FileResponse:
    return FileResponse(path, media_type=ZIP_MEDIA, filename=name)


def download(ctx: CommandContext, fiscal_year: int) -> FileResponse:
    path, name = _ready_archive(ctx, fiscal_year)
    return _attachment_response(path, name)


# --- 匯出全部年度封存包 -----------------------------------------------------------------------


def _export_dir(ctx: CommandContext) -> Path:
    company_id = ctx.require_workspace().id
    account = ctx.account.id if ctx.account is not None else "system"
    return _root(ctx) / EXPORT_DIR / str(company_id) / str(account)


def export_all(ctx: CommandContext) -> str:
    company_id = ctx.require_workspace().id
    closed = [
        fy
        for fy in sorted(closing_year.list_years(ctx.db, company_id))
        if (row := closing_year.get(ctx.db, company_id, fy)) is not None
        and row.status == closing_year.CLOSED
    ]
    if not closed:
        raise Problem(409, "archive_empty", "還沒有年結過的年度，沒有封存包可以匯出")
    sources = [_ready_archive(ctx, fy) for fy in closed]
    export_id = str(uuid.uuid4())
    target = _export_dir(ctx) / f"{export_id}.zip"
    tmp = _temp_for(target)
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_STORED) as zf:
            for path, name in sources:
                zf.write(path, name)
    except BaseException:
        _discard(tmp)
        raise
    publish_on_commit(ctx.db, tmp, target)
    return export_id


def export_file(ctx: CommandContext, export_id: str) -> FileResponse:
    missing = Problem(404, "record_missing", "找不到這個匯出檔，可能已經過期（保留 24 小時）")
    try:
        parsed = uuid.UUID(export_id)
    except ValueError:
        raise missing from None
    path = _export_dir(ctx) / f"{parsed}.zip"
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        raise missing from None
    if age > EXPORT_TTL.total_seconds():
        raise missing
    return _attachment_response(path, "全部年度封存包.zip")


def purge_exports(storage_dir: str, now: datetime) -> int:
    """刪除超過 24 小時的匯出檔，以及封存包與匯出檔資料夾裡超過一天的暫存檔；回傳刪除的檔案數。"""
    root = Path(storage_dir)
    cutoff = now.timestamp() - EXPORT_TTL.total_seconds()
    removed = 0
    candidates = [
        *(root / EXPORT_DIR).glob("*/*/*.zip"),
        *(root / ARCHIVE_DIR).glob(f"*/{TMP_PREFIX}*"),
    ]
    for path in candidates:
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed
