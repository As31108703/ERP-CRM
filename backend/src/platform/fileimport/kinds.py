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
- `extensions`：接受的副檔名（小寫、含點），預設 `.csv`、`.xlsx`；`.txt` 是定位字元或逗號分隔的
  文字檔（例如網銀匯出的對帳單）。其他副檔名上傳時 422 `file_encoding`。前端的匯入精靈以
  `GET /api/v1/imports/{kind}/info` 讀這份清單，不自己寫死。

列舉欄位以 `enum_labels` 宣告各選項的白話名稱（與 `enum_values` 一一對應），批次輸出的
`fields[].options` 帶 `{value, label}`，前端不另外維護欄位或選項名稱。
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

from src.platform import audit, commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.fileimport import reader

if TYPE_CHECKING:
    from src.platform.fileimport.entity import ImpBatchRow, ImpRowRow

FieldType = Literal["text", "number", "date", "enum"]
Level = Literal["ok", "warning", "error", "existing"]
LEVELS: tuple[Level, ...] = ("ok", "warning", "error", "existing")
TARGET_KIND = "imp_batch"

# 命令的動詞 → (命令類型, label 前綴)
VERBS: dict[str, tuple[str, str]] = {
    "upload": ("create", "上傳匯入檔"),
    "map": ("update", "設定匯入欄位"),
    "skip": ("update", "略過匯入列"),
    "recheck": ("update", "重新檢查匯入檔"),
    "confirm": ("transition", "確認匯入"),
}

# 框架自己的問題代碼的白話說明（params 有 field_label、value）
FRAMEWORK_MESSAGES: dict[str, str] = {
    "required_missing": "「{field_label}」是必填欄位，這一列沒有填",
    "number_invalid": "「{field_label}」應該是數字，看到的是「{value}」",
    "date_invalid": (
        "「{field_label}」應該是日期（例如 2026/11/04 或 115/11/04），看到的是「{value}」"
    ),
    "enum_unmapped": "「{field_label}」的值「{value}」還沒有設定對應的選項，請在匯入畫面設定",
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
    notices: Callable[[CommandContext, "ImpBatchRow", list["ImpRowRow"]], list[str]] | None = None
    field_labels: Callable[[Mapping[str, Any]], Mapping[str, str]] | None = None
    extensions: tuple[str, ...] = (".csv", ".xlsx")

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


_KINDS: dict[str, ImportKind] = {}


def action(kind: str, verb: str) -> str:
    return f"import.{kind}.{verb}"


def register_kind(k: ImportKind) -> None:
    """登記匯入種類與它的五個命令。同名重複登記時取代原本的設定。"""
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
        ),
    )
    _KINDS[k.kind] = k


def get_kind(kind: str) -> ImportKind | None:
    return _KINDS.get(kind)


def info_out(k: ImportKind) -> dict[str, Any]:
    """匯入精靈選檔前要知道的：接受的副檔名與白話說明
    （例如「CSV、Excel（.xlsx） 或 文字檔（.txt）」）。"""
    text = reader.formats_label(k.extensions)
    return {
        "kind": k.kind,
        "label": k.label,
        "extensions": list(k.extensions),
        "formats_label": text,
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
