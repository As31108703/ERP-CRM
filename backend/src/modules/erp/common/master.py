"""主檔（商品、倉庫、供應商與交易資料、通路帳號）共用的小工具：資料列欄位宣告、
公司範圍的讀取與版本比對、欄位解析，以及一致的 HTTP 寫入路由。

- 資料列以 `(公司欄位, id)` 為主鍵；讀取一律帶公司，其他公司的資料視為不存在。
- 寫入走 `CommandPipeline.mutate`（鎖、成員、權限、模組閘都由管線負責）；`If-Match-Record`
  在 handler 內解析，排在身分與權限檢查之後。
"""

import re
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import DateTime
from sqlmodel import Field, SQLModel

from src.core.problem import Problem, ensure
from src.platform.context import CommandContext
from src.platform.pipeline import CommandPipeline, MutationResponse, get_pipeline, raw_body
from src.platform.records import RECORD_VERSION_HEADER, parse_id, parse_record_version

CURSOR_RE = re.compile(r"[0-9]{1,18}", re.ASCII)
Q_MAX = 100

# (ctx, body, 路徑上的 id 或 None, 紀錄版本或 None) → 命令結果（id）
CommandFn = Callable[[CommandContext, dict[str, Any], str | None, int | None], str]


def tz(*, nullable: bool) -> Any:
    """時間欄位（`timestamptz`），預設值 None 由呼叫端填入。"""
    return Field(
        default=None,
        sa_type=DateTime(timezone=True),  # type: ignore[call-overload]
        sa_column_kwargs={"nullable": nullable},
    )


def fields_invalid(message: str = "欄位不符") -> Problem:
    return Problem(422, "fields_invalid", message)


def only_keys(body: dict[str, Any], allowed: frozenset[str] | set[str]) -> None:
    """body 只能有 `allowed` 中的欄位，否則 422 fields_invalid。"""
    ensure(set(body) <= allowed, 422, "fields_invalid", "欄位不符")


def text_value(
    value: object,
    *,
    field: str,
    max_len: int,
    required: bool = False,
    code: str = "fields_invalid",
) -> str | None:
    """去除前後空白；空字串視為沒填（None）。必填卻沒填、不是字串或過長時 422 `code`。"""
    if value is None:
        text = ""
    elif isinstance(value, str):
        text = value.strip()
    else:
        raise Problem(422, code, "欄位格式不正確", detail={"field": field})
    if text == "":
        if required:
            raise Problem(422, code, "這個欄位必填", detail={"field": field})
        return None
    if len(text) > max_len or "\x00" in text:
        raise Problem(422, code, "文字過長", detail={"field": field})
    return text


def bool_value(value: object, field: str) -> bool:
    if not isinstance(value, bool):
        raise Problem(422, "fields_invalid", "欄位格式不正確", detail={"field": field})
    return value


def int_value(
    value: object, field: str, *, min_: int, max_: int, code: str = "fields_invalid"
) -> int:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not min_ <= value <= max_:
        raise Problem(422, code, "數字不在允許的範圍", detail={"field": field})
    return value


def id_value(value: object, field: str, code: str = "fields_invalid") -> uuid.UUID | None:
    """空值回 None；不是 UUID 時 422 `code`。"""
    if value is None or value == "":
        return None
    parsed = parse_id(value)
    if parsed is None:
        raise Problem(422, code, "識別碼格式不正確", detail={"field": field})
    return parsed


def load_row[T: SQLModel](
    ctx: CommandContext,
    model: type[T],
    key: dict[str, Any],
    row_id: object,
    missing: Problem,
    *,
    id_field: str = "id",
    expect_version: int | None = None,
) -> T:
    """公司範圍內的資料列；不存在或屬於其他公司時拋出 `missing`。

    `key` 是主鍵中公司的欄位（例如 `{"workspace_id": 公司 id}`）。`expect_version`
    （`If-Match-Record`）時加列鎖並重新讀取，版本不符 409 record_stale。"""
    parsed = parse_id(row_id)
    if parsed is None:
        raise missing
    locked = expect_version is not None
    row = ctx.db.get(
        model,
        {**key, id_field: parsed},
        with_for_update=locked or None,
        populate_existing=locked,
    )
    if row is None:
        raise missing
    if expect_version is not None and row.row_version != expect_version:  # type: ignore[attr-defined]
        raise stale(row.row_version)  # type: ignore[attr-defined]
    return row


def stale(current: int) -> Problem:
    return Problem(
        409,
        "record_stale",
        "這筆資料剛被別人修改，請重新整理後再改",
        detail={"current_version": current},
    )


def require_module(ctx: CommandContext, module: str) -> None:
    company = ctx.require_workspace()
    ensure(module in company.modules, 403, "module_disabled", "模組未啟用")


def cursor_value(cursor: str | None) -> int | None:
    if not cursor:
        return None
    ensure(CURSOR_RE.fullmatch(cursor) is not None, 422, "query_invalid", "查詢條件不正確")
    return int(cursor)


def escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def query_text(q: str | None) -> str | None:
    if q is None or q.strip() == "":
        return None
    ensure(len(q) <= Q_MAX and "\x00" not in q, 422, "query_invalid", "查詢條件不正確")
    return q.strip()


def add_command(
    router: APIRouter,
    path: str,
    *,
    method: str,
    action: str,
    module: str,
    fn: CommandFn,
    versioned: bool,
) -> None:
    """掛上一個寫入路由。路徑上的 id 參數一律叫 `rid`；`versioned` 時在 handler 內解析
    `If-Match-Record`（缺少或格式不對 428 record_version_required）。"""

    def endpoint(
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        header = request.headers.get(RECORD_VERSION_HEADER)
        rid = request.path_params.get("rid")

        def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
            version = parse_record_version(header) if versioned else None
            return fn(ctx, body, rid, version)

        return pipeline.mutate(request, raw, action=action, handler=handler, module=module)

    router.add_api_route(path, endpoint, methods=[method], name=action)


def now_fields(ctx: CommandContext) -> dict[str, datetime]:
    return {"created_at": ctx.now, "updated_at": ctx.now}
