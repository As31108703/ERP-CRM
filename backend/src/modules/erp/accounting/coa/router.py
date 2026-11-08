"""科目表與銀行帳戶的 HTTP 路由，只在正式模式掛上（模組 `accounting`）。

讀取（`accounting:read`）：
- `GET /api/v1/accounting/accounts?include_archived=` → `{items: [科目 + balance]}`
- `GET /api/v1/accounting/accounts/standard?q=` → `{items: [{code, name, level}]}`：官方表中
  尚未加入、可以直接記帳的科目；`q` 以 NFKC＋casefold 比對代碼或名稱
- `GET /api/v1/accounting/accounts/role-targets?role=` → `[{id, code, name}]`：角色可以移過去
  的科目（同類別、未封存；一般角色要可入帳，parent 角色要是母科目）
- `GET /api/v1/accounting/bank-accounts?include_archived=` → `{items: [...]}`（唯讀；
  `accounting:read`、`arap:read` 或 `expense:write` 任一個即可，收付款與費用的帳戶選單用；沒有
  `accounting:read` 時每列只有 `{id, display_name, bank_code}`，也不列封存的帳戶）

寫入（`accounting:settings`）：
- `POST /api/v1/accounting/accounts`：body 有 `template_code` 時是 `account.add_standard`，
  否則是 `account.create {parent_id, name, explanation?}`；回應另帶 `moved_roles`（自動移到
  新科目的角色；重送的請求為空清單）
- `PATCH …/accounts/{id}`（`account.update`）、`POST …/accounts/{id}/archive`
  （`account.archive`），需要 `If-Match-Record`
- `POST …/accounts/roles/{role}/move {to_account_id}`（`account.move_role`，不需要
  `If-Match-Record`）
- `POST …/bank-accounts`、`PATCH …/bank-accounts/{id}`、`POST …/bank-accounts/{id}/archive`
"""

import json
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request

from src.core.problem import Problem
from src.modules.erp.accounting.coa import bank_accounts, service
from src.modules.erp.common import master
from src.platform import commands, permissions
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import CommandPipeline, company_read, get_pipeline, raw_body

MODULE = "accounting"
SETTINGS = "accounting:settings"
CREATE = "account.create"
ADD_STANDARD = "account.add_standard"
MOVE_ROLE = "account.move_role"

commands.register_production(
    MODULE,
    Command(CREATE, SETTINGS, "create", label="新增子科目"),
    Command(ADD_STANDARD, SETTINGS, "create", label="加入標準科目"),
    Command("account.update", SETTINGS, "update", label="修改科目"),
    Command("account.archive", SETTINGS, "transition", label="封存科目"),
    Command(MOVE_ROLE, SETTINGS, "transition", label="移動科目角色"),
    Command("bank_account.create", SETTINGS, "create", label="新增銀行帳戶"),
    Command("bank_account.update", SETTINGS, "update", label="修改銀行帳戶"),
    Command("bank_account.archive", SETTINGS, "transition", label="封存銀行帳戶"),
)

router = APIRouter(prefix="/api/v1/accounting")
Gate = Depends(commands.available(MODULE))
ACCOUNTS = "/accounts"
BANKS = "/bank-accounts"


def _read(ctx: CommandContext) -> uuid.UUID:
    master.require_module(ctx, MODULE)
    return ctx.require_workspace().id


@router.get(ACCOUNTS, dependencies=[Gate])
def list_accounts(
    ctx: CommandContext = Depends(company_read("accounting:read")),
    include_archived: bool = False,
) -> dict[str, Any]:
    company_id = _read(ctx)
    amounts = service.balances(ctx.db, company_id)
    items = service.chart(ctx.db, company_id, include_archived=include_archived)
    for item in items:
        item["balance"] = amounts.get(uuid.UUID(item["id"]), 0)
    return {"items": items}


@router.get(f"{ACCOUNTS}/standard", dependencies=[Gate])
def list_standard(
    ctx: CommandContext = Depends(company_read("accounting:read")), q: str | None = None
) -> dict[str, Any]:
    company_id = _read(ctx)
    return {"items": service.standard_accounts(ctx.db, company_id, master.query_text(q))}


@router.get(f"{ACCOUNTS}/role-targets", dependencies=[Gate])
def list_role_targets(
    role: str, ctx: CommandContext = Depends(company_read("accounting:read"))
) -> list[dict[str, str]]:
    company_id = _read(ctx)
    return service.role_targets(ctx.db, company_id, role)


def _peek(raw: bytes) -> dict[str, Any] | None:
    try:
        body = json.loads(raw or b"null")
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


@router.post(ACCOUNTS)
def post_account(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> dict[str, Any]:
    peek = _peek(raw)
    action = ADD_STANDARD if peek is not None and "template_code" in peek else CREATE
    moved: list[str] = []

    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        run = service.add_standard if action == ADD_STANDARD else service.create_child
        result, moved_roles = run(ctx, body)
        moved[:] = moved_roles
        return result

    response = pipeline.mutate(request, raw, action=action, handler=handler, module=MODULE)
    return {**response, "moved_roles": moved}


@router.post(f"{ACCOUNTS}/roles/{{role}}/move")
def post_move_role(
    role: str,
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> dict[str, Any]:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        return service.move_role(ctx, body, role)

    return dict(pipeline.mutate(request, raw, action=MOVE_ROLE, handler=handler, module=MODULE))


for _path, _method, _action, _fn, _versioned in (
    (f"{ACCOUNTS}/{{rid}}", "PATCH", "account.update", service.update_account, True),
    (f"{ACCOUNTS}/{{rid}}/archive", "POST", "account.archive", service.archive_account, True),
    (BANKS, "POST", "bank_account.create", bank_accounts.create_bank, False),
    (f"{BANKS}/{{rid}}", "PATCH", "bank_account.update", bank_accounts.update_bank, True),
    (f"{BANKS}/{{rid}}/archive", "POST", "bank_account.archive", bank_accounts.archive_bank, True),
):
    master.add_command(
        router, _path, method=_method, action=_action, module=MODULE, fn=_fn, versioned=_versioned
    )


# 銀行帳戶清單（唯讀）也給收款、付款、費用、支票的帳戶選單用：有其中任一個權限就能讀
BANK_READERS = ("accounting:read", "arap:read", "expense:write")


@router.get(BANKS, dependencies=[Gate])
def list_bank_accounts(
    ctx: CommandContext = Depends(company_read("company:read")),
    include_archived: bool = False,
) -> dict[str, Any]:
    _read(ctx)
    if not any(permissions.has(ctx.roles, p) for p in BANK_READERS):
        raise Problem(403, "permission_denied", "您的角色沒有這項操作的權限")
    if permissions.has(ctx.roles, "accounting:read"):
        return bank_accounts.list_banks(ctx, include_archived=include_archived)
    # 只是帳戶選單：不給帳號、科目與開戶日（沒有 accounting:read 的人不需要，也不該看到）
    full = bank_accounts.list_banks(ctx, include_archived=False)
    return {
        "items": [
            {"id": b["id"], "display_name": b["display_name"], "bank_code": b["bank_code"]}
            for b in full["items"]
        ]
    }
