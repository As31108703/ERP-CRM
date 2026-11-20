"""搬遷種類共用的登記輔助：由欄位定義表（`fields.KINDS`）產生框架的 `ImportKind`。

每個搬遷種類（Task 4–6）只提供 `precheck`、`commit`（與選用的 `notices`），其餘一律由這裡依
`KindDef` 決定：模組 `migration`（平台功能，沒有 ModuleSpec；裁定 R-2）、上傳權限
`KindDef.permission`、讀取權限 `migration:read`、背景寫入、範本種類檢查
（`template_id_prefix = "{kind}@"`）、合計列、能不能部分匯入、確認後保留列（`created_ref`
追溯）、接受 `.csv`／`.xlsx`／`.xls`，以及問題說明（`messages.MESSAGES`）。

上傳參數（`params`）：
- 主檔（`existing="policy"`）：`{"existing_policy": "skip" | "update"}`，預設 `skip`，上傳後可以
  修改（`params_editable`）。
- 期初資料（`existing="error"`）與科目餘額（`"none"`）不提供「用檔案內容更新」：只接受空的
  參數或 `existing_policy = "skip"`，其他 422 `payload_invalid`。

種類的 `precheck`／`commit` 在背景寫入時以系統身分（代表按確認的人）執行：不要在裡面呼叫
`permissions.check`（框架已檢查確認的人仍有上傳權限）；使用者沒有取消略過的合計列也會交給
`commit`，種類要以 `RowCommitError` 拒絕（`is_total_row`）。
"""

from collections.abc import Callable
from typing import Any

from src.core.problem import Problem
from src.modules.migration import fields
from src.modules.migration.messages import MESSAGES
from src.platform.context import CommandContext
from src.platform.fileimport import kinds as fileimport
from src.platform.fileimport.kinds import ImportKind, NormalizedRow
from src.platform.fileimport.reader import Table

MODULE = "migration"
READ_PERMISSION = "migration:read"
EXTENSIONS = (".csv", ".xlsx", ".xls")
SKIP = "skip"
UPDATE = "update"
POLICIES = (SKIP, UPDATE)

Params = Callable[[CommandContext, dict[str, Any]], dict[str, Any]]


def _invalid(message: str = "參數不符") -> Problem:
    return Problem(422, "payload_invalid", message)


def params_for(kdef: fields.KindDef) -> Params:
    """種類的上傳參數檢查（見模組說明）。"""

    def check(_ctx: CommandContext, body: dict[str, Any]) -> dict[str, Any]:
        if set(body) - {"existing_policy"}:
            raise _invalid()
        policy = body.get("existing_policy", SKIP)
        if policy not in POLICIES:
            raise _invalid("已存在的資料只能選「略過」或「用檔案內容更新」")
        if kdef.existing != "policy":
            if policy != SKIP:
                raise _invalid(f"{kdef.label}不提供「用檔案內容更新」，要修改請作廢後重新匯入")
            return {}
        return {"existing_policy": policy}

    return check


def is_total_row(kind: str, values: dict[str, Any]) -> bool:
    """`values`（型別化或 JSON 的列值）是否為合計列（使用者取消略過後仍交給 commit 的列）。"""
    check = fields.total_row(kind)
    return check is not None and check(NormalizedRow(0, values, []))


def build(
    kdef: fields.KindDef,
    *,
    precheck: Callable[..., Any],
    commit: Callable[..., Any],
    notices: Callable[..., Any] | None = None,
    params: Params | None = None,
) -> ImportKind:
    """由欄位定義表產生框架的匯入種類（不登記）。"""
    return ImportKind(
        kind=kdef.kind,
        module=MODULE,
        permission=kdef.permission,
        read_permission=READ_PERMISSION,
        label=kdef.label,
        fields=kdef.field_defs(),
        max_rows=kdef.max_rows,
        params=params or params_for(kdef),
        precheck=precheck,
        commit=commit,
        messages=MESSAGES,
        background=True,
        template_id_prefix=fields.template_prefix(kdef.kind),
        total_row=fields.total_row(kdef.kind),
        allow_partial=kdef.allow_partial,
        params_editable=kdef.existing == "policy",
        retain_rows=True,
        notices=notices,
        extensions=EXTENSIONS,
        problem_template=_problem_template(kdef.kind),
    )


def _problem_template(kind: str) -> Callable[[CommandContext, Table, int], bytes | None]:
    """問題清單以這一版的空白範本為底（下拉選單、說明與範例頁照樣保留，T3 m4）：原檔是這一版的
    範本、欄位順序沒有改、表頭在第 1 列時才用；否則照框架的一般寫法。"""
    keys = [f.key for f in fields.KINDS[kind].fields]

    def build(ctx: CommandContext, table: Table, header_no: int) -> bytes | None:
        from src.modules.migration import templates

        if (
            header_no != 1
            or table.template_id != fields.template_id(kind)
            or table.field_keys != keys
        ):
            return None
        return templates.build_template(ctx, kind)

    return build


def register(
    kind: str,
    *,
    precheck: Callable[..., Any],
    commit: Callable[..., Any],
    notices: Callable[..., Any] | None = None,
    params: Params | None = None,
) -> ImportKind:
    """登記欄位定義表裡的一個搬遷種類，回傳登記的 `ImportKind`。"""
    k = build(fields.KINDS[kind], precheck=precheck, commit=commit, notices=notices, params=params)
    fileimport.register_kind(k)
    return k
