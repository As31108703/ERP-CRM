"""匯入種類的登記：每個種類只宣告欄位定義與預檢、寫入函式。

```python
register_kind(ImportKind(
    kind="store_sale", module="retail", permission="retail:write", read_permission="retail:read",
    label="門市銷售", fields=(FieldDef("sku", "商品編號", True, "text"), ...), max_rows=20000,
    params=..., precheck=..., commit=...,
))
```

`register_kind` 同時以 `commands.register_production(k.module, …)` 宣告這個種類的五個命令
`import.{kind}.upload|map|skip|recheck|confirm`（權限都是 `k.permission`，label 帶種類名稱），
稽核紀錄的「動作」篩選與句子用這些 label。

- `params(ctx, body_params) -> dict`：檢查上傳時一併送出的參數（例如門市），回傳要存在批次的值；
  不合法時拋出 Problem。
- `precheck(ctx, batch, rows) -> list[RowResult]`：只讀不寫業務資料；只需回傳有狀況的列
  （沒有回傳的列為 ok）。框架先檢查必填、數字、日期與列舉值，有問題的列不會傳進來。
- `commit(ctx, batch, rows) -> str | CommitResult`：在確認命令的交易內寫入；`rows` 是沒有略過、
  等級不是 error 的列（含 existing，由種類自己決定怎麼處理）；回傳值是命令結果（通常是單據 id）。
  回傳 `CommitResult(result_id, data)` 時，`result_id` 是命令結果（存在 `commit_result`），
  `data` 是種類的結構化結果（存在 `imp_batch.result`，批次輸出的 `result`）。
  `typed_values(kind, row.values)` 取回型別化的值。
- `messages`：種類自己的問題代碼 → 白話說明（`str.format_map(params)`），給問題清單下載、
  批次輸出每一列的 `message` 用；框架的代碼（`FRAMEWORK_MESSAGES`）已內建。
- `notices(ctx, batch, rows) -> list[str]`（選用）：批次層級的提示（例如「這份檔案沒有發票號碼」），
  批次輸出的 `notices`。
- `field_labels(params) -> {欄位鍵: 名稱}`（選用）：依上傳參數改變欄位名稱（例如依比對方式
  顯示「條碼」或「商品編號」）；表頭的完全相符辨識、問題說明與批次輸出的 `fields` 都用它。
- `extensions`：接受的副檔名（小寫、含點），預設 `.csv`、`.xlsx`；`.xls` 是 Excel 97-2003 檔；
  `.txt` 是定位字元或逗號分隔的文字檔（例如網銀匯出的對帳單）。其他副檔名上傳時 422
  `file_encoding`。前端的匯入精靈以 `GET /api/v1/imports/{kind}/info` 讀這份清單，不自己寫死。

列舉欄位以 `enum_labels` 宣告各選項的白話名稱（與 `enum_values` 一一對應），批次輸出的
`fields[].options` 帶 `{value, label}`，前端不另外維護欄位或選項名稱。檔案的格子正規化後
等於列舉值本身、或等於它（唯一一個）宣告的名稱，都直接採用（機械規則，不是別名表）。

子專案 6 的擴充（都有預設值，既有種類不受影響）：
- `background=True`：確認時只檢查並排入背景工作 `fileimport.commit`（批次 `committing`），
  由工作以系統身分執行 `import.{kind}.commit`（另外宣告的 `system` 命令，`allow_system`），
  整批寫入或整批不寫（失敗時批次 `failed`，`commit_error` 記下原因與列號）。
- `template_id_prefix`：範本隱藏頁 `_fields` A2 的範本種類必須以它開頭（例如
  `"migration.item@"`），否則上傳 422 `template_kind_mismatch`。
- `total_row(row) -> bool`：資料列最後連續幾列是合計列時預先略過（warning
  `total_row_skipped`）；使用者取消略過時，這些列照樣交給 `commit`。
- `allow_partial=False`：不能略過 error 列（409 `import_unresolved`），一定要修正檔案。
- `params_editable=True`：宣告 `import.{kind}.params`，上傳後可以修改匯入選項並重跑預檢。
- `retain_rows=True`：確認後的列不隨 7 天清除（`created_ref` 可以追溯每一列寫出的資料）。
- `commit` 拋出 `RowCommitError(row_no, problem)` 表示某一列寫不進去；`set_created_ref` 記下
  每一列寫出的資料 id。
- `problem_template(ctx, table, header_no) -> bytes | None`（選用）：問題清單（XLSX）以種類自己的
  空白範本為底。回傳範本的 XLSX（第一個工作表是資料頁）時，框架把原檔的列寫進資料頁、加上
  「問題說明」欄並把問題格子標紅，範本的其他內容（下拉選單、必填標色、文字格式、說明與範例頁、
  隱藏頁）照樣保留；回傳 None（例如原檔不是這一版的範本）時照一般寫法只寫原檔的值。
"""

import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

from src.core.problem import Problem
from src.platform import audit, commands, registry
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.fileimport import reader

if TYPE_CHECKING:
    from src.platform.fileimport.entity import ImpBatchRow, ImpRowRow

FieldType = Literal["text", "number", "date", "enum"]
Level = Literal["ok", "warning", "error", "existing"]
LEVELS: tuple[Level, ...] = ("ok", "warning", "error", "existing")
TARGET_KIND = "imp_batch"

# 命令的動詞 → (命令類型, label 前綴)；`params` 只宣告給 `params_editable` 的種類
VERBS: dict[str, tuple[str, str]] = {
    "upload": ("create", "上傳匯入檔"),
    "map": ("update", "設定匯入欄位"),
    "skip": ("update", "略過匯入列"),
    "recheck": ("update", "重新檢查匯入檔"),
    "confirm": ("transition", "確認匯入"),
    "params": ("update", "修改匯入選項"),
}
# 背景種類另外宣告的系統命令（背景工作 `fileimport.commit` 執行）
COMMIT_VERB = "commit"
COMMIT_LABEL = "背景寫入匯入檔"

# 框架自己的問題代碼的白話說明（params 有 field_label、value）
FRAMEWORK_MESSAGES: dict[str, str] = {
    "required_missing": "「{field_label}」是必填欄位，這一列沒有填",
    "number_invalid": "「{field_label}」應該是數字，看到的是「{value}」",
    "date_invalid": (
        "「{field_label}」應該是日期（例如 2026/11/04 或 115/11/04），看到的是「{value}」"
    ),
    "enum_unmapped": "「{field_label}」的值「{value}」還沒有設定對應的選項，請在匯入畫面設定",
    "total_row_skipped": "這一列看起來是合計列，已自動略過；如果它是資料，請取消略過",
}


@dataclass(frozen=True)
class FieldDef:
    key: str
    label: str
    required: bool
    type: FieldType
    enum_values: tuple[str, ...] = ()
    # 列舉選項的白話名稱，與 enum_values 一一對應；沒有宣告時以值本身當名稱
    enum_labels: tuple[str, ...] = ()

    def options(self) -> list[dict[str, str]] | None:
        if self.type != "enum":
            return None
        labels = self.enum_labels or self.enum_values
        pairs = zip(self.enum_values, labels, strict=True)
        return [{"value": v, "label": label} for v, label in pairs]


@dataclass(frozen=True)
class NormalizedRow:
    # 檔案中的列號（從 1 起算）
    row_no: int
    values: dict[str, Any]
    raw: list[str]


@dataclass(frozen=True)
class RowResult:
    row_no: int
    level: Level
    code: str | None
    params: dict[str, Any]


@dataclass(frozen=True)
class CommitResult:
    """`commit` 的回傳值之一：命令結果（id）與種類的結構化結果（JSON 物件）。"""

    result_id: str
    data: dict[str, Any]


@dataclass(frozen=True)
class ImportKind:
    kind: str
    module: str
    permission: str
    read_permission: str
    label: str
    fields: tuple[FieldDef, ...]
    max_rows: int
    params: Callable[[CommandContext, dict[str, Any]], dict[str, Any]]
    precheck: Callable[[CommandContext, "ImpBatchRow", list[NormalizedRow]], list[RowResult]]
    commit: Callable[[CommandContext, "ImpBatchRow", list["ImpRowRow"]], "str | CommitResult"]
    template_columns: tuple[str, ...] = ()
    messages: Mapping[str, str] = field(default_factory=dict)
    background: bool = False
    template_id_prefix: str | None = None
    total_row: Callable[[NormalizedRow], bool] | None = None
    allow_partial: bool = True
    params_editable: bool = False
    retain_rows: bool = False
    notices: Callable[[CommandContext, "ImpBatchRow", list["ImpRowRow"]], list[str]] | None = None
    field_labels: Callable[[Mapping[str, Any]], Mapping[str, str]] | None = None
    extensions: tuple[str, ...] = (".csv", ".xlsx")
    problem_template: Callable[[CommandContext, reader.Table, int], bytes | None] | None = None

    def field_def(self, key: str) -> FieldDef | None:
        return next((f for f in self.fields if f.key == key), None)

    def labels(self, params: Mapping[str, Any]) -> dict[str, str]:
        """欄位鍵 → 這批（依上傳參數）的欄位名稱。"""
        custom = self.field_labels(params) if self.field_labels is not None else {}
        return {f.key: custom.get(f.key) or f.label for f in self.fields}

    def fields_out(self, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        """批次輸出的 `fields`：`[{key, label, required, type, options}]`，`options` 是
        `[{value, label}]`（列舉欄位）或 null。"""
        labels = self.labels(params)
        return [
            {
                "key": f.key,
                "label": labels[f.key],
                "required": f.required,
                "type": f.type,
                "options": f.options(),
            }
            for f in self.fields
        ]


class RowCommitError(Exception):
    """`commit` 寫某一列時失敗：整批回滾，批次的 `commit_error` 記下列號與原因。"""

    def __init__(self, row_no: int, problem: Problem) -> None:
        super().__init__(problem.message)
        self.row_no = row_no
        self.problem = problem


# 使用匯入框架、但不是公司啟用的業務模組的平台功能（裁定 R-2：沒有 ModuleSpec，不會出現在
# `workspace.modules`）。讀取路由的模組閘只對這裡的模組略過；其餘一律要在公司啟用的模組裡，
# 未知或拼錯的模組名稱因此一律 403（不會默默放行）。專案沒有「平台功能」的登錄
# （`commands._platform_features()` 是由命令宣告反推的，拼錯的名稱也會被算進去），所以在這裡
# 宣告一次；登記種類時檢查模組必須是 `registry.PRODUCTION_MODULES` 或這裡的其中一個。
PLATFORM_MODULES: frozenset[str] = frozenset({"migration"})

_KINDS: dict[str, ImportKind] = {}


def action(kind: str, verb: str) -> str:
    return f"import.{kind}.{verb}"


def kind_verbs(k: ImportKind) -> list[str]:
    """這個種類以 HTTP 開放的動詞（`params` 只給 `params_editable` 的種類）。"""
    return [verb for verb in VERBS if verb != "params" or k.params_editable]


def _commit_commands(k: ImportKind) -> tuple[Command, ...]:
    if not k.background:
        return ()
    return (
        Command(
            action(k.kind, COMMIT_VERB),
            k.permission,
            "system",
            label=f"{COMMIT_LABEL}：{k.label}",
            allow_system=True,
        ),
    )


def register_kind(k: ImportKind) -> None:
    """登記匯入種類與它的命令（`kind_verbs`，背景種類另加 `commit`）。同名重複登記時取代
    原本的設定。"""
    if k.module not in registry.PRODUCTION_MODULES and k.module not in PLATFORM_MODULES:
        raise ValueError(f"匯入種類 {k.kind} 的模組 {k.module} 不是正式模式的模組或平台功能")
    keys = [f.key for f in k.fields]
    if len(set(keys)) != len(keys):
        raise ValueError(f"匯入種類 {k.kind} 的欄位鍵重複")
    for ext in k.extensions:
        if ext not in reader.EXTENSIONS:
            raise ValueError(f"匯入種類 {k.kind} 的副檔名 {ext} 不支援")
    for f in k.fields:
        if (f.type == "enum") != bool(f.enum_values):
            raise ValueError(f"匯入種類 {k.kind} 的欄位 {f.key}：只有列舉欄位要宣告 enum_values")
        if f.enum_labels and len(f.enum_labels) != len(f.enum_values):
            raise ValueError(
                f"匯入種類 {k.kind} 的欄位 {f.key}：enum_labels 要與 enum_values 一一對應"
            )
    commands.register_production(
        k.module,
        *(
            Command(
                action(k.kind, verb),
                k.permission,
                kind,  # type: ignore[arg-type]
                label=f"{prefix}：{k.label}",
                # 重新檢查不寫業務資料，唯讀時放行（子專案 6，`limits.READ_ONLY_REQUIRED`）
                allowed_when_read_only=verb == "recheck",
            )
            for verb, (kind, prefix) in VERBS.items()
            if verb in kind_verbs(k)
        ),
        *_commit_commands(k),
    )
    _KINDS[k.kind] = k


def read_gate(k: ImportKind, enabled: list[str]) -> None:
    """讀取路由的模組閘：平台功能（`PLATFORM_MODULES`）略過；其餘模組沒有在公司啟用的模組裡
    一律 403 module_disabled（未知的模組名稱也是）。"""
    if k.module not in PLATFORM_MODULES and k.module not in enabled:
        raise Problem(403, "module_disabled", "模組未啟用")


def get_kind(kind: str) -> ImportKind | None:
    return _KINDS.get(kind)


def template_owner(template_id: str) -> ImportKind | None:
    """範本種類（範本隱藏頁 `_fields` 的 A2）以它的 `template_id_prefix` 開頭的匯入種類。"""
    return next(
        (
            _KINDS[name]
            for name in sorted(_KINDS)
            if (prefix := _KINDS[name].template_id_prefix) and template_id.startswith(prefix)
        ),
        None,
    )


def retained_kinds() -> list[str]:
    """確認後保留列的種類（`retain_rows`）。"""
    return sorted(name for name, k in _KINDS.items() if k.retain_rows)


def info_out(k: ImportKind) -> dict[str, Any]:
    """匯入精靈選檔前要知道的：接受的副檔名與白話說明
    （例如「CSV、Excel（.xlsx） 或 文字檔（.txt）」），以及上傳後能不能修改匯入選項
    （`params_editable`：搬遷主檔的「已存在的資料：略過／用檔案內容更新」）。"""
    text = reader.formats_label(k.extensions)
    return {
        "kind": k.kind,
        "label": k.label,
        "extensions": list(k.extensions),
        "formats_label": text,
        "params_editable": k.params_editable,
    }


def message(k: ImportKind, code: str | None, params: Mapping[str, Any]) -> str:
    """問題代碼的白話說明；沒有範本時用 `params["message"]`（例如單據日期檢查的 Problem 訊息），
    都沒有時為代碼本身。"""
    if code is None:
        return ""
    template = k.messages.get(code) or FRAMEWORK_MESSAGES.get(code)
    if template is None:
        given = params.get("message")
        return given if isinstance(given, str) and given else code
    try:
        return template.format_map(dict(params))
    except (KeyError, IndexError, ValueError):
        return template


def set_created_ref(ctx: CommandContext, batch_id: uuid.UUID, row_no: int, ref: uuid.UUID) -> None:
    """記下這一列寫出的資料 id（`imp_row.created_ref`）；與 `commit` 同一個交易。"""
    from sqlalchemy import update
    from sqlmodel import col

    from src.platform.fileimport.entity import ImpRowRow

    result = ctx.db.execute(
        update(ImpRowRow)
        .where(col(ImpRowRow.batch_id) == batch_id, col(ImpRowRow.row_no) == row_no)
        .values(created_ref=ref)
    )
    if not result.rowcount:  # type: ignore[attr-defined]
        raise RuntimeError(f"匯入批次沒有第 {row_no} 列")


def typed_values(k: ImportKind, values: Mapping[str, Any]) -> dict[str, Any]:
    """`imp_row.values`（JSON）轉回型別化的值：數字為 Decimal、日期為 date。"""
    out: dict[str, Any] = {}
    for key, value in values.items():
        f = k.field_def(key)
        if value is None or f is None:
            out[key] = value
        elif f.type == "number":
            out[key] = Decimal(value)
        elif f.type == "date":
            out[key] = date.fromisoformat(value)
        else:
            out[key] = value
    return out


audit.register_target(TARGET_KIND, "匯入批次")
