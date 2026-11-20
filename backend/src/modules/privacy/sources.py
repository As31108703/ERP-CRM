"""當事人資料的來源（子專案 6 Task 20，preflight R-44）。

- `parse_key(kind, raw)`：只接受權威的查找鍵，**沒有姓名查找**：
  - `email`：去除空白後 `casefold`；
  - `phone`：只留數字（`core.text.digits_only`），開頭的國碼 `886`（含其後多打的 `0`）換成
    `0`（`+886 912…` 與 `0912…` 是同一支電話），9–10 碼。比對時資料庫的值套用同一條規則
    （`phone_sql`）；這是通用的機械規則，不是對照表；
  - `tax_id`：統一編號（`company.tax_id.validate`）；
  - `member_no`：會員編號（`normalize_code`：NFKC、去頭尾空白、casefold）；
  - `record_id`：紀錄編號，標準寫法的 UUID 或單號（NFKC、去頭尾空白、轉大寫）。
  不合法時 422 `privacy_key_invalid`（訊息不帶輸入的值）。
- 來源由擁有資料的模組以 `register_source(name, fn, ...)` 登記（crm、parties、retail、sales、
  einvoice、channels），本模組不 import 它們。`find_subject` 依 `order` 由小到大呼叫每個來源的
  `fn(db, company_id, key, prior)`，`prior` 是前面來源已找到的命中（例如訂單以命中的客戶找）。
- 每個命中是 `Hit`：`record_class` 是 `crm`（客戶關係資料：停止利用時立即覆寫並封存）、
  `voucher`／`book`（帳務單據：依法保留，只限制顯示並登記保存期滿清除）。
- 匯入暫存（`imp_row`，平台的檔案匯入）是本模組自己的來源：原始儲存格含客戶個資，搬遷種類的列
  會一直保留（T2 m-5）；命中的列與它的原檔一併處理。
"""

import json
import re
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any, Literal
from urllib.parse import quote

from sqlalchemy import text
from sqlmodel import Session

from src.core.problem import Problem
from src.core.text import digits_only
from src.modules.company import tax_id as tax_ids
from src.platform import audit, company_data
from src.platform.context import CommandContext

KeyKind = Literal["email", "phone", "tax_id", "member_no", "record_id"]
RecordClass = Literal["crm", "voucher", "book"]
# 查找鍵的種類與白話名稱（`GET /privacy/options`，畫面照登；沒有姓名）
KEY_KINDS: dict[str, str] = {
    "email": "Email",
    "phone": "手機",
    "tax_id": "統一編號",
    "member_no": "會員編號",
    "record_id": "紀錄編號",
}
RAW_MAX = 200
PHONE_DIGITS = (9, 10)
# 國碼：digits_only 之後開頭的 886（或 8860）換成 0
_COUNTRY_RE = re.compile(r"^8860?", re.ASCII)


def normalize_phone(raw: str) -> str:
    """電話的比對值：只留數字，開頭的國碼 `886` 換成 `0`。"""
    return _COUNTRY_RE.sub("0", digits_only(raw), count=1)


def phone_sql(expr: str) -> str:
    """資料庫端與 `normalize_phone` 相同的正規化（`expr` 是 SQL 運算式）。"""
    return f"regexp_replace(regexp_replace({expr}, '[^0-9]', '', 'g'), '^8860?', '0')"


_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_DOC_NO_RE = re.compile(r"[A-Z0-9][A-Z0-9-]{2,59}", re.ASCII)


@dataclass(frozen=True)
class SubjectKey:
    kind: KeyKind
    value: str


@dataclass(frozen=True)
class Hit:
    source: str
    label: str
    target_table: str
    target_id: str
    display: str
    record_class: RecordClass
    doc_date: date | None

    def out(self) -> dict[str, Any]:
        """`link` 是畫面上「更正（連到原紀錄）」的頁面路徑（來源登記的 `link`，`{id}` 換成目標
        id）；沒有可以修改的頁面時是 None。"""
        data = asdict(self)
        data["doc_date"] = self.doc_date.isoformat() if self.doc_date else None
        src = _SOURCES.get(self.source)
        template = src.link if src is not None else None
        target = quote(self.target_id, safe="")
        data["link"] = template.replace("{id}", target) if template else None
        return data


def key_invalid() -> Problem:
    return Problem(
        422,
        "privacy_key_invalid",
        "查找方式只能是 Email、手機、統一編號、會員編號或紀錄編號，而且格式要正確",
    )


def parse_key(kind: object, raw: object) -> SubjectKey:
    """正規化查找鍵；不合法時 422 `privacy_key_invalid`。"""
    if kind not in KEY_KINDS or not isinstance(raw, str) or not raw.strip() or len(raw) > RAW_MAX:
        raise key_invalid()
    value = unicodedata.normalize("NFKC", raw).strip()
    if kind == "email":
        value = value.casefold()
        if _EMAIL_RE.fullmatch(value) is None:
            raise key_invalid()
    elif kind == "phone":
        value = normalize_phone(value)
        if not PHONE_DIGITS[0] <= len(value) <= PHONE_DIGITS[1]:
            raise key_invalid()
    elif kind == "tax_id":
        try:
            value = tax_ids.validate(value)
        except Problem:
            raise key_invalid() from None
    elif kind == "member_no":
        # 與會員編號的正規化相同（`erp.inventory.codes.normalize_code`）
        value = value.casefold()
    else:
        try:
            value = str(uuid.UUID(value))
        except ValueError:
            value = value.upper()
            if _DOC_NO_RE.fullmatch(value) is None:
                raise key_invalid() from None
    return SubjectKey(kind, value)  # type: ignore[arg-type]


# --- 來源登記 ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class RetainTarget:
    """依法保留的單據中，保存期滿要清除的欄位與 JSON 鍵（`欄位.鍵`）。"""

    table: str
    target_id: str
    columns: tuple[str, ...] = ()
    json_keys: tuple[str, ...] = ()


FindFn = Callable[[Session, uuid.UUID, SubjectKey, list[Hit]], list[Hit]]
# crm 類：立即覆寫個資並封存（經命令管線的 ORM，稽核只記「已變更」）；有改動時回 True
EraseFn = Callable[[CommandContext, Hit], bool]
# 帳務類：保存期滿要清除的位置（可以不只一張表，例如發票與它的註銷重開紀錄）
RetainFn = Callable[[Session, uuid.UUID, Hit], list[RetainTarget]]
# 匯出給當事人的一列（欄位 → 值）；沒有登記時取整列（去掉公司欄位與標為密鑰的欄位）
ExportFn = Callable[[Session, uuid.UUID, Hit], dict[str, Any]]


@dataclass(frozen=True)
class Source:
    name: str
    find: FindFn
    label: str
    record_class: RecordClass
    order: int
    table: str
    id_column: str = "id"
    company_column: str = "company_id"
    erase: EraseFn | None = None
    retain: RetainFn | None = None
    export: ExportFn | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    link: str | None = None


_SOURCES: dict[str, Source] = {}


def register_source(
    name: str,
    fn: FindFn,
    *,
    label: str,
    record_class: RecordClass,
    order: int,
    table: str,
    id_column: str = "id",
    company_column: str = "company_id",
    erase: EraseFn | None = None,
    retain: RetainFn | None = None,
    export: ExportFn | None = None,
    link: str | None = None,
) -> None:
    """登記當事人資料的來源（由擁有資料表的模組在匯入時登記；同名時取代）。

    `crm` 類要有 `erase`；`voucher`／`book` 類以 `retain` 給出保存期滿要清除的欄位（沒有個資
    欄位的單據，例如出貨單，可以不給：只限制顯示）。`link` 是修改這筆資料的畫面路徑
    （`{id}` 換成目標 id，例如 `/erp/sales/orders/{id}`），給「更正」連到原紀錄。"""
    if record_class == "crm" and erase is None:
        raise ValueError(f"來源 {name} 是客戶關係資料，必須提供 erase")
    _SOURCES[name] = Source(
        name,
        fn,
        label,
        record_class,
        order,
        table,
        id_column,
        company_column,
        erase,
        retain,
        export,
        link=link,
    )


def link_templates() -> list[str]:
    """所有來源登記的「更正」頁面路徑樣板（前端測試以 `frontend/tests/fixtures/privacy-links.json`
    確認每個都對得到真的頁面）。"""
    return sorted({s.link for s in _SOURCES.values() if s.link})


def sources() -> list[Source]:
    return sorted(_SOURCES.values(), key=lambda s: (s.order, s.name))


def source(name: str) -> Source:
    return _SOURCES[name]


def find_subject(db: Session, company_id: uuid.UUID, key: SubjectKey) -> list[Hit]:
    """這個人在這家公司的所有資料（依來源的順序；同一個目標只列一次）。"""
    hits: list[Hit] = []
    seen: set[tuple[str, str]] = set()
    for src in sources():
        for hit in src.find(db, company_id, key, list(hits)):
            ident = (hit.target_table, hit.target_id)
            if ident in seen:
                continue
            seen.add(ident)
            hits.append(hit)
    return hits


def ids_of(hits: list[Hit], table: str) -> list[str]:
    """前面來源命中的某張表的 id（給後面的來源以關聯找資料）。"""
    return [h.target_id for h in hits if h.target_table == table]


# --- 通用的列讀取（匯出與顯示） --------------------------------------------------------------


def _quote(name: str) -> str:
    return company_data.quote(name)


def fetch_row(
    db: Session, table: str, id_column: str, company_column: str, company_id: uuid.UUID, target: str
) -> dict[str, Any] | None:
    """以 id 讀一整列（JSON）；限定在這家公司。表名與欄位名來自程式的登記，不是使用者輸入。"""
    sql = text(
        f"SELECT to_jsonb(t) FROM {_quote(table)} t "
        f"WHERE t.{_quote(company_column)} = :c AND t.{_quote(id_column)}::text = :id"
    )
    row = db.execute(sql, {"c": company_id, "id": target}).scalar()
    if row is None:
        return None
    return row if isinstance(row, dict) else json.loads(row)


def export_row(
    db: Session, company_id: uuid.UUID, hit: Hit, secret: dict[str, frozenset[str]]
) -> dict[str, Any] | None:
    """匯出給當事人的一列：來源自己的格式，或整列去掉公司欄位與標為密鑰的欄位。"""
    src = _SOURCES.get(hit.source)
    if src is None:
        return None
    if src.export is not None:
        return src.export(db, company_id, hit)
    row = fetch_row(
        db, hit.target_table, src.id_column, src.company_column, company_id, hit.target_id
    )
    if row is None:
        return None
    hidden = secret.get(hit.target_table, frozenset()) | {src.company_column}
    return {k: v for k, v in row.items() if k not in hidden and not k.endswith("_enc")}


def personal_target(table: str, target_id: str, row: dict[str, Any]) -> RetainTarget:
    """依資料表登記的個資欄位（`audit.personal_columns`）找出這一列要在保存期滿清除的位置：
    有值的文字欄位，以及 JSON 物件欄位裡有值的文字鍵（`欄位.鍵`）。"""
    columns: list[str] = []
    keys: list[str] = []
    for name in sorted(audit.personal_columns(table)):
        value = row.get(name)
        if isinstance(value, str) and value:
            columns.append(name)
        elif isinstance(value, dict):
            keys.extend(f"{name}.{k}" for k, v in value.items() if isinstance(v, str) and v)
    return RetainTarget(table, target_id, tuple(columns), tuple(sorted(keys)))


# --- 匯入暫存（平台的檔案匯入，`imp_row`） -------------------------------------------------------

IMPORT_SOURCE = "imports"
_IMPORT_MATCH = {
    "email": "lower(btrim(v)) = :key",
    "phone": phone_sql("v") + " = :key",
    "tax_id": "btrim(v) = :key",
    "member_no": "lower(btrim(v)) = :key",
}


def _find_imports(
    db: Session, company_id: uuid.UUID, key: SubjectKey, prior: list[Hit]
) -> list[Hit]:
    del prior
    if key.kind == "record_id":
        try:
            ref = uuid.UUID(key.value)
        except ValueError:
            return []
        where = "r.created_ref = :ref"
        params: dict[str, Any] = {"ref": ref}
    else:
        where = (
            "EXISTS (SELECT 1 FROM jsonb_array_elements_text(r.raw) v "
            f"WHERE {_IMPORT_MATCH[key.kind]})"
        )
        params = {"key": key.value}
    rows = db.execute(
        text(
            "SELECT r.batch_id, r.row_no, b.file_name, b.created_at FROM imp_row r "
            "JOIN imp_batch b ON b.id = r.batch_id "
            f"WHERE b.company_id = :c AND jsonb_typeof(r.raw) = 'array' AND {where} "
            "ORDER BY b.created_at, r.row_no LIMIT 500"
        ),
        {"c": company_id, **params},
    ).all()
    return [
        Hit(
            source=IMPORT_SOURCE,
            label="匯入的原始資料",
            target_table="imp_row",
            target_id=f"{r.batch_id}:{r.row_no}",
            display=f"{r.file_name} 第 {r.row_no} 列",
            record_class="crm",
            doc_date=None,
        )
        for r in rows
    ]


def _import_ident(hit: Hit) -> tuple[uuid.UUID, int]:
    batch, row_no = hit.target_id.split(":", 1)
    return uuid.UUID(batch), int(row_no)


def _export_import(db: Session, company_id: uuid.UUID, hit: Hit) -> dict[str, Any] | None:
    batch_id, row_no = _import_ident(hit)
    row = db.execute(
        text(
            "SELECT b.file_name, b.headers, r.raw FROM imp_row r JOIN imp_batch b "
            "ON b.id = r.batch_id WHERE b.company_id = :c AND r.batch_id = :b AND r.row_no = :n"
        ),
        {"c": company_id, "b": batch_id, "n": row_no},
    ).first()
    if row is None:
        return None
    headers = list(row.headers or [])
    cells = list(row.raw or [])
    out: dict[str, Any] = {"檔名": row.file_name, "列": row_no}
    for i, cell in enumerate(cells):
        name = headers[i] if i < len(headers) and headers[i] else f"第 {i + 1} 欄"
        out[str(name)] = cell
    return out


def _erase_import(ctx: CommandContext, hit: Hit) -> bool:
    """原始儲存格與解析後的值改成刪除字樣（空白格不動），原檔一併清除。"""
    from src.modules.privacy.retention import ERASED

    batch_id, row_no = _import_ident(hit)
    company_id = ctx.require_workspace().id
    row = ctx.db.execute(
        text(
            'SELECT r.raw, r."values" AS cell_values FROM imp_row r '
            "JOIN imp_batch b ON b.id = r.batch_id "
            "WHERE b.company_id = :c AND r.batch_id = :b AND r.row_no = :n FOR UPDATE OF r"
        ),
        {"c": company_id, "b": batch_id, "n": row_no},
    ).first()
    if row is None:
        return False
    raw = [ERASED if isinstance(c, str) and c.strip() else c for c in (row.raw or [])]
    values = {
        k: (ERASED if isinstance(v, str) and v.strip() else v)
        for k, v in (row.cell_values or {}).items()
    }
    ctx.db.execute(
        text(
            'UPDATE imp_row SET raw = CAST(:raw AS jsonb), "values" = CAST(:v AS jsonb) '
            "WHERE batch_id = :b AND row_no = :n"
        ),
        {
            "raw": json.dumps(raw, ensure_ascii=False),
            "v": json.dumps(values, ensure_ascii=False, default=str),
            "b": batch_id,
            "n": row_no,
        },
    )
    ctx.db.execute(
        text("UPDATE imp_batch SET file_data = NULL WHERE id = :b AND company_id = :c"),
        {"b": batch_id, "c": company_id},
    )
    return True


register_source(
    IMPORT_SOURCE,
    _find_imports,
    label="匯入的原始資料",
    record_class="crm",
    order=90,
    table="imp_row",
    erase=_erase_import,
    export=_export_import,  # type: ignore[arg-type]
)
