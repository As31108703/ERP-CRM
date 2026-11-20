"""匯入的兩段式流程（細部設計 §5.18 第 4 項）：上傳 → 預檢（只讀不寫業務資料，結果存
`imp_batch`／`imp_row`）→ 使用者確認 → 寫入（寫入前重跑預檢）。

批次狀態：`needs_mapping`（還有必填欄位沒有對應的欄）→ `checked` → `committed`。
上傳、設定欄位、略過、重新檢查與確認都是命令（經過命令管線：冪等收據、稽核紀錄）。

欄位辨識只有四步，沒有任何相似度猜測：
1. 範本的隱藏頁：XLSX 有 `_fields` 工作表時，它的第一列就是各欄的欄位鍵；
2. 公司已存的匯入格式 `imp_format(company_id, kind, header_hash)`（使用者上次在畫面上的設定；
   同時帶回表頭列號與列舉欄位的值設定），補上前一步沒有的欄位；
3. 前兩步都沒有涵蓋的欄位：正規化後的表頭**完全等於**欄位鍵或欄位名稱就補上
   （所以部分設定的格式不會卡住、種類之後新增的欄位也辨識得到）；
4. 使用者在畫面上點選（`apply_mapping`，存成匯入格式；這一步以使用者送出的設定為準）。

讀檔、解碼、找表頭、列數檢查與 sha256 在取得公司列鎖之前完成（`prepare_upload`、
`prepare_table`，由 router 以管線的 `before_lock` 呼叫）；鎖內只套用匯入格式、預檢並寫入。

列舉欄位的值：正規化後完全等於列舉值本身就採用，否則查這批（與匯入格式）的值設定，
都沒有時這一列 error `enum_unmapped`。

未確認的批次保留 `RETENTION`（7 天），過期後視同不存在，由 `purge_expired` 清除
（排程由 Task 7 登記）。確認匯入後清除原檔（`file_data`），批次與列保留。

子專案 6 的擴充：
- 上傳的檔案是範本（`Table.template_id`）而種類的 `template_id_prefix` 不是它的前綴時 422
  `template_kind_mismatch`（說出它是哪一種範本）。
- 合計列：資料列最後連續幾列 `k.total_row(row)` 為真者，先於必填檢查標為 warning
  `total_row_skipped` 並預先略過（使用者可以取消略過；之後重新檢查不會再自動略過）。
- `update_params`：修改上傳參數（`k.params` 重新檢查）並重跑預檢（`params_editable` 的種類）。
- `allow_partial=False` 的種類不能略過 error 列，也不能帶著 error 列確認。
- 背景種類（`k.background`）：確認時同樣重跑預檢與檢查，通過後批次 `committing`、排入
  背景工作 `fileimport.commit`（命令結果是批次 id）。工作以系統身分（代表確認的人）執行
  `import.{kind}.commit`：重跑預檢（不同時 409 `batch_changed`）、確認的人仍有 `k.permission`
  （否則 403 `permission_denied`）、呼叫 `k.commit`，成功時同一個交易標為 `committed`；
  任何 Problem 或 `RowCommitError` 都整批回滾，另開交易標為 `failed` 並記下
  `commit_error = {code, message, row_no, params}`，工作記為完成（不重試）；429 `rate_limit`
  照工作的重試規則。`failed` 的批次重新檢查後回到 `checked`，可以再確認。原檔在寫入成功時才清除。
- 背景寫入整段在 `pipeline.run_system` 的單一交易內，期間一直持有公司列鎖：同一家公司的其他
  寫入命令都要等它寫完（專案沒有設定 lock_timeout／statement_timeout 的慣例，這裡也不設）。
  種類的 `commit` 要讓每一列的工作量小（批次查詢、整批寫入），不要每列各做多次查詢。
- 工作程序在最後一次執行中當掉（租期逾時且次數用完，工作被標成 `dead`，handler 沒機會標 failed）
  時，批次會停在 `committing`：`committing` 而這個批次已經沒有還會執行的工作（`_LIVE_JOB`）時，
  `recheck` 視同 `failed` 照常重新檢查；週期工作 `fileimport.commit_sweep`（每 10 分鐘）也把
  這種批次標成 `failed`（`import_commit_aborted`），並放掉舊工作的 dedup_key。
- `committing` 的批次已經確認，不隨 7 天過期，也不被 `purge_expired` 刪除（`failed` 照舊會過期）。
"""

import base64
import binascii
import csv
import hashlib
import io
import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from loguru import logger
from sqlalchemy import delete, insert, update
from sqlalchemy import text as sql_text
from sqlmodel import Session, col, select

from src.core import clock, xlsx_text
from src.core.problem import Problem, ensure
from src.modules.auth.entity import AccountRow
from src.platform import audit, jobs, permissions
from src.platform.context import CommandContext
from src.platform.fileimport import reader
from src.platform.fileimport.entity import ImpBatchRow, ImpFormatRow, ImpRowRow
from src.platform.fileimport.header import (
    HEADER_SCAN_ROWS,
    find_header_row,
    header_hash,
    normalize_header,
)
from src.platform.fileimport.kinds import (
    COMMIT_VERB,
    FRAMEWORK_MESSAGES,
    LEVELS,
    TARGET_KIND,
    CommitResult,
    ImportKind,
    NormalizedRow,
    RowCommitError,
    action,
    get_kind,
    message,
    retained_kinds,
    template_owner,
)
from src.platform.fileimport.values import parse_date, parse_number

RETENTION = timedelta(days=7)
PREVIEW_ROWS = 5
FILE_NAME_MAX = 255
PROBLEM_COLUMN = "問題說明"
# 問題格子的底色（淺紅）
PROBLEM_FILL = "FFC7CE"
_MAX_BASE64 = (reader.MAX_FILE_BYTES + 2) // 3 * 4

NEEDS_MAPPING = "needs_mapping"
CHECKED = "checked"
COMMITTING = "committing"
COMMITTED = "committed"
FAILED = "failed"
# 批次狀態的白話名稱（後端定義；畫面照登，例如搬遷精靈的批次清單）
STATUS_LABELS: dict[str, str] = {
    NEEDS_MAPPING: "還要設定欄位",
    CHECKED: "已檢查，還沒確認",
    COMMITTING: "匯入中",
    COMMITTED: "已匯入",
    FAILED: "寫入失敗，沒有寫入任何資料",
}
TOTAL_ROW = "total_row_skipped"
# 背景寫入的工作種類與次數上限（只有 429 rate_limit 與非預期的錯誤會重試）
COMMIT_JOB = "fileimport.commit"
COMMIT_ATTEMPTS = 3
# 停在 committing、又沒有工作會再執行的批次：週期清理（與 channels.import_sweep 相同的做法）
SWEEP_JOB = "fileimport.commit_sweep"
SWEEP_EVERY = timedelta(minutes=10)
# 確認後至少等一個租期才清理（確認與排入工作在同一個交易，這只是保險）
SWEEP_AFTER = jobs.LEASE
ABORTED = "import_commit_aborted"
ABORTED_MESSAGE = "背景寫入中斷了（工作程序沒有完成這批資料），請重新檢查後再確認一次"


def _payload_invalid(message: str = "參數不符") -> Problem:
    return Problem(422, "payload_invalid", message)


def batch_missing() -> Problem:
    return Problem(404, "import_batch_missing", "找不到這批匯入資料，可能已超過 7 天被清除")


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, date | datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    return value


# --- 欄位辨識 --------------------------------------------------------------------------


def _saved_format(
    db: Session, company_id: uuid.UUID, k: ImportKind, rows: list[list[str]]
) -> ImpFormatRow | None:
    """公司已存、且這份檔案在它記下的表頭列上表頭相同的匯入格式（最近設定的優先）。"""
    formats = db.exec(
        select(ImpFormatRow)
        .where(ImpFormatRow.company_id == company_id, ImpFormatRow.kind == k.kind)
        .order_by(col(ImpFormatRow.updated_at).desc())
    ).all()
    for fmt in formats:
        if fmt.header_row < len(rows) and header_hash(rows[fmt.header_row]) == fmt.header_hash:
            return fmt
    return None


def _clean_mapping(k: ImportKind, mapping: dict[str, Any], width: int) -> dict[str, int]:
    """只留下種類有宣告的欄位、在表頭範圍內、而且沒有重複使用的欄。"""
    out: dict[str, int] = {}
    for f in k.fields:
        index = mapping.get(f.key)
        if isinstance(index, int) and 0 <= index < width and index not in out.values():
            out[f.key] = index
    return out


def _exact_mapping(k: ImportKind, headers: list[str], labels: dict[str, str]) -> dict[str, int]:
    normalized = [normalize_header(h) for h in headers]
    out: dict[str, int] = {}
    for f in k.fields:
        names = {normalize_header(f.key), normalize_header(labels[f.key])}
        for index, h in enumerate(normalized):
            if h and h in names and index not in out.values():
                out[f.key] = index
                break
    return out


@dataclass
class _Detected:
    header_row: int
    mapping: dict[str, int]
    enum_values: dict[str, dict[str, str]]


def _width(rows: list[list[str]]) -> int:
    return max((len(r) for r in rows), default=0)


def _layer(k: ImportKind, mapping: dict[str, int], extra: dict[str, int], width: int) -> None:
    """把 `extra` 中還沒對應、欄也還沒被用掉的欄位補進 `mapping`。"""
    for key, index in _clean_mapping(k, extra, width).items():
        if key not in mapping and index not in mapping.values():
            mapping[key] = index


def _detect(
    db: Session,
    company_id: uuid.UUID,
    k: ImportKind,
    table: reader.Table,
    params: dict[str, Any],
) -> _Detected:
    rows = table.rows
    fmt = _saved_format(db, company_id, k, rows)
    header_row = fmt.header_row if fmt is not None else find_header_row(rows)
    width = _width(rows)
    mapping: dict[str, int] = {}
    if table.field_keys is not None:
        # 同一個欄位鍵出現兩次時取第一欄
        _layer(
            k, mapping, {key: i for i, key in reversed(list(enumerate(table.field_keys)))}, width
        )
    if fmt is not None:
        _layer(k, mapping, fmt.mapping, width)
    header = rows[header_row] if header_row < len(rows) else []
    _layer(k, mapping, _exact_mapping(k, header, k.labels(params)), width)
    mapping = {f.key: mapping[f.key] for f in k.fields if f.key in mapping}
    enum_values = _clean_enum_values(k, fmt.enum_values) if fmt is not None else {}
    return _Detected(header_row, mapping, enum_values)


def _clean_enum_values(k: ImportKind, raw: dict[str, Any]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for f in k.fields:
        values = raw.get(f.key)
        if f.type != "enum" or not isinstance(values, dict):
            continue
        kept = {
            normalize_header(str(src)): dst
            for src, dst in values.items()
            if isinstance(dst, str) and dst in f.enum_values and normalize_header(str(src))
        }
        if kept:
            out[f.key] = kept
    return out


def unmapped_required(k: ImportKind, mapping: dict[str, int]) -> list[str]:
    return [f.key for f in k.fields if f.required and f.key not in mapping]


# --- 預檢 ------------------------------------------------------------------------------


@dataclass(frozen=True)
class DataRow:
    # 檔案中的列號（從 1 起算）、儲存格、XLSX 數字儲存格的欄序
    row_no: int
    raw: list[str]
    numeric: tuple[int, ...] = ()


@dataclass
class _Evaluated:
    row_no: int
    raw: list[str]
    numeric: tuple[int, ...]
    values: dict[str, Any]
    level: str | None
    code: str | None
    params: dict[str, Any]

    def key(self) -> tuple[int, str | None, str | None, Any]:
        return (self.row_no, self.level, self.code, self.params)


def _data_rows(table: reader.Table, header_row: int) -> list[DataRow]:
    """表頭列之後的非空白列。"""
    return [
        DataRow(i + 1, r, table.numeric_cols(i))
        for i, r in enumerate(table.rows)
        if i > header_row and any(c for c in r)
    ]


def _normalize_row(
    k: ImportKind,
    mapping: dict[str, int],
    enum_values: dict[str, dict[str, str]],
    raw: list[str],
    numeric: tuple[int, ...] = (),
    labels: dict[str, str] | None = None,
) -> tuple[dict[str, Any], tuple[str, dict[str, Any]] | None]:
    """一列的型別化值與框架找到的第一個問題（代碼, 參數）。"""
    values: dict[str, Any] = {}
    problem: tuple[str, dict[str, Any]] | None = None
    names = labels or {}
    for f in k.fields:
        index = mapping.get(f.key)
        text = raw[index].strip() if index is not None and index < len(raw) else ""
        label = names.get(f.key, f.label)
        params = {"field": f.key, "field_label": label, "column": index, "value": text}
        value: Any = None
        code: str | None = None
        if text == "":
            code = "required_missing" if f.required else None
        elif f.type == "number":
            value = parse_number(text)
            code = "number_invalid" if value is None else None
        elif f.type == "date":
            # Excel 日期序號只認 XLSX 的數字儲存格
            value = parse_date(text, serial=index in numeric)
            code = "date_invalid" if value is None else None
        elif f.type == "enum":
            norm = normalize_header(text)
            # 列舉值本身或它唯一宣告的名稱（機械規則：一個值一個名稱，不是別名表）
            labels_of = f.enum_labels or f.enum_values
            value = next(
                (
                    v
                    for v, name in zip(f.enum_values, labels_of, strict=True)
                    if norm in (normalize_header(v), normalize_header(name))
                ),
                None,
            )
            value = value or enum_values.get(f.key, {}).get(norm)
            code = "enum_unmapped" if value is None else None
        else:
            value = text
        values[f.key] = value
        if code is not None and problem is None:
            problem = (code, params)
    return values, problem


def _total_rows(k: ImportKind, normalized: list[tuple[DataRow, dict[str, Any], Any]]) -> set[int]:
    """資料列最後連續幾列 `k.total_row` 為真的列號（種類沒有宣告時為空）。"""
    if k.total_row is None:
        return set()
    out: set[int] = set()
    for d, values, _problem in reversed(normalized):
        if not k.total_row(NormalizedRow(d.row_no, values, d.raw)):
            break
        out.add(d.row_no)
    return out


def _evaluate(
    ctx: CommandContext, k: ImportKind, batch: ImpBatchRow, data: list[DataRow]
) -> list[_Evaluated]:
    out: list[_Evaluated] = []
    clean: list[NormalizedRow] = []
    labels = k.labels(batch.params)
    normalized = [
        (d, *_normalize_row(k, batch.mapping, batch.enum_values, d.raw, d.numeric, labels))
        for d in data
    ]
    totals = _total_rows(k, normalized)
    for d, values, problem in normalized:
        if d.row_no in totals:
            out.append(_Evaluated(d.row_no, d.raw, d.numeric, values, "warning", TOTAL_ROW, {}))
        elif problem is None:
            clean.append(NormalizedRow(d.row_no, values, d.raw))
            out.append(_Evaluated(d.row_no, d.raw, d.numeric, values, "ok", None, {}))
        else:
            out.append(
                _Evaluated(d.row_no, d.raw, d.numeric, values, "error", problem[0], problem[1])
            )
    by_row = {e.row_no: e for e in out}
    clean_rows = {r.row_no for r in clean}
    for result in k.precheck(ctx, batch, clean) if clean else []:
        if result.row_no not in clean_rows or result.level not in LEVELS:
            raise RuntimeError(f"匯入種類 {k.kind} 的預檢回傳了不合法的結果")
        target = by_row[result.row_no]
        target.level, target.code = result.level, result.code
        target.params = _jsonable(dict(result.params))
    for e in out:
        e.values = _jsonable(e.values)
        e.params = _jsonable(e.params)
    return out


def _stored_rows(db: Session, batch_id: uuid.UUID) -> list[ImpRowRow]:
    return list(
        db.exec(
            select(ImpRowRow).where(ImpRowRow.batch_id == batch_id).order_by(col(ImpRowRow.row_no))
        ).all()
    )


def _write_rows(
    db: Session, batch: ImpBatchRow, evaluated: Iterable[_Evaluated], skipped: set[int]
) -> None:
    """以這次的結果取代批次的所有列（保留仍存在的列的略過設定）。"""
    db.execute(delete(ImpRowRow).where(col(ImpRowRow.batch_id) == batch.id))
    records = [
        {
            "batch_id": batch.id,
            "row_no": e.row_no,
            "raw": e.raw,
            "numeric_cols": list(e.numeric),
            "values": e.values,
            "level": e.level,
            "code": e.code,
            "params": e.params,
            "skipped": e.row_no in skipped,
        }
        for e in evaluated
    ]
    if records:
        db.execute(insert(ImpRowRow), records)


def _run(
    ctx: CommandContext,
    k: ImportKind,
    batch: ImpBatchRow,
    data: list[DataRow],
    stored: list[ImpRowRow] | None = None,
) -> None:
    """依目前的對應重跑預檢並存下結果；還有必填欄位沒有對應時不跑預檢（等級為空）。
    `stored` 是這批原本的列：保留仍存在的列的略過設定；新出現的合計列自動略過（原本就是
    合計列、使用者取消了略過的不再略過）。"""
    before = stored or []
    skipped = {r.row_no for r in before if r.skipped}
    known_total = {r.row_no for r in before if r.code == TOTAL_ROW}
    if unmapped_required(k, batch.mapping):
        batch.status = NEEDS_MAPPING
        evaluated = _unchecked(data)
    else:
        batch.status = CHECKED
        evaluated = _evaluate(ctx, k, batch, data)
    skipped |= {e.row_no for e in evaluated if e.code == TOTAL_ROW} - known_total
    batch.commit_error = None
    batch.updated_at = ctx.now
    ctx.db.add(batch)
    ctx.db.flush()
    _write_rows(ctx.db, batch, evaluated, skipped)


def _unchecked(data: list[DataRow]) -> list[_Evaluated]:
    return [_Evaluated(d.row_no, d.raw, d.numeric, {}, None, None, {}) for d in data]


def _stored_data(rows: list[ImpRowRow]) -> list[DataRow]:
    return [DataRow(r.row_no, list(r.raw), tuple(r.numeric_cols)) for r in rows]


def _summary(levels: Iterable[tuple[str | None, bool]]) -> dict[str, int]:
    """沒有略過的列的等級統計。"""
    out = dict.fromkeys(LEVELS, 0)
    for level, skipped in levels:
        if level is not None and not skipped:
            out[level] += 1
    return out


# --- 命令 ------------------------------------------------------------------------------


def _expired(batch: ImpBatchRow, now: datetime) -> bool:
    """未確認、上傳超過 7 天。已確認（committed、committing）的批次不過期。"""
    return batch.status not in (COMMITTED, COMMITTING) and batch.created_at + RETENTION <= now


def owned_batch(ctx: CommandContext, k: ImportKind, batch_id: uuid.UUID) -> ImpBatchRow:
    """目前公司這個種類、還沒過期的批次；否則 404 import_batch_missing。"""
    company = ctx.require_workspace()
    batch = ctx.db.get(ImpBatchRow, batch_id, populate_existing=True)
    if batch is None or batch.company_id != company.id or batch.kind != k.kind:
        raise batch_missing()
    if _expired(batch, ctx.now):
        raise batch_missing()
    return batch


def _require_open(batch: ImpBatchRow) -> None:
    if batch.status == COMMITTED:
        raise Problem(409, "import_committed", "這批資料已經匯入，不能再修改或重複匯入")
    if batch.status == COMMITTING:
        raise Problem(409, "import_committing", "這批資料正在背景寫入，請等寫入完成或失敗後再操作")


def _template_mismatch(k: ImportKind, template_id: str | None) -> None:
    """檔案是範本而不是這個種類的範本時 422 `template_kind_mismatch`；名稱取自前綴相符的
    種類（`get_kind(...).label`），找不到時只說不是這一步的範本。"""
    if template_id is None:
        return
    if k.template_id_prefix is not None and template_id.startswith(k.template_id_prefix):
        return
    owner = template_owner(template_id)
    sentence = (
        f"這是「{owner.label}」的範本，請到對應的步驟上傳"
        if owner is not None
        else "這不是這一步的範本"
    )
    raise Problem(422, "template_kind_mismatch", sentence)


def clean_file_name(value: Any) -> str:
    """上傳的檔名：去掉路徑，空白、超過 255 字或含控制字元 422。"""
    if not isinstance(value, str):
        raise _payload_invalid()
    name = re.split(r"[\\/]", value)[-1].strip()
    if not name or len(name) > FILE_NAME_MAX or any(ord(c) < 32 for c in name):
        raise _payload_invalid("檔名不符")
    return name


def decode_content(value: Any) -> bytes:
    """base64 內容解碼；超過 20 MB 413 `file_too_large`，格式不符 422。"""
    if not isinstance(value, str):
        raise _payload_invalid()
    if len(value) > _MAX_BASE64:
        raise Problem(413, "file_too_large", "檔案太大，單一檔案最多 20 MB")
    try:
        data = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise _payload_invalid("檔案內容格式不符") from None
    if len(data) > reader.MAX_FILE_BYTES:
        raise Problem(413, "file_too_large", "檔案太大，單一檔案最多 20 MB")
    return data


def _read(k: ImportKind, data: bytes, file_name: str) -> reader.Table:
    table = reader.read_table(
        data, file_name, max_rows=k.max_rows + HEADER_SCAN_ROWS, extensions=k.extensions
    )
    ensure(bool(table.rows), 422, "payload_invalid", "檔案沒有任何資料")
    return table


def _check_rows(k: ImportKind, data: list[DataRow]) -> None:
    if len(data) > k.max_rows:
        raise _payload_invalid(f"資料列超過上限（最多 {k.max_rows} 列）")


@dataclass(frozen=True)
class PreparedUpload:
    """在公司列鎖之外解析好的上傳檔。"""

    file_name: str
    data: bytes
    sha256: str
    table: reader.Table
    params: dict[str, Any]


def prepare_upload(k: ImportKind, body: dict[str, Any]) -> PreparedUpload:
    """鎖外：檢查 `{file_name, content_base64, params}`、解碼、讀檔、以自動找到的表頭列
    先檢查列數、算 sha256。不碰資料庫。"""
    ensure(
        {"file_name", "content_base64"} <= set(body) <= {"file_name", "content_base64", "params"},
        422,
        "payload_invalid",
        "參數不符",
    )
    file_name = clean_file_name(body["file_name"])
    data = decode_content(body["content_base64"])
    raw_params = body.get("params", {})
    if not isinstance(raw_params, dict):
        raise _payload_invalid()
    table = _read(k, data, file_name)
    _template_mismatch(k, table.template_id)
    _check_rows(k, _data_rows(table, find_header_row(table.rows)))
    return PreparedUpload(file_name, data, hashlib.sha256(data).hexdigest(), table, raw_params)


def prepare_table(k: ImportKind, batch_file: tuple[bytes, str] | None) -> reader.Table | None:
    """鎖外：重新讀取批次的原檔（設定欄位時用）；已確認的批次沒有原檔，回傳 None。"""
    if batch_file is None:
        return None
    return _read(k, batch_file[0], batch_file[1])


def upload(ctx: CommandContext, k: ImportKind, prepared: PreparedUpload) -> str:
    """鎖內：檢查上傳參數、套用匯入格式、預檢並寫入批次 → 批次 id。"""
    params = _jsonable(k.params(ctx, prepared.params))
    table = prepared.table
    company = ctx.require_workspace()
    detected = _detect(ctx.db, company.id, k, table, params)
    data_rows = _data_rows(table, detected.header_row)
    _check_rows(k, data_rows)
    batch = ImpBatchRow(
        company_id=company.id,
        kind=k.kind,
        status=NEEDS_MAPPING,
        file_name=prepared.file_name,
        file_sha256=prepared.sha256,
        file_data=prepared.data,
        encoding=table.encoding,
        header_row=detected.header_row,
        headers=list(table.rows[detected.header_row]),
        mapping=detected.mapping,
        enum_values=detected.enum_values,
        params=params,
        created_by=ctx.account.id if ctx.account is not None else None,
        created_at=ctx.now,
        updated_at=ctx.now,
        template_id=table.template_id,
    )
    ctx.db.add(batch)
    ctx.db.flush()
    _run(ctx, k, batch, data_rows)
    audit.note(ctx, target_kind=TARGET_KIND, target_id=str(batch.id))
    return str(batch.id)


def _check_enum_values(k: ImportKind, raw: Any) -> None:
    """列舉值設定：欄位必須是列舉欄位，值必須是它宣告的列舉值。"""
    if not isinstance(raw, dict):
        raise _payload_invalid()
    for key, values in raw.items():
        f = k.field_def(key)
        if f is None or f.type != "enum" or not isinstance(values, dict):
            raise _payload_invalid("列舉值設定不符")
        for src, dst in values.items():
            if not normalize_header(src) or not isinstance(dst, str) or dst not in f.enum_values:
                raise _payload_invalid("列舉值設定不符")


def _int(value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise _payload_invalid()
    return value


def apply_mapping(
    ctx: CommandContext,
    k: ImportKind,
    batch: ImpBatchRow,
    body: dict[str, Any],
    table: reader.Table | None,
) -> str:
    """`{header_row, columns: {欄位鍵: 欄序}, enum_values: {欄位鍵: {原值: 列舉值}}}`：
    存成公司的匯入格式（以這一列表頭的 hash 為鍵）並重跑預檢。"""
    _require_open(batch)
    ensure(
        set(body) <= {"header_row", "columns", "enum_values"}, 422, "payload_invalid", "參數不符"
    )
    ensure({"header_row", "columns"} <= set(body), 422, "payload_invalid", "參數不符")
    if table is None:
        raise RuntimeError("未確認的匯入批次沒有原檔（應在鎖外以 prepare_table 讀好）")
    header_row = _int(body["header_row"])
    ensure(0 <= header_row < len(table.rows), 422, "payload_invalid", "表頭列不在檔案範圍內")
    width = _width(table.rows)
    columns = body["columns"]
    if not isinstance(columns, dict):
        raise _payload_invalid()
    mapping = {key: _int(index) for key, index in columns.items()}
    if _clean_mapping(k, mapping, width) != mapping:
        raise _payload_invalid("欄位設定不符：欄位不存在、欄序超出範圍或同一欄對應到兩個欄位")
    raw_enum = body.get("enum_values", {})
    _check_enum_values(k, raw_enum)
    enum_values = _clean_enum_values(k, raw_enum)
    merged = {key: dict(v) for key, v in batch.enum_values.items()}
    for key, values in enum_values.items():
        merged.setdefault(key, {}).update(values)

    data_rows = _data_rows(table, header_row)
    _check_rows(k, data_rows)
    company = ctx.require_workspace()
    digest = header_hash(table.rows[header_row])
    fmt = ctx.db.get(ImpFormatRow, (company.id, k.kind, digest))
    if fmt is None:
        fmt = ImpFormatRow(
            company_id=company.id,
            kind=k.kind,
            header_hash=digest,
            header_row=0,
            mapping={},
            enum_values={},
        )
    fmt.header_row = header_row
    fmt.mapping = mapping
    fmt.enum_values = merged
    fmt.updated_by = ctx.account.id if ctx.account is not None else None
    fmt.updated_at = ctx.now
    ctx.db.add(fmt)

    stored = _stored_rows(ctx.db, batch.id)
    batch.header_row = header_row
    batch.headers = list(table.rows[header_row])
    batch.mapping = mapping
    batch.enum_values = merged
    _run(ctx, k, batch, data_rows, stored)
    audit.note(ctx, target_kind=TARGET_KIND, target_id=str(batch.id))
    return str(batch.id)


def skip_rows(ctx: CommandContext, k: ImportKind, batch: ImpBatchRow, body: dict[str, Any]) -> str:
    """`{rows: [列號], skip: bool}`：略過（或取消略過）這些列；確認時不寫入略過的列。"""
    _require_open(batch)
    ensure(set(body) == {"rows", "skip"}, 422, "payload_invalid", "參數不符")
    rows, skip = body["rows"], body["skip"]
    if not isinstance(rows, list) or not isinstance(skip, bool) or len(rows) > k.max_rows:
        raise _payload_invalid()
    wanted = {_int(n) for n in rows}
    stored = _stored_rows(ctx.db, batch.id)
    existing = {r.row_no for r in stored}
    ensure(wanted <= existing, 422, "payload_invalid", "列號不在這批資料內")
    if skip and not k.allow_partial:
        if any(r.level == "error" for r in stored if r.row_no in wanted):
            raise _partial_disallowed()
    if wanted:
        ctx.db.execute(
            update(ImpRowRow)
            .where(col(ImpRowRow.batch_id) == batch.id, col(ImpRowRow.row_no).in_(wanted))
            .values(skipped=skip)
        )
    batch.updated_at = ctx.now
    ctx.db.add(batch)
    audit.note(ctx, target_kind=TARGET_KIND, target_id=str(batch.id))
    return str(batch.id)


def _rerun(
    ctx: CommandContext, k: ImportKind, batch: ImpBatchRow
) -> tuple[list[ImpRowRow], list[_Evaluated]]:
    stored = _stored_rows(ctx.db, batch.id)
    data = _stored_data(stored)
    if unmapped_required(k, batch.mapping):
        return stored, _unchecked(data)
    return stored, _evaluate(ctx, k, batch, data)


def recheck(ctx: CommandContext, k: ImportKind, batch: ImpBatchRow) -> str:
    """依目前的資料重跑預檢並存下結果（背景寫入失敗的批次因此回到 `checked`）。
    `committing` 而已經沒有工作會再執行的批次（工作程序中斷）視同 `failed`。"""
    if batch.status == COMMITTING and _abandoned(ctx.db, batch.id, ctx.now):
        _release_dedup(ctx.db, batch.id)
        batch.status = FAILED
    _require_open(batch)
    stored = _stored_rows(ctx.db, batch.id)
    _run(ctx, k, batch, _stored_data(stored), stored)
    audit.note(ctx, target_kind=TARGET_KIND, target_id=str(batch.id))
    return str(batch.id)


def update_params(
    ctx: CommandContext, k: ImportKind, batch: ImpBatchRow, body: dict[str, Any]
) -> str:
    """`{params}`：以種類的 `params` 重新檢查後存回批次並重跑預檢（`params_editable` 的種類）。"""
    _require_open(batch)
    ensure(set(body) == {"params"}, 422, "payload_invalid", "參數不符")
    if not isinstance(body["params"], dict):
        raise _payload_invalid()
    batch.params = _jsonable(k.params(ctx, body["params"]))
    stored = _stored_rows(ctx.db, batch.id)
    _run(ctx, k, batch, _stored_data(stored), stored)
    audit.note(ctx, target_kind=TARGET_KIND, target_id=str(batch.id))
    return str(batch.id)


def _partial_disallowed() -> Problem:
    return Problem(409, "import_unresolved", "這一類資料不能只匯入部分列，請修正檔案後重新上傳")


def _verified_rows(ctx: CommandContext, k: ImportKind, batch: ImpBatchRow) -> list[ImpRowRow]:
    """確認前的檢查（確認命令與背景寫入共用）：重跑預檢與上次相同、沒有未略過的 error 列
    （`allow_partial=False` 的種類連略過的 error 列也不行）。回傳要寫入的列。"""
    if batch.status == NEEDS_MAPPING:
        raise Problem(409, "import_needs_mapping", "還有必填欄位沒有對應到檔案的欄，請先設定欄位")
    stored, fresh = _rerun(ctx, k, batch)
    skipped = {r.row_no for r in stored if r.skipped}
    before = [(r.row_no, r.level, r.code, r.params) for r in stored]
    if before != [e.key() for e in fresh]:
        summary = _summary((e.level, e.row_no in skipped) for e in fresh)
        raise Problem(
            409,
            "batch_changed",
            "資料在預檢之後有變動，請重新檢查後再確認",
            detail={"summary": summary},
        )
    unresolved = sum(1 for r in stored if r.level == "error" and not r.skipped)
    if unresolved:
        raise Problem(
            409,
            "import_unresolved",
            "還有有問題的列，請修正檔案後重新上傳，或略過這些列",
            detail={"rows": unresolved},
        )
    if not k.allow_partial and any(r.level == "error" for r in stored):
        raise _partial_disallowed()
    return [r for r in stored if not r.skipped and r.level != "error"]


def _write(ctx: CommandContext, k: ImportKind, batch: ImpBatchRow, rows: list[ImpRowRow]) -> str:
    """呼叫種類的 `commit` 並把批次標為 committed（清除原檔）。"""
    outcome = k.commit(ctx, batch, rows)
    if isinstance(outcome, CommitResult):
        result, batch.result = outcome.result_id, _jsonable(outcome.data)
    else:
        result = outcome
    batch.status = COMMITTED
    batch.committed_at = ctx.now
    batch.commit_result = result
    batch.commit_error = None
    batch.file_data = None
    batch.updated_at = ctx.now
    ctx.db.add(batch)
    return result


def confirm(ctx: CommandContext, k: ImportKind, batch: ImpBatchRow) -> str:
    """重跑預檢：結果與上次不同 409 `batch_changed`（detail 帶新的摘要，請先重新檢查）；
    仍有沒有略過的 error 列 409 `import_unresolved`。通過後呼叫種類的 `commit`，命令結果
    是它的回傳值。背景種類改為標成 `committing` 並排入 `fileimport.commit`，命令結果是批次 id。"""
    _require_open(batch)
    if batch.status == FAILED:
        raise Problem(409, "import_failed", "上次背景寫入沒有成功，請先重新檢查這批資料後再確認")
    rows = _verified_rows(ctx, k, batch)
    audit.note(ctx, target_kind=TARGET_KIND, target_id=str(batch.id))
    batch.committed_by = ctx.account.id if ctx.account is not None else None
    if not k.background:
        return _write(ctx, k, batch, rows)
    batch.status = COMMITTING
    batch.commit_error = None
    batch.updated_at = ctx.now
    ctx.db.add(batch)
    job = jobs.enqueue(ctx, COMMIT_JOB, {"batch_id": str(batch.id)}, dedup_key=f"commit:{batch.id}")
    if job is None:  # 失敗的工作會放掉 dedup_key（`_mark_failed`），不應該發生
        raise RuntimeError("匯入批次的背景寫入工作已經存在")
    return str(batch.id)


# --- 背景寫入 --------------------------------------------------------------------------


def _background_commit(
    ctx: CommandContext, k: ImportKind, batch_id: uuid.UUID, by: uuid.UUID | None
) -> str:
    """系統命令 `import.{kind}.commit` 的 handler：重跑預檢、確認的人仍有權限、寫入。"""
    batch = ctx.db.get(ImpBatchRow, batch_id, populate_existing=True)
    if batch is None or batch.status != COMMITTING:
        raise Problem(409, "import_committed", "這批資料已經不是等待寫入的狀態")
    rows = _verified_rows(ctx, k, batch)
    denied = Problem(403, "permission_denied", "確認匯入的人已經沒有這項操作的權限")
    if by is None:
        raise denied
    try:
        roles, _firm = permissions.effective_roles(
            ctx.db, by, batch.company_id, deployment=ctx.settings.app.deployment
        )
    except Problem:
        raise denied from None
    if not permissions.has(roles, k.permission):
        raise denied
    audit.note(ctx, target_kind=TARGET_KIND, target_id=str(batch.id))
    return _write(ctx, k, batch, rows)


def _mark_failed(
    job: jobs.JobContext, batch_id: uuid.UUID, problem: Problem, row_no: int | None
) -> None:
    """另開交易：批次標為 failed 並記下原因；放掉工作的 dedup_key，讓重新確認可以再排入。"""
    error = {
        "code": problem.code,
        "message": problem.message,
        "row_no": row_no,
        "params": _jsonable(dict(problem.detail or {})),
    }
    with Session(job.engine) as db:
        db.execute(
            update(ImpBatchRow)
            .where(col(ImpBatchRow.id) == batch_id, col(ImpBatchRow.status) == COMMITTING)
            .values(status=FAILED, commit_error=error, updated_at=job.now)
        )
        db.execute(
            update(jobs.JobRow).where(col(jobs.JobRow.id) == job.job.id).values(dedup_key=None)
        )
        db.commit()


def run_commit_job(job: jobs.JobContext) -> None:
    """背景工作 `fileimport.commit`（payload `{batch_id}`）。"""
    batch_id = uuid.UUID(str(job.job.payload["batch_id"]))
    with Session(job.engine) as db:
        batch = db.get(ImpBatchRow, batch_id)
        if batch is None or batch.status != COMMITTING:
            return
        company_id, kind, by = batch.company_id, batch.kind, batch.committed_by
    k = get_kind(kind)
    if k is None or not k.background:
        _mark_failed(job, batch_id, Problem(409, "import_kind_missing", "這一類匯入已不提供"), None)
        return
    try:
        job.run_system(
            company_id=company_id,
            action=action(k.kind, COMMIT_VERB),
            handler=lambda ctx, _payload: _background_commit(ctx, k, batch_id, by),
            payload={"batch_id": str(batch_id)},
            key=f"import-commit:{batch_id}",
            on_behalf_of_account_id=by,
        )
    except RowCommitError as exc:
        _mark_failed(job, batch_id, exc.problem, exc.row_no)
    except Problem as exc:
        if exc.status == 429 and job.job.attempts < job.job.max_attempts:
            raise
        _mark_failed(job, batch_id, exc, None)
    except Exception:
        # 非預期的錯誤照工作規則重試；最後一次仍失敗時批次標為 failed（工作記為 dead）
        if job.job.attempts >= job.job.max_attempts:
            _mark_failed(
                job,
                batch_id,
                Problem(500, "import_commit_error", "背景寫入時發生錯誤，請重新檢查後再確認一次"),
                None,
            )
        raise


# 這個批次還有會執行的背景寫入工作：排隊中、等重試，或執行中而租期未過（租期過了但次數還沒用完
# 的會被再取走）。租期過了而次數用完的，下一次取工作時就會標成 dead，這裡先視同不會再執行。
# 還會執行的工作一定留著 dedup_key（`commit:{批次}`，只有失敗收尾或清掃時才放掉），所以以公司與
# dedup_key 找，走唯一索引 `bg_job_company_dedup_idx`，不掃全部的匯入工作歷史（T2 n-1）
_LIVE_JOB = (
    "EXISTS (SELECT 1 FROM bg_job j WHERE j.company_id = b.company_id "
    "AND j.dedup_key = 'commit:' || b.id::text AND j.kind = :kind "
    "AND (j.status IN ('queued', 'failed') OR (j.status = 'running' "
    "AND (j.locked_until >= :now OR j.attempts < j.max_attempts))))"
)
_ABANDONED = sql_text(f"SELECT 1 FROM imp_batch b WHERE b.id = :batch AND NOT {_LIVE_JOB}")
_STALLED = sql_text(
    "SELECT b.id FROM imp_batch b "
    f"WHERE b.status = 'committing' AND b.updated_at < :before AND NOT {_LIVE_JOB} "
    "ORDER BY b.updated_at LIMIT 100"
)
_LOCK_STALLED = sql_text(
    "SELECT b.id FROM imp_batch b "
    f"WHERE b.id = :batch AND b.status = 'committing' AND NOT {_LIVE_JOB} FOR UPDATE"
)
_RELEASE = sql_text(
    "UPDATE bg_job SET dedup_key = NULL WHERE kind = :kind AND dedup_key = :key "
    "AND company_id = (SELECT company_id FROM imp_batch WHERE id = :batch)"
)


def _abandoned(db: Session, batch_id: uuid.UUID, now: datetime) -> bool:
    found = db.execute(_ABANDONED, {"batch": batch_id, "kind": COMMIT_JOB, "now": now}).first()
    return found is not None


def _release_dedup(db: Session, batch_id: uuid.UUID) -> None:
    """放掉這個批次舊工作的 dedup_key，重新確認時才排得進新的工作。"""
    db.execute(_RELEASE, {"kind": COMMIT_JOB, "key": f"commit:{batch_id}", "batch": batch_id})


def sweep_stalled(job: jobs.JobContext) -> int:
    """把停在 committing、已經沒有工作會再執行的批次標成 failed，回傳處理的批次數。"""
    now = clock.utcnow()
    params = {"kind": COMMIT_JOB, "now": now}
    with Session(job.engine) as db:
        stalled = list(db.execute(_STALLED, {**params, "before": now - SWEEP_AFTER}).scalars())
    swept = 0
    for batch_id in stalled:
        with Session(job.engine) as db:
            # 鎖住批次後再確認一次：沒有工作會再動這個批次
            if db.execute(_LOCK_STALLED, {**params, "batch": batch_id}).first() is None:
                db.rollback()
                continue
            error = {"code": ABORTED, "message": ABORTED_MESSAGE, "row_no": None, "params": {}}
            db.execute(
                update(ImpBatchRow)
                .where(col(ImpBatchRow.id) == batch_id)
                .values(status=FAILED, commit_error=error, updated_at=now)
            )
            _release_dedup(db, batch_id)
            db.commit()
        # 只記批次 id
        logger.warning("fileimport commit {} stalled; marked failed", batch_id)
        swept += 1
    return swept


def _run_sweep(job: jobs.JobContext) -> None:
    sweep_stalled(job)


jobs.register_kind(COMMIT_JOB, run_commit_job, max_attempts=COMMIT_ATTEMPTS)
jobs.register_kind(SWEEP_JOB, _run_sweep, max_attempts=3)
jobs.schedule(SWEEP_JOB, every=SWEEP_EVERY)


# --- 讀取 ------------------------------------------------------------------------------


def previous_upload(db: Session, batch: ImpBatchRow) -> dict[str, Any] | None:
    """同一家公司、同一份檔案（sha256）較早的一次上傳 `{at, by_name}`；沒有時 None。"""
    prior = db.exec(
        select(ImpBatchRow.created_at, AccountRow.display_name)
        .join(AccountRow, col(AccountRow.id) == col(ImpBatchRow.created_by), isouter=True)
        .where(
            ImpBatchRow.company_id == batch.company_id,
            ImpBatchRow.file_sha256 == batch.file_sha256,
            ImpBatchRow.id != batch.id,
            col(ImpBatchRow.created_at) <= batch.created_at,
        )
        .order_by(col(ImpBatchRow.created_at).desc())
        .limit(1)
    ).first()
    if prior is None:
        return None
    return {"at": prior[0].isoformat(), "by_name": prior[1]}


def _row_message(k: ImportKind, r: ImpRowRow) -> str | None:
    """有範本（或列參數帶白話 `message`）的問題代碼才給白話說明；都沒有時為 null
    （不把代碼本身當說明）。"""
    if r.code is None:
        return None
    given = (r.params or {}).get("message")
    if r.code not in k.messages and r.code not in FRAMEWORK_MESSAGES and not given:
        return None
    return message(k, r.code, r.params)


def batch_out(ctx: CommandContext, k: ImportKind, batch: ImpBatchRow) -> dict[str, Any]:
    """批次輸出。`fields` 是欄位定義（含這批的欄位名稱與列舉選項名稱）、`notices` 是種類的
    批次提示、`rows[].message` 是問題代碼的白話說明（前端沒有範本時用）、`result` 是確認後
    種類的結構化結果（沒有時為 null）；`commit_result` 是命令結果，保留給相容。"""
    rows = _stored_rows(ctx.db, batch.id)
    enum_unmapped: dict[str, list[str]] = {}
    for r in rows:
        if r.code == "enum_unmapped" and not r.skipped:
            values = enum_unmapped.setdefault(str(r.params.get("field")), [])
            if r.params.get("value") not in values:
                values.append(str(r.params.get("value")))
    return {
        "id": str(batch.id),
        "kind": batch.kind,
        "status": batch.status,
        "file_name": batch.file_name,
        "encoding": batch.encoding,
        "header_row": batch.header_row,
        "headers": batch.headers,
        "preview": [r.raw for r in rows[:PREVIEW_ROWS]],
        "mapping": batch.mapping,
        "unmapped_required": unmapped_required(k, batch.mapping),
        "enum_values": batch.enum_values,
        "enum_unmapped": enum_unmapped,
        "summary": _summary((r.level, r.skipped) for r in rows),
        "counts": {"total": len(rows), "skipped": sum(1 for r in rows if r.skipped)},
        # 只列出有狀況或略過的列；ok 的列只算在 summary 與 counts
        "rows": [
            {
                "row_no": r.row_no,
                "level": r.level,
                "code": r.code,
                "params": r.params,
                "skipped": r.skipped,
                "message": _row_message(k, r),
            }
            for r in rows
            if r.skipped or r.level not in (None, "ok")
        ],
        "params": batch.params,
        "previous_upload": previous_upload(ctx.db, batch),
        "created_at": batch.created_at.isoformat(),
        "expires_at": (
            None if batch.status == COMMITTED else (batch.created_at + RETENTION).isoformat()
        ),
        "commit_result": batch.commit_result,
        "result": batch.result,
        "commit_error": batch.commit_error,
        "allow_partial": k.allow_partial,
        "template_id": batch.template_id,
        "fields": k.fields_out(batch.params),
        "notices": (
            k.notices(ctx, batch, rows)
            if k.notices is not None and batch.status != NEEDS_MAPPING
            else []
        ),
    }


def _download_name(file_name: str, ext: str) -> str:
    """問題清單的檔名：原檔名加「_問題清單」，副檔名是實際的格式（文字檔下載成 CSV）。"""
    stem, dot, _ext = file_name.rpartition(".")
    return f"{stem if dot else file_name}_問題清單.{ext}"


XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def problems_file(ctx: CommandContext, k: ImportKind, batch: ImpBatchRow) -> tuple[bytes, str, str]:
    """原檔的值多一欄「問題說明」：XLSX 另把問題格子標紅，CSV 只加欄（輸出為 UTF-8 BOM）。
    XLSX 以 write_only 活頁簿重新寫出（不以完整模式載入原檔）。
    回傳 (內容, media type, 下載檔名)。"""
    if batch.status == COMMITTED:
        raise Problem(409, "import_committed", "這批資料已經匯入，不能再修改或重複匯入")
    if batch.file_data is None:
        raise RuntimeError("未確認的匯入批次沒有原檔")
    notes: dict[int, tuple[str, int | None]] = {}
    for r in _stored_rows(ctx.db, batch.id):
        if r.level in (None, "ok"):
            continue
        field = r.params.get("field")
        column = batch.mapping.get(field) if isinstance(field, str) else None
        notes[r.row_no] = (message(k, r.code, r.params) or r.level or "", column)
    table = reader.read_table(batch.file_data, batch.file_name, extensions=k.extensions)
    header_no = batch.header_row + 1
    if table.encoding not in reader.SPREADSHEETS:
        name = _download_name(batch.file_name, "csv")
        width = _width(table.rows)
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\r\n")
        for index, cells in enumerate(table.rows):
            row_no = index + 1
            note = PROBLEM_COLUMN if row_no == header_no else notes.get(row_no, ("", None))[0]
            safe = [reader.csv_guard(c) for c in cells]
            writer.writerow([*safe, *[""] * (width - len(cells)), note])
        return buf.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8", name
    # .xls 的問題清單也寫成 .xlsx（才能標紅）
    base = k.problem_template(ctx, table, header_no) if k.problem_template is not None else None
    content = (
        _problems_xlsx(table, header_no, notes)
        if base is None
        else _problems_on_template(base, table, header_no, notes)
    )
    return content, XLSX_MEDIA_TYPE, _download_name(batch.file_name, "xlsx")


def _cell_value(text: str, numeric: bool) -> Any:
    if text == "":
        return None
    if numeric:
        number = parse_number(text)
        if number is not None:
            return int(number) if number == number.to_integral_value() else number
    return text


def _problems_xlsx(
    table: reader.Table, header_no: int, notes: dict[int, tuple[str, int | None]]
) -> bytes:
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import PatternFill

    fill = PatternFill(fill_type="solid", fgColor=PROBLEM_FILL)
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("問題清單")
    width = _width(table.rows)
    for index, cells in enumerate(table.rows):
        row_no = index + 1
        numeric = table.numeric_cols(index)
        note, column = notes.get(row_no, ("", None))
        if row_no == header_no:
            note = PROBLEM_COLUMN
        mark = column if column is not None else width if row_no in notes else None
        out = []
        for i, text in enumerate([*cells, *[""] * (width - len(cells)), note]):
            # 使用者上傳的文字原樣寫回；以 = + - @ 開頭的存成純文字，不會被當成公式
            cell = xlsx_text.guard(WriteOnlyCell(ws, value=_cell_value(text, i in numeric)))
            if i == mark:
                cell.fill = fill
            out.append(cell)
        ws.append(out)
    if table.field_keys is not None:
        # 範本的隱藏頁照寫回去，修正後重新上傳仍以範本辨識欄位
        hidden = wb.create_sheet(reader.TEMPLATE_SHEET)
        hidden.sheet_state = "hidden"
        hidden.append(table.field_keys)
        if table.template_id is not None:
            hidden.append([table.template_id])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _problems_on_template(
    base: bytes, table: reader.Table, header_no: int, notes: dict[int, tuple[str, int | None]]
) -> bytes:
    """以種類的空白範本為底的問題清單：原檔的列寫進範本的資料頁（第一個工作表），多一欄
    「問題說明」，問題格子標紅；範本的下拉選單、必填標色、說明與範例頁、隱藏頁照樣保留。
    範本很小（只有表頭與設定），資料列數有種類的上限，以完整模式載入。"""
    from openpyxl import load_workbook
    from openpyxl.styles import PatternFill

    fill = PatternFill(fill_type="solid", fgColor=PROBLEM_FILL)
    wb = load_workbook(io.BytesIO(base))
    ws = wb.worksheets[0]
    width = _width(table.rows)
    for index, cells in enumerate(table.rows):
        row_no = index + 1
        numeric = table.numeric_cols(index)
        note, column = notes.get(row_no, ("", None))
        if row_no == header_no:
            note = PROBLEM_COLUMN
        mark = column if column is not None else width if row_no in notes else None
        for i, text in enumerate([*cells, *[""] * (width - len(cells)), note]):
            # 只改值，範本格子的樣式（表頭粗體、必填標色）保留；以 = + - @ 開頭的存成純文字
            cell = ws.cell(row=row_no, column=i + 1)
            cell.value = _cell_value(text, i in numeric)
            xlsx_text.guard(cell)
            if i == mark:
                cell.fill = fill
    wb.active = 0
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# --- 清除 ------------------------------------------------------------------------------


def purge_expired(db: Session, now: datetime) -> int:
    """刪除未確認、而且上傳超過 7 天的批次（列一併刪除），回傳刪除的批次數。
    確認超過 7 天的批次只刪除它的列（原始儲存格可能含個資），批次保留給同檔提示用；
    `retain_rows` 的種類（搬遷資料）保留列，`created_ref` 才能追溯。"""
    committed = select(ImpBatchRow.id).where(
        col(ImpBatchRow.status) == COMMITTED,
        col(ImpBatchRow.committed_at) < now - RETENTION,
        col(ImpBatchRow.kind).not_in(retained_kinds()),
    )
    db.execute(delete(ImpRowRow).where(col(ImpRowRow.batch_id).in_(committed)))
    result = db.execute(
        delete(ImpBatchRow).where(
            col(ImpBatchRow.status).not_in((COMMITTED, COMMITTING)),
            col(ImpBatchRow.created_at) < now - RETENTION,
        )
    )
    return int(result.rowcount or 0)  # type: ignore[attr-defined]
