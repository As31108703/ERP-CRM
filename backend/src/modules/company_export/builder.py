"""完整資料匯出包的內容與背景工作（細部設計 §5.5.6，preflight R-24）。

- 資料表 `company_export`（migration 507）：`status` 是 `queued` → `ready`（或 `failed`），72 小時
  後 `expired`（下載時或每日清理時改，並刪掉檔案）。
- 背景工作 `company_export.build`（公司的工作，`dedup_key = export:{公司}:{日期}`）：在共用的
  存放空間 `{storage_dir}/company-exports/{company_id}/{export_id}.zip` 產生 zip（先寫同一個
  資料夾的暫存檔，完成才改名），完成後寄信給申請人（72 小時內下載）。產生失敗或超過大小上限
  （`MAX_BYTES`）時記為 `failed`（`error_code`），工作照常結束、不重試。
- zip 內容：
  - `README.pdf`：匯出時間、內容清單、各檔用途、保存提醒（`RETENTION_NOTICE` 原文）；
  - `data.json`：`{"schema_version": 1, "company": {...}, "tables": {表名: [列]}}`。表由資料庫
    結構推得（`platform.company_data`：有 `company_id`／`workspace_id` 欄位的表與掛在下面的
    明細表），排除 `SKIP_TABLES`；不輸出欄位說明標為密鑰（`[secret]`，`company_data.SECRET_MARK`）
    的欄位。`company.members` 是成員的名稱、email 與角色。以串流寫入 zip，不把整份資料載入記憶體；
  - `audit_log.csv`：這家公司的稽核紀錄；
  - `excel/`：每一種主檔與單據（方案筆數上限登記的集合，含明細表與狀態名稱）、`LEDGERS`
    （庫存異動、應收應付、傳票、電子發票與折讓）各一個 xlsx，以及存貨明細帳（子專案 2 的
    庫存報表；沒有存貨帳的 PDF 產生方式，preflight R-24）；
  - `pdf/`：已年結的年度放子專案 3 的年度封存包，還沒年結的年度放同一個方式產生的帳簿與
    報表 PDF（日記簿、總分類帳、明細分類帳、試算表、損益表、資產負債表、權益變動表）。
  做不出來的部分（例如啟用會計前沒有帳簿、存貨帳超過筆數上限）列在 README 的「未包含」。
- 大小上限：寫入過程中每 `CHECK_EVERY` 列（與複製檔案的每 `COPY_CHUNK × CHECK_EVERY_CHUNKS`）
  檢查一次暫存檔的大小，超過就停止（不會先寫滿共用的存放空間才發現）。xlsx 以 openpyxl 的
  write-only 模式產生、存到系統暫存檔，再分段複製進 zip，不把整個檔案放在記憶體。

日誌只記匯出 id、檔案數與筆數，不記任何資料內容。
"""

import csv
import hashlib
import io
import json
import os
import tempfile
import uuid
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from loguru import logger
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
from sqlalchemy import Column, DateTime, Engine, text
from sqlmodel import Field, Session, SQLModel

from src.config.settings import Settings
from src.core import clock, xlsx_text
from src.modules.auth import service as auth_service
from src.platform import company_data, jobs, limits_counted
from src.platform.company_data import quote
from src.platform.context import CommandContext, WorkspaceRow
from src.platform.fileimport.reader import csv_guard

KIND = "company_export.build"
CLEANUP_KIND = "company_export.cleanup"
EXPORT_DIR = "company-exports"
TTL = timedelta(hours=72)
# 匯出包的大小上限（壓縮後）：超過時不提供下載，請客服協助（例如分年度匯出）
MAX_BYTES = 4 * 1024**3
SCHEMA_VERSION = 1
QUEUED, READY, EXPIRED, FAILED = "queued", "ready", "expired", "failed"

RETENTION_NOTICE = (
    "依商業會計法，會計帳簿與財務報表應保存 10 年、會計憑證應保存 5 年，請妥善保存此檔"
)
# data.json 不放的表（preflight R-24）：匯入暫存列、收據、背景工作、API 金鑰與外部服務金鑰；
# 平台的稽核與刪除紀錄是我們自己的紀錄，不是公司的資料
SKIP_TABLES = frozenset(
    {
        "imp_row",
        "receipt",
        "bg_job",
        "api_key",
        "integration_credential",
        "platform_audit_log",
        "billing_company_record",
        # 個資事故的受影響公司是平台的事故紀錄（Task 21）
        "incident_company",
    }
)
# Excel 另外輸出的帳（主檔與單據之外）：一張表一個名稱，明細表由外鍵推得
LEDGERS = (
    ("inv_move", "庫存異動"),
    ("acc_open_item", "應收應付"),
    ("acc_voucher", "傳票"),
    ("einvoice", "電子發票"),
    ("einvoice_allowance", "電子發票折讓"),
)
# 寫入過程中多久檢查一次大小：每幾列、複製檔案時每幾段
CHECK_EVERY = 1000
COPY_CHUNK = 1024 * 1024
CHECK_EVERY_CHUNKS = 16


class ExportRow(SQLModel, table=True):
    __tablename__ = "company_export"

    id: uuid.UUID = Field(primary_key=True)
    company_id: uuid.UUID
    requested_by: uuid.UUID | None = None
    status: str = QUEUED
    file_path: str | None = None
    sha256: str | None = None
    size_bytes: int | None = None
    row_count: int | None = None
    error_code: str | None = None
    expires_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    finished_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class TooLarge(Exception):
    """匯出包超過 `MAX_BYTES`。"""


def export_path(root: Path, company_id: uuid.UUID, export_id: uuid.UUID) -> Path:
    return root / EXPORT_DIR / str(company_id) / f"{export_id}.zip"


@dataclass
class _Package:
    zf: zipfile.ZipFile
    tmp: Path
    files: list[tuple[str, str]] = field(default_factory=list)  # (路徑, 用途)
    missing: list[str] = field(default_factory=list)
    rows: int = 0

    def check_size(self, pending: int = 0) -> None:
        """檢查暫存檔的大小（壓縮後；`pending` 是接著要寫入的位元組數），超過上限就停止。"""
        if self.zf.fp is not None:
            self.zf.fp.flush()
        if self.tmp.stat().st_size + pending > MAX_BYTES:
            raise TooLarge()

    def counted(self) -> None:
        """寫了一列：每 `CHECK_EVERY` 列檢查一次大小。"""
        self.rows += 1
        if self.rows % CHECK_EVERY == 0:
            self.check_size()

    def add(self, path: str, data: bytes, purpose: str) -> None:
        self.check_size(len(data))
        self.zf.writestr(path, data)
        self.files.append((path, purpose))
        self.check_size()

    def add_file(self, path: str, source: Path, purpose: str) -> None:
        """把磁碟上的檔案分段複製進 zip，複製中途也檢查大小。"""
        self.check_size()
        with source.open("rb") as src, self.zf.open(path, "w", force_zip64=True) as dst:
            for i, chunk in enumerate(iter(lambda: src.read(COPY_CHUNK), b""), start=1):
                dst.write(chunk)
                if i % CHECK_EVERY_CHUNKS == 0:
                    self.check_size()
        self.files.append((path, purpose))
        self.check_size()


# --- 資料值 ---------------------------------------------------------------------------------


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Decimal | uuid.UUID):
        return str(value)
    if isinstance(value, bytes | memoryview):
        return bytes(value).hex()
    raise TypeError(type(value).__name__)


def _columns(schema: company_data.CompanySchema, table: str) -> list[str]:
    """匯出的欄位：不含欄位說明標為密鑰的欄位（`[secret]`）。"""
    info = schema.tables[table]
    return [c for c in info.columns if c not in info.secret]


def _stream(db: Session, sql: str, params: dict[str, Any]) -> Iterator[Any]:
    conn = db.connection().execution_options(stream_results=True, yield_per=1000)
    yield from conn.execute(text(sql), params)


def _select(schema: company_data.CompanySchema, table: str, extra: str = "") -> str:
    cols = ", ".join(f"t.{quote(c)}" for c in _columns(schema, table))
    where = schema.condition(table, alias="t") + extra
    return f"SELECT {cols} FROM {quote(table)} t WHERE {where}"


# --- data.json ------------------------------------------------------------------------------


def _write_json(
    pkg: _Package, db: Session, schema: company_data.CompanySchema, company: dict[str, Any]
) -> None:
    tables = sorted(t for t in schema.tables if t not in SKIP_TABLES)
    with pkg.zf.open("data.json", "w", force_zip64=True) as raw:
        out = io.TextIOWrapper(raw, encoding="utf-8")
        head = {"schema_version": SCHEMA_VERSION, "company": company}
        out.write(json.dumps(head, ensure_ascii=False, default=_json_default)[:-1])
        out.write(', "tables": {')
        for i, table in enumerate(tables):
            out.write(("," if i else "") + json.dumps(table) + ": [")
            for j, row in enumerate(
                _stream(db, _select(schema, table), {"company": company["id"]})
            ):
                record = dict(row._mapping)
                out.write(
                    ("," if j else "")
                    + json.dumps(record, default=_json_default, ensure_ascii=False)
                )
                if (pkg.rows + 1) % CHECK_EVERY == 0:
                    out.flush()
                pkg.counted()
            out.write("]")
        out.write("}}")
        out.flush()
        out.detach()
    pkg.files.append(("data.json", "機器可讀的完整資料（JSON，附 schema 版本號，供日後重新匯入）"))
    pkg.check_size()


# --- audit_log.csv --------------------------------------------------------------------------

AUDIT_HEADER = (
    "時間",
    "身分種類",
    "操作者",
    "動作",
    "目標種類",
    "目標",
    "變動內容",
    "IP",
    "瀏覽器",
)
_AUDIT = (
    "SELECT a.at, a.actor_kind, acc.display_name, a.event, a.target_kind, a.target_id, "
    "a.changes, a.ip, a.user_agent FROM audit_log a "
    "LEFT JOIN account acc ON acc.id = a.account_id "
    "WHERE a.company_id = :company ORDER BY a.at, a.id"
)


def _write_audit(pkg: _Package, db: Session, company_id: uuid.UUID) -> None:
    with pkg.zf.open("audit_log.csv", "w", force_zip64=True) as raw:
        out = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
        writer = csv.writer(out, lineterminator="\r\n")
        writer.writerow(AUDIT_HEADER)
        for i, r in enumerate(_stream(db, _AUDIT, {"company": company_id}), start=1):
            if i % CHECK_EVERY == 0:
                out.flush()
                pkg.check_size()
            writer.writerow(
                [
                    r.at.astimezone(clock.TAIPEI).strftime("%Y-%m-%d %H:%M:%S"),
                    r.actor_kind,
                    csv_guard(r.display_name or ""),
                    r.event,
                    r.target_kind or "",
                    r.target_id or "",
                    csv_guard(json.dumps(r.changes, ensure_ascii=False)) if r.changes else "",
                    r.ip or "",
                    csv_guard(r.user_agent or ""),
                ]
            )
        out.flush()
        out.detach()
    pkg.files.append(("audit_log.csv", "稽核紀錄（誰在什麼時候做了什麼）"))
    pkg.check_size()


# --- excel/ ---------------------------------------------------------------------------------


def _cell_value(value: Any) -> Any:
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, datetime):
        local = value.astimezone(clock.TAIPEI) if value.tzinfo is not None else value
        return local.replace(tzinfo=None)
    if isinstance(value, date):
        return value
    if isinstance(value, bytes | memoryview):
        return "（檔案內容，見 data.json）"
    if isinstance(value, dict | list):
        return json.dumps(value, ensure_ascii=False, default=_json_default)
    return str(value)


def _append(sheet: Any, values: list[Any]) -> None:
    sheet.append(
        [
            xlsx_text.guard(WriteOnlyCell(sheet, value=v)) if xlsx_text.risky(v) else v
            for v in (_cell_value(x) for x in values)
        ]
    )


def _status_labels(table: str) -> dict[str, str] | None:
    from src.modules.erp.common import docs

    try:
        return docs.doc_table(table).status_labels
    except KeyError:
        return None


def _sheet(
    pkg: _Package,
    book: Workbook,
    db: Session,
    schema: company_data.CompanySchema,
    title: str,
    sql: str,
    params: dict[str, Any],
    columns: list[str],
    labels: dict[str, str] | None,
) -> int:
    sheet = book.create_sheet(xlsx_text.sheet_title(title))
    with_label = labels is not None and "status" in columns
    sheet.append(columns + (["狀態名稱"] if with_label else []))
    count = 0
    for row in _stream(db, sql, params):
        values = list(row)
        if with_label:
            assert labels is not None
            status = row._mapping["status"]
            values.append(labels.get(status, status))
        _append(sheet, values)
        count += 1
        if count % CHECK_EVERY == 0:
            pkg.check_size()
    return count


def _workbook(
    pkg: _Package,
    path: str,
    purpose: str,
    db: Session,
    schema: company_data.CompanySchema,
    table: str,
    company_id: uuid.UUID,
    extra: str = "",
    params: dict[str, Any] | None = None,
) -> None:
    """一張表（與以外鍵掛在下面的明細表，各一個工作表）的 xlsx，加進匯出包的 `path`。
    write-only 模式（工作表逐列寫到暫存檔），存成系統暫存檔後再分段複製進 zip。"""
    book = Workbook(write_only=True)
    base = {"company": company_id, **(params or {})}
    _sheet(
        pkg,
        book,
        db,
        schema,
        table,
        _select(schema, table, extra),
        base,
        _columns(schema, table),
        _status_labels(table),
    )
    if not extra:
        children = sorted(
            {
                fk.child
                for fk in schema.foreign_keys
                if fk.parent == table
                and fk.child != table
                and fk.child in schema.tables
                and fk.child not in SKIP_TABLES
            }
        )
        for child in children:
            _sheet(
                pkg,
                book,
                db,
                schema,
                child,
                _select(schema, child),
                {"company": company_id},
                _columns(schema, child),
                None,
            )
    fd, name = tempfile.mkstemp(prefix="erpcrm-export-", suffix=".xlsx")
    os.close(fd)
    tmp = Path(name)
    try:
        book.save(tmp)
        pkg.check_size(tmp.stat().st_size)
        pkg.add_file(path, tmp, purpose)
    finally:
        tmp.unlink(missing_ok=True)


def _safe_name(label: str) -> str:
    return xlsx_text.sheet_title(label, "資料").replace(" ", "_")


def _write_excel(pkg: _Package, ctx: CommandContext, schema: company_data.CompanySchema) -> None:
    db = ctx.db
    company_id = ctx.require_workspace().id
    done: set[str] = set()
    for counted in limits_counted.counted_collections():
        table, _, collection = counted.name.partition(".")
        if table not in schema.tables or table in SKIP_TABLES:
            continue
        extra = " AND t.collection = :collection" if collection else ""
        params = {"collection": collection} if collection else None
        _workbook(
            pkg,
            f"excel/{_safe_name(counted.label)}.xlsx",
            f"{counted.label}（含明細與狀態）",
            db,
            schema,
            table,
            company_id,
            extra,
            params,
        )
        done.add(table)
    for table, label in LEDGERS:
        if table not in schema.tables or table in done:
            continue
        _workbook(pkg, f"excel/{_safe_name(label)}.xlsx", label, db, schema, table, company_id)
    _inventory_ledger(pkg, ctx)


def _inventory_ledger(pkg: _Package, ctx: CommandContext) -> None:
    """存貨明細帳（子專案 2 的庫存報表，preflight R-24：沒有 PDF 的產生方式，放 Excel）。"""
    from src.core.problem import Problem
    from src.modules.erp.costing import reports

    try:
        data = reports.ledger(
            ctx, item_id=None, warehouse_id=None, item_type=None, start=None, end=None
        )
    except Problem as exc:
        pkg.missing.append(f"存貨明細帳（{exc.message}；完整異動在「庫存異動.xlsx」）")
        return
    except Exception as exc:
        logger.warning("匯出包的存貨明細帳產生失敗：{}", type(exc).__name__)
        pkg.missing.append("存貨明細帳（產生失敗；完整異動在「庫存異動.xlsx」）")
        return
    pkg.add("excel/存貨明細帳.xlsx", reports.ledger_xlsx(data, with_cost=True), "存貨明細帳")


# --- pdf/ -----------------------------------------------------------------------------------


def _write_books(pkg: _Package, ctx: CommandContext) -> None:
    """法定帳簿與每年度財務報表：已年結的年度放年度封存包，其他年度產生帳簿與報表。"""
    from src.modules.erp.accounting import settings as acc_settings
    from src.modules.erp.accounting.archive import package
    from src.modules.erp.accounting.closing import year as closing_year

    db = ctx.db
    company_id = ctx.require_workspace().id
    if db.get(acc_settings.AccSettingRow, company_id) is None:
        pkg.missing.append("帳簿與財務報表（這家公司沒有啟用會計）")
        return
    root = Path(ctx.settings.app.storage_dir)
    for fy in sorted(closing_year.list_years(db, company_id)):
        row = closing_year.get(db, company_id, fy)
        if row is not None and row.status == closing_year.CLOSED and row.manifest_sha256:
            if package.archive_ok(root, company_id, fy, row.manifest_sha256):
                path = package.archive_path(root, company_id, fy)
                name = f"pdf/{fy}_年度封存包.zip"
                pkg.add_file(name, path, f"{fy} 年度封存包（已年結：帳簿、報表、傳票與原始憑證）")
                continue
            pkg.missing.append(f"{fy} 年度封存包（檔案不見了，請重新產生封存包）")
            continue
        try:
            documents = package.year_documents(ctx, fy)
        except Exception as exc:
            logger.warning("匯出包的 {} 年度帳簿產生失敗：{}", fy, type(exc).__name__)
            pkg.missing.append(f"{fy} 年度的帳簿與報表（產生失敗）")
            continue
        for path, data in documents:
            pkg.add(f"pdf/{fy}/{path}", data, f"{fy} 年度{Path(path).stem}（尚未年結）")


# --- README.pdf -----------------------------------------------------------------------------


def _readme(pkg: _Package, settings: Settings, company: WorkspaceRow, now: datetime) -> bytes:
    from src.modules.erp.accounting.ledger import pdf

    font = pdf.font_name(settings.app.pdf_font)
    title = ParagraphStyle("title", fontName=font, fontSize=16, leading=22, wordWrap="CJK")
    head = ParagraphStyle("head", fontName=font, fontSize=12, leading=18, wordWrap="CJK")
    body = ParagraphStyle("body", fontName=font, fontSize=9, leading=13, wordWrap="CJK")

    def p(value: str, style: ParagraphStyle = body) -> Paragraph:
        escaped = value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return Paragraph(escaped, style)

    at = now.astimezone(clock.TAIPEI).strftime("%Y-%m-%d %H:%M")
    story: list[Any] = [
        p("完整資料匯出包", title),
        p(f"公司：{company.company_name}（統一編號 {company.tax_id or ''}）"),
        p(f"匯出時間：{at}（台北時間）"),
        Spacer(1, 4 * mm),
        p(RETENTION_NOTICE, head),
        Spacer(1, 4 * mm),
        p("內容清單與各檔用途", head),
        p("README.pdf：這份說明"),
    ]
    story += [p(f"{path}：{purpose}") for path, purpose in pkg.files]
    if pkg.missing:
        story += [Spacer(1, 4 * mm), p("未包含", head)] + [p(m) for m in pkg.missing]
    story += [
        Spacer(1, 4 * mm),
        p(
            "data.json 是機器可讀的完整資料：tables 的每一張表是一個陣列，每一列是一個物件，"
            "欄位名稱與系統內部相同；密碼、金鑰與加密欄位不包含在內。"
        ),
    ]
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=15 * mm
    )
    doc.build(story)
    return buf.getvalue()


# --- 產生 -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Built:
    path: Path
    sha256: str
    size: int
    rows: int


_MEMBERS = text(
    "SELECT m.account_id, a.display_name, a.email, m.status, m.joined_at, m.removed_at, "
    "  ARRAY(SELECT r.role FROM membership_role r "
    "        WHERE r.company_id = m.company_id AND r.account_id = m.account_id "
    "        ORDER BY r.role)::text[] AS roles "
    "FROM membership m JOIN account a ON a.id = m.account_id "
    "WHERE m.company_id = :company ORDER BY m.joined_at, m.account_id"
)


def _members(db: Session, company_id: uuid.UUID) -> list[dict[str, Any]]:
    """成員的名稱、email 與角色（`membership` 只存帳號 id，帳號不屬於公司，m-8）。"""
    return [dict(r._mapping) for r in db.execute(_MEMBERS, {"company": company_id})]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build(
    engine: Engine,
    settings: Settings,
    company_id: uuid.UUID,
    export_id: uuid.UUID,
    now: datetime,
) -> Built:
    """產生匯出包（同一個快照讀取全部資料），回傳正式檔的路徑與雜湊。"""
    target = export_path(Path(settings.app.storage_dir), company_id, export_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".build-", suffix=".zip")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        with Session(engine) as db:
            db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            company = db.get(WorkspaceRow, company_id)
            if company is None:
                raise RuntimeError("公司不存在")
            ctx = CommandContext(
                db=db,
                session_row=None,
                workspace=company,
                now=now,
                settings=settings,
                mode="production",
                actor_kind="system",
                # 申請的人是老闆（`company:export`），成本欄位照樣匯出
                roles=frozenset({"owner"}),
            )
            schema = company_data.discover(db)
            info = {
                "id": company.id,
                "name": company.company_name,
                "tax_id": company.tax_id,
                "created_at": company.created_at,
                "modules": list(company.modules),
                "exported_at": now,
                "members": _members(db, company_id),
            }
            with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                pkg = _Package(zf, tmp)
                _write_json(pkg, db, schema, info)
                _write_audit(pkg, db, company_id)
                _write_excel(pkg, ctx, schema)
                _write_books(pkg, ctx)
                zf.writestr("README.pdf", _readme(pkg, settings, company, now))
            db.rollback()
        if tmp.stat().st_size > MAX_BYTES:
            raise TooLarge()
        sha = _sha256(tmp)
        size = tmp.stat().st_size
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    logger.info("完整資料匯出包 {} 完成：{} 個檔案、{} 筆", export_id, len(pkg.files) + 1, pkg.rows)
    return Built(target, sha, size, pkg.rows)


# --- 背景工作 -------------------------------------------------------------------------------

READY_SUBJECT = "【星軌 ERP】完整資料匯出包已完成"


def _ready_mail(settings: Settings, company: WorkspaceRow, expires_at: datetime) -> str:
    until = expires_at.astimezone(clock.TAIPEI).strftime("%Y-%m-%d %H:%M")
    origin = auth_service.public_origin(settings) or ""
    return (
        f"{auth_service.MAIL_GREETING}\n\n「{company.company_name}」的完整資料匯出包已經準備好。\n"
        f"請在 {until}（台北時間）前登入星軌 ERP，到「方案與帳單」下載；"
        "下載連結 72 小時內有效，只有老闆可以下載。\n"
        f"{origin}/\n\n{RETENTION_NOTICE}。\n"
    )


def _mark(engine: Engine, export_id: uuid.UUID, **fields: Any) -> None:
    with Session(engine) as db:
        row = db.get(ExportRow, export_id, with_for_update=True)
        if row is None:
            return
        for key, value in fields.items():
            setattr(row, key, value)
        db.add(row)
        db.commit()


def handle(job: jobs.JobContext) -> None:
    export_id = uuid.UUID(str(job.job.payload["export_id"]))
    with Session(job.engine) as db:
        row = db.get(ExportRow, export_id)
        if row is None or row.status != QUEUED:
            return
        company = db.get(WorkspaceRow, row.company_id)
        email = None
        if row.requested_by is not None:
            email = db.execute(
                text("SELECT email FROM account WHERE id = :a AND disabled_at IS NULL"),
                {"a": row.requested_by},
            ).scalar()
    if company is None or company.archived_at is not None:
        _mark(
            job.engine, export_id, status=FAILED, error_code="company_missing", finished_at=job.now
        )
        return
    try:
        built = build(job.engine, job.settings, row.company_id, export_id, job.now)
    except TooLarge:
        _mark(
            job.engine,
            export_id,
            status=FAILED,
            error_code="export_too_large",
            finished_at=clock.utcnow(),
        )
        return
    except Exception as exc:
        logger.warning("完整資料匯出包 {} 產生失敗：{}", export_id, type(exc).__name__)
        _mark(
            job.engine,
            export_id,
            status=FAILED,
            error_code="export_failed",
            finished_at=clock.utcnow(),
        )
        return
    finished = clock.utcnow()
    expires_at = finished + TTL
    _mark(
        job.engine,
        export_id,
        status=READY,
        file_path=str(built.path.relative_to(Path(job.settings.app.storage_dir))),
        sha256=built.sha256,
        size_bytes=built.size,
        row_count=built.rows,
        expires_at=expires_at,
        finished_at=finished,
    )
    if email:
        auth_service.deliver(
            job.settings, email, READY_SUBJECT, _ready_mail(job.settings, company, expires_at)
        )


def expire(
    engine: Engine, settings: Settings, now: datetime, *, export_id: uuid.UUID | None = None
) -> int:
    """過期的匯出包改為 `expired` 並刪除檔案，回傳筆數；`export_id` 時只處理那一筆（下載時，
    m-8：請求裡不處理別的匯出包）。"""
    root = Path(settings.app.storage_dir)
    only = " AND id = :id" if export_id is not None else ""
    with Session(engine) as db:
        rows = list(
            db.execute(
                text(
                    "SELECT id FROM company_export WHERE status = 'ready' AND expires_at <= :now"
                    f"{only} FOR UPDATE SKIP LOCKED"
                ),
                {"now": now, "id": export_id},
            ).scalars()
        )
        for export_id in rows:
            row = db.get(ExportRow, export_id)
            assert row is not None
            remove_file(root, row)
            row.status = EXPIRED
            db.add(row)
        db.commit()
    return len(rows)


def remove_file(root: Path, row: ExportRow) -> None:
    if row.file_path:
        try:
            (root / row.file_path).unlink(missing_ok=True)
        except OSError:
            logger.warning("刪不掉過期的匯出包 {}", row.id)


def cleanup(job: jobs.JobContext) -> None:
    expire(job.engine, job.settings, job.now)


jobs.register_kind(KIND, handle, max_attempts=3)
jobs.register_kind(CLEANUP_KIND, cleanup)
jobs.schedule(CLEANUP_KIND, daily_at=time(3, 40))
