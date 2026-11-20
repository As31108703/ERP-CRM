"""所有正式版單據一致的 HTTP 形狀（子專案 2 §5.2）。

`mount(router, DocResource(...))` 產生：
- `GET {base}?status=&q=&from=&to=&cursor=&limit=` → `{items: [summary], next_cursor}`
  （`limit` 1–200，預設 50，依 `doc_date DESC, seq DESC`；`q` 比對單號與備註）；每列補上
  `status_label`（單據表登記的狀態名稱，`register_doc_table(status_labels=...)`）
- `GET {base}/{id}` → `out`，另補上 `status_label`、`secondary_actions`（沒有時空陣列），並依目前
  身分過濾動作（`gate_actions`）：`next_action`、`secondary_actions`、`void.alternative` 只留目前
  身分能執行的命令（命令宣告的權限與模組）；不能作廢時 `void.allowed` 為 false
- `POST {base}`（action `{prefix}.create`）
- `PATCH {base}/{id}`（action `{prefix}.update`，需要 `If-Match-Record`）
- `POST {base}/{id}/{verb}`（action 為 `verbs[verb][0]`，需要 `If-Match-Record`）

清單與明細的路由樣板登記為稽核目標（`audit.register_route_target`，目標種類是命令前綴，明細另以
單號為白話識別）：平台支援人員每次查看都寫一筆 `support.viewed`（子專案 6 Task 12）。

寫入走 `CommandPipeline.mutate`（模組閘 `module`、body 上限約 1 MiB，R-F18）；
`If-Match-Record` 在 handler 內解析，排在身分與權限檢查之後。
正式版 handler 不使用 `records.command`／`precheck`（它拒絕 `bank` 欄位、只接受整數數量）。
"""

import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import or_, select, tuple_
from sqlmodel import Session

from src.core.problem import Problem, ensure
from src.modules.erp.common import docs
from src.platform import audit, commands, permissions
from src.platform.context import CommandContext
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    raw_body,
)
from src.platform.records import RECORD_VERSION_HEADER, parse_record_version

DOC_BODY_LIMIT = 1024 * 1024
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
Q_MAX = 100

CreateFn = Callable[[CommandContext, dict[str, Any]], str]
# (ctx, payload, 單據 id, 紀錄版本) → 單據 id
VerbFn = Callable[[CommandContext, dict[str, Any], str, int], str]

_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)
_CURSOR_RE = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})\.([0-9]{1,18})", re.ASCII)
_LIMIT_RE = re.compile(r"[0-9]{1,3}", re.ASCII)


@dataclass(frozen=True)
class DocResource:
    base: str
    action_prefix: str
    module: str
    read_permission: str
    model: type[Any]
    create: CreateFn
    update: VerbFn
    # 動作（網址最後一段）→ (action, handler)，例如 `{"post": ("po.post", post)}`
    verbs: dict[str, tuple[str, VerbFn]]
    # 單據明細（共同鍵見 `docs.header_out`）與清單摘要
    # `{id, doc_no, doc_date, status, party_name, total, row_version}`
    out: Callable[[CommandContext, Any], dict[str, Any]]
    summary: Callable[[CommandContext, Any], dict[str, Any]]
    body_limit: int = DOC_BODY_LIMIT
    # 依目前身分縮小範圍（例如費用單沒有 `accounting:read` 時只看自己建立的）：清單的查詢條件與
    # 明細的可見判斷；看不到的明細與不存在一樣 404 doc_missing
    scope: Callable[[CommandContext, Any], Any] | None = None
    visible: Callable[[CommandContext, Any], bool] | None = None
    # 清單的一頁算摘要之前先一次查好整頁要用的資料（例如個資的限制顯示），避免逐列查詢
    prefetch: Callable[[CommandContext, list[Any]], None] | None = None


def _query_invalid() -> Problem:
    return Problem(422, "query_invalid", "查詢條件不正確")


def parse_date(value: object, code: str = "date_invalid", message: str = "日期格式不正確") -> date:
    """`YYYY-MM-DD`（只接受 ASCII 數字）；不合法時 422 `code`。"""
    if not isinstance(value, str) or _DATE_RE.fullmatch(value) is None:
        raise Problem(422, code, message)
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise Problem(422, code, message) from None


def _query_date(value: str | None) -> date | None:
    if value is None or value == "":
        return None
    return parse_date(value, "query_invalid", "查詢條件不正確")


def _limit(value: str | None) -> int:
    if value is None or value == "":
        return DEFAULT_LIMIT
    if _LIMIT_RE.fullmatch(value) is None or not 1 <= int(value) <= MAX_LIMIT:
        raise _query_invalid()
    return int(value)


def encode_cursor(doc: Any) -> str:
    return f"{doc.doc_date.isoformat()}.{doc.seq}"


def decode_cursor(value: str) -> tuple[date, int]:
    m = _CURSOR_RE.fullmatch(value)
    if m is None:
        raise _query_invalid()
    try:
        return date.fromisoformat(m.group(1)), int(m.group(2))
    except ValueError:
        raise _query_invalid() from None


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def list_docs(
    ctx: CommandContext,
    res: DocResource,
    *,
    status: str | None,
    q: str | None,
    start: str | None,
    end: str | None,
    cursor: str | None,
    limit: str | None,
) -> dict[str, Any]:
    company = ctx.require_workspace()
    ensure(res.module in company.modules, 403, "module_disabled", "模組未啟用")
    model = res.model
    n = _limit(limit)
    stmt = select(model).where(model.workspace_id == company.id)
    if res.scope is not None:
        stmt = res.scope(ctx, stmt)
    if status:
        stmt = stmt.where(model.status == status)
    if q:
        ensure(len(q) <= Q_MAX, 422, "query_invalid", "查詢條件不正確")
        pattern = f"%{_escape_like(q.strip())}%"
        stmt = stmt.where(
            or_(model.doc_no.ilike(pattern, escape="\\"), model.notes.ilike(pattern, escape="\\"))
        )
    if (since := _query_date(start)) is not None:
        stmt = stmt.where(model.doc_date >= since)
    if (until := _query_date(end)) is not None:
        stmt = stmt.where(model.doc_date <= until)
    if cursor:
        cursor_date, cursor_seq = decode_cursor(cursor)
        stmt = stmt.where(tuple_(model.doc_date, model.seq) < tuple_(cursor_date, cursor_seq))
    stmt = stmt.order_by(model.doc_date.desc(), model.seq.desc()).limit(n + 1)
    rows = list(ctx.db.execute(stmt).scalars())
    more = len(rows) > n
    rows = rows[:n]
    if res.prefetch is not None:
        res.prefetch(ctx, rows)
    return {
        "items": [_with_status_label(res, res.summary(ctx, row)) for row in rows],
        "next_cursor": encode_cursor(rows[-1]) if more else None,
    }


def _with_status_label(res: DocResource, data: dict[str, Any]) -> dict[str, Any]:
    """補上 `status_label`（單據自己已給的不改，例如報價單依顯示狀態算出的）。"""
    labels = docs.table_of(res.model).status_labels
    data.setdefault("status_label", labels.get(data["status"], data["status"]))
    return data


def may_run(ctx: CommandContext, action: str) -> bool:
    """目前身分能否執行這個命令：命令已宣告、所屬模組已啟用、有效角色有命令宣告的權限。"""
    try:
        module = commands.module_of(action)
        permission = commands.get(action).permission
    except KeyError:
        return False
    company = ctx.require_workspace()
    return module in company.modules and permissions.has(ctx.roles, permission)


def _alternative_action(prefix: str, alternative: dict[str, Any]) -> str | None:
    """`void.alternative` 對應的命令：有 `kind` 時是那種單據的 `create`（或指定的動作），
    沒有 `kind` 時是這張單據的 `verb`；兩者都沒有時只是說明，沒有命令。"""
    kind, verb = alternative.get("kind"), alternative.get("verb")
    if kind is not None:
        try:
            table = docs.doc_table(kind)
        except KeyError:
            return None  # 沒有登記的單據種類：只是說明，照原樣保留
        return f"{table.action_prefix}.{verb or 'create'}"
    if verb is not None:
        return f"{prefix}.{verb}"
    return None


def gate_actions(
    ctx: CommandContext, res: DocResource | str, data: dict[str, Any]
) -> dict[str, Any]:
    """只留下目前身分能執行的動作（前端只依有沒有動作顯示按鈕，不另外對照權限）。

    `res` 是單據資源，或不是單據的資料（例如 BOM）的命令前綴。"""
    prefix = res if isinstance(res, str) else res.action_prefix
    action = data.get("next_action")
    if action is not None and not may_run(ctx, f"{prefix}.{action['verb']}"):
        data["next_action"] = None
    data["secondary_actions"] = [
        a for a in data.get("secondary_actions") or [] if may_run(ctx, f"{prefix}.{a['verb']}")
    ]
    void = data.get("void")
    if void is not None:
        void = dict(void)
        if void.get("allowed") and not may_run(ctx, f"{prefix}.void"):
            void["allowed"] = False
        alternative = void.get("alternative")
        if alternative is not None:
            target = _alternative_action(prefix, alternative)
            if target is not None and not may_run(ctx, target):
                void["alternative"] = None
        data["void"] = void
    return data


def read_doc(ctx: CommandContext, res: DocResource, doc_id: str) -> dict[str, Any]:
    company = ctx.require_workspace()
    ensure(res.module in company.modules, 403, "module_disabled", "模組未啟用")
    row = docs.load(ctx, res.model, doc_id)
    if res.visible is not None and not res.visible(ctx, row):
        raise docs.doc_missing()
    data = res.out(ctx, row)
    return gate_actions(ctx, res, _with_status_label(res, data))


def _doc_no(model: type[Any]) -> audit.Describe:
    """稽核目標的白話識別：這家公司這張單據的單號；id 不合法或不存在時 None。"""

    def describe(db: Session, company_id: uuid.UUID, target_id: str) -> str | None:
        try:
            key = uuid.UUID(target_id)
        except ValueError:
            return None
        stmt = select(model.doc_no).where(model.workspace_id == company_id, model.id == key)
        return db.execute(stmt).scalar()

    return describe


def mount(router: APIRouter, res: DocResource) -> None:
    """在 `router` 掛上單據的清單、明細、建立、修改與狀態轉換路由。"""
    base = f"{router.prefix}{res.base}"
    audit.register_route_target(base, res.action_prefix)
    audit.register_route_target(
        f"{base}/{{doc_id}}", res.action_prefix, "doc_id", describe=_doc_no(res.model)
    )
    Read = Depends(company_read(res.read_permission))
    Pipeline = Depends(get_pipeline)
    Raw = Depends(raw_body)
    gate = [Depends(commands.available(res.module))]
    name = res.action_prefix

    def list_endpoint(
        ctx: CommandContext = Read,
        status: str | None = None,
        q: str | None = None,
        from_: str | None = Query(None, alias="from"),
        to: str | None = None,
        cursor: str | None = None,
        limit: str | None = None,
    ) -> dict[str, Any]:
        return list_docs(
            ctx, res, status=status, q=q, start=from_, end=to, cursor=cursor, limit=limit
        )

    def read_endpoint(doc_id: str, ctx: CommandContext = Read) -> dict[str, Any]:
        return read_doc(ctx, res, doc_id)

    def create_endpoint(
        request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
    ) -> MutationResponse:
        return pipeline.mutate(
            request,
            raw,
            action=f"{res.action_prefix}.create",
            handler=res.create,
            module=res.module,
            body_limit=res.body_limit,
        )

    def versioned(action: str, fn: VerbFn) -> Callable[..., MutationResponse]:
        def endpoint(
            doc_id: str, request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
        ) -> MutationResponse:
            header = request.headers.get(RECORD_VERSION_HEADER)

            def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
                return fn(ctx, body, doc_id, parse_record_version(header))

            return pipeline.mutate(
                request,
                raw,
                action=action,
                handler=handler,
                module=res.module,
                body_limit=res.body_limit,
            )

        return endpoint

    router.add_api_route(
        res.base, list_endpoint, methods=["GET"], name=f"list_{name}", dependencies=gate
    )
    router.add_api_route(
        f"{res.base}/{{doc_id}}",
        read_endpoint,
        methods=["GET"],
        name=f"read_{name}",
        dependencies=gate,
    )
    router.add_api_route(res.base, create_endpoint, methods=["POST"], name=f"create_{name}")
    router.add_api_route(
        f"{res.base}/{{doc_id}}",
        versioned(f"{res.action_prefix}.update", res.update),
        methods=["PATCH"],
        name=f"update_{name}",
    )
    for verb, (action, fn) in res.verbs.items():
        router.add_api_route(
            f"{res.base}/{{doc_id}}/{verb}",
            versioned(action, fn),
            methods=["POST"],
            name=f"{verb}_{name}",
        )
