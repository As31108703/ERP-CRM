"""費用單的 HTTP 路由（`/api/v1/accounting/…`），只在正式模式掛上（模組 `accounting`）。

讀取與寫入都要 `expense:write`（每個角色都能登記費用，例如倉管付了運費）；沒有 `accounting:read`
時只看得到自己建立的費用單，動別人建立的要 `accounting:write`（`expenses.visible`／`manageable`，
Ruling FINAL-I2-expense）：
- `GET /expenses?status=&q=&from=&to=&cursor=&limit=` → `{items, next_cursor, create_actions}`；
- `GET /expenses/{id}` → 明細，動作依目前身分過濾（`routes.gate_actions`）；
- `POST /expenses`、`PATCH /expenses/{id}`（草稿，需要 `If-Match-Record`）、
  `POST /expenses/{id}/post|void`（需要 `If-Match-Record`）；
- `GET /expense-categories` → `[{account_id, code, label, explanation, recent, hint}]`。
"""

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from src.modules.erp.accounting.expense import expenses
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
from src.platform.records import RECORD_VERSION_HEADER, parse_record_version

MODULE = "accounting"
WRITE = "expense:write"
NEW_PATH = "/erp/money/expenses/new"

commands.register_production(
    MODULE,
    Command(f"{expenses.PREFIX}.create", WRITE, "create", label="新增費用"),
    Command(f"{expenses.PREFIX}.update", WRITE, "update", label="修改費用"),
    Command(f"{expenses.PREFIX}.post", WRITE, "transition", label="確認費用"),
    Command(f"{expenses.PREFIX}.void", WRITE, "transition", label="作廢費用"),
)

router = APIRouter(prefix="/api/v1/accounting")
Gate = Depends(commands.available(MODULE))
Read = Depends(company_read(WRITE))

RESOURCE = routes.DocResource(
    base="/expenses",
    action_prefix=expenses.PREFIX,
    module=MODULE,
    read_permission=WRITE,
    model=expenses.ExpenseRow,
    create=expenses.create,
    update=expenses.update,
    verbs={
        "post": (f"{expenses.PREFIX}.post", expenses.post),
        "void": (f"{expenses.PREFIX}.void", expenses.void),
    },
    out=expenses.out,
    summary=expenses.summary,
    scope=expenses.scope,
    visible=expenses.visible,
)


@router.get("/expense-categories", dependencies=[Gate])
def expense_categories(ctx: CommandContext = Read) -> list[dict[str, Any]]:
    master.require_module(ctx, MODULE)
    return expenses.categories(ctx)


@router.get("/expenses", dependencies=[Gate])
def list_expenses(
    ctx: CommandContext = Read,
    status: str | None = None,
    q: str | None = None,
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> dict[str, Any]:
    out = routes.list_docs(
        ctx, RESOURCE, status=status, q=q, start=from_, end=to, cursor=cursor, limit=limit
    )
    actions = []
    if routes.may_run(ctx, f"{expenses.PREFIX}.create"):
        actions.append({"verb": "create", "label": "新增費用", "to": NEW_PATH})
    return {**out, "create_actions": actions}


@router.get("/expenses/{doc_id}", dependencies=[Gate])
def read_expense(doc_id: str, ctx: CommandContext = Read) -> dict[str, Any]:
    return routes.read_doc(ctx, RESOURCE, doc_id)


@router.post("/expenses")
def create_expense(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    return pipeline.mutate(
        request, raw, action=f"{expenses.PREFIX}.create", handler=expenses.create, module=MODULE
    )


def _versioned(action: str, fn: routes.VerbFn) -> Callable[..., MutationResponse]:
    def endpoint(
        doc_id: str,
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        header = request.headers.get(RECORD_VERSION_HEADER)

        def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
            return fn(ctx, body, doc_id, parse_record_version(header))

        return pipeline.mutate(request, raw, action=action, handler=handler, module=MODULE)

    return endpoint


router.add_api_route(
    "/expenses/{doc_id}",
    _versioned(f"{expenses.PREFIX}.update", expenses.update),
    methods=["PATCH"],
    name="update_expense",
)
for _verb, (_action, _fn) in RESOURCE.verbs.items():
    router.add_api_route(
        f"/expenses/{{doc_id}}/{_verb}",
        _versioned(_action, _fn),
        methods=["POST"],
        name=f"{_verb}_expense",
    )
