"""年結的 HTTP 路由（`/api/v1/accounting/years`），只在正式模式掛上（模組 `accounting`）。

讀取（`accounting:read`）：
- `GET /years` → 陣列（新的年度在前）`[{fiscal_year, fiscal_year_label, status, status_label,
  closed_at, retention: {vouchers_until, books_until}, archive_ready, archive_file_name}]`
  （`year.year_out`；`closed_at` 是 ISO 8601 UTC，保存期限是 `YYYY-MM-DD`）；
- `GET /years/{fy}` → 上面的欄位加上 `steps`（四步 WorkflowStep：`months`、`adjustments`、
  `preview`、`confirm`）、`preview: {columns, rows}`（結帳傳票預覽）、`ready`、`actions:
  [{verb: "close"|"reopen", label, hint?}]`。`close` 需要 `accounting:close` 且年度還沒年結，還不能
  年結時帶 `hint`；`reopen` 需要 `accounting:reopen` 且是最近一個已年結的年度；已年結但封存包
  檔案不見或與紀錄不符（`archive_ready` 為 false）時另有 `rebuild_archive`（`accounting:close`）。
  不認得的年度 404 `record_missing`；
- `GET /years/{fy}/archive.zip` → 年度封存包（`archive.package`）；還沒年結 404 `record_missing`。

寫入（沒有 `If-Match-Record`，回應 `{result: 年度}`）：
- `POST /years/{fy}/close {}`（`year.close`，`accounting:close`，「年結」）；
- `POST /years/{fy}/reopen {reason}`（`year.reopen`，`accounting:reopen`，「重新開啟年度」）；
- `POST /years/{fy}/rebuild_archive {}`（`year.rebuild_archive`，`accounting:close`，
  「重新產生封存包」）：只重做已年結年度的封存包，不動傳票。
"""

import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse

from src.core.problem import Problem
from src.modules.erp.accounting.closing import year
from src.modules.erp.common import master, routes
from src.platform import commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    raw_body,
)

MODULE = "accounting"
CLOSE = "year.close"
REOPEN = "year.reopen"
REBUILD = "year.rebuild_archive"

commands.register_production(
    MODULE,
    Command(CLOSE, "accounting:close", "transition", label=year.CLOSE_LABEL),
    Command(REOPEN, "accounting:reopen", "transition", label=year.REOPEN_LABEL),
    Command(REBUILD, "accounting:close", "transition", label=year.REBUILD_LABEL),
)

router = APIRouter(prefix="/api/v1/accounting/years")
Gate = Depends(commands.available(MODULE))
_FY_RE = re.compile(r"[0-9]{4}", re.ASCII)


def _fy(value: str) -> int:
    if _FY_RE.fullmatch(value) is None:
        raise Problem(404, "record_missing", "找不到這個會計年度")
    return int(value)


def _invalid(message: str = "欄位不正確") -> Problem:
    return Problem(422, "payload_invalid", message)


# --- 命令 -------------------------------------------------------------------------------------


def _close(ctx: CommandContext, body: dict[str, Any], fy: int) -> str:
    if body:
        raise _invalid()
    year.close(ctx, fy)
    return str(fy)


def _reopen(ctx: CommandContext, body: dict[str, Any], fy: int) -> str:
    if not set(body) <= {"reason"}:
        raise _invalid()
    year.reopen(ctx, fy, body.get("reason"))
    return str(fy)


def _add(verb: str, action: str, fn: Any) -> None:
    def endpoint(
        fy: str,
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
            master.require_module(ctx, MODULE)
            return fn(ctx, body, _fy(fy))

        return pipeline.mutate(request, raw, action=action, handler=handler, module=MODULE)

    router.add_api_route(f"/{{fy}}/{verb}", endpoint, methods=["POST"], name=action)


def _rebuild(ctx: CommandContext, body: dict[str, Any], fy: int) -> str:
    if body:
        raise _invalid()
    year.rebuild_archive(ctx, fy)
    return str(fy)


_add("close", CLOSE, _close)
_add("reopen", REOPEN, _reopen)
# 動詞與路徑相同（前端以 `/years/{fy}/{verb}` 送出）
_add("rebuild_archive", REBUILD, _rebuild)


# --- 讀取 -------------------------------------------------------------------------------------


@router.get("", dependencies=[Gate])
def list_years(
    ctx: CommandContext = Depends(company_read("accounting:read")),
) -> list[dict[str, Any]]:
    master.require_module(ctx, MODULE)
    company_id = ctx.require_workspace().id
    root = Path(ctx.settings.app.storage_dir)
    return [
        year.year_out(ctx.db, company_id, fy, root=root)
        for fy in year.list_years(ctx.db, company_id)
    ]


def _actions(
    ctx: CommandContext, data: dict[str, Any], views: list[year.StepView]
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    fy = data["fiscal_year"]
    if data["status"] == year.OPEN and routes.may_run(ctx, CLOSE):
        action: dict[str, Any] = {"verb": "close", "label": year.CLOSE_LABEL}
        hint = year.close_hint(views)
        if hint is not None:
            action["hint"] = hint
        out.append(action)
    if (
        data["status"] == year.CLOSED
        and routes.may_run(ctx, REOPEN)
        and year.latest_closed(ctx.db, ctx.require_workspace().id) == fy
    ):
        out.append({"verb": "reopen", "label": year.REOPEN_LABEL, "hint": year.REOPEN_HINT})
    if data["status"] == year.CLOSED and not data["archive_ready"] and routes.may_run(ctx, REBUILD):
        out.append(
            {"verb": "rebuild_archive", "label": year.REBUILD_LABEL, "hint": year.REBUILD_HINT}
        )
    return out


@router.get("/{fy}", dependencies=[Gate])
def read_year(fy: str, ctx: CommandContext = Depends(company_read("accounting:read"))) -> dict:
    master.require_module(ctx, MODULE)
    company_id = ctx.require_workspace().id
    fiscal_year = _fy(fy)
    if not year.known_year(ctx.db, company_id, fiscal_year):
        raise Problem(404, "record_missing", "找不到這個會計年度")
    data = year.year_out(ctx.db, company_id, fiscal_year, root=Path(ctx.settings.app.storage_dir))
    views = year.steps(ctx.db, company_id, fiscal_year)
    data["steps"] = [v.out() for v in views]
    data["preview"] = year.preview(ctx.db, company_id, fiscal_year)
    data["ready"] = data["status"] == year.OPEN and year.ready(views)
    data["actions"] = _actions(ctx, data, views)
    return data


@router.get("/{fy}/archive.zip", dependencies=[Gate])
def download_archive(
    fy: str, ctx: CommandContext = Depends(company_read("accounting:read"))
) -> FileResponse:
    from src.modules.erp.accounting.archive import package

    master.require_module(ctx, MODULE)
    return package.download(ctx, _fy(fy))
