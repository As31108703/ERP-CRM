"""期初餘額的 HTTP 路由，只在正式模式掛上（模組 `accounting`）。

讀取（`accounting:read`）：
- `GET /api/v1/accounting/opening` → `service.status` 加上 `actions: [{verb, label}]`（依狀態與
  權限：草稿 `save`／`post`／`skip`；沒有期初餘額 `save`／`post`；已過帳 `reverse`）；
- `GET …/opening/open-items` → `{items}`（期初未沖項目）。

寫入（`accounting:settings`）：
- `PATCH …/opening {lines: [{account_id, debit, credit}]}`（`acc_opening.save`，需要
  `If-Match-Record`）；
- `POST …/opening/post {suspense?}`（`acc_opening.post`）→ `{result: 開帳傳票 id}`；
- `POST …/opening/reverse {reason}`（`acc_opening.reverse`）→ `{result: 沖回傳票 id}`；
- `POST …/opening/skip {}`（`acc_opening.skip`）；
- `POST …/opening/open-items {side, party_id?, party_kind?, role?, doc_no, doc_date, due_date?,
  original_amount, open_amount, invoice_no?}`（`acc_opening.add_open_item`）→ `{result: 項目 id}`。
"""

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, Request

from src.core.problem import Problem
from src.modules.erp.accounting.opening import service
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
SETTINGS = "accounting:settings"
PREFIX = "acc_opening"
BASE = "/opening"

commands.register_production(
    MODULE,
    Command(f"{PREFIX}.save", SETTINGS, "update", label="儲存期初餘額"),
    Command(f"{PREFIX}.post", SETTINGS, "transition", label="過帳開帳傳票"),
    Command(f"{PREFIX}.reverse", SETTINGS, "transition", label="沖回開帳傳票"),
    Command(f"{PREFIX}.add_open_item", SETTINGS, "create", label="新增期初未沖項目"),
    Command(f"{PREFIX}.skip", SETTINGS, "transition", label="沒有期初餘額"),
)

router = APIRouter(prefix="/api/v1/accounting")
Gate = Depends(commands.available(MODULE))

ACTION_LABELS = {
    "save": "儲存期初餘額",
    "post": "儲存並過帳開帳傳票",
    "skip": "從今天開始，沒有期初餘額",
    "reverse": "沖回開帳傳票",
}
STATE_VERBS = {
    service.DRAFT: ("save", "post", "skip"),
    service.SKIPPED: ("save", "post"),
    service.POSTED: ("reverse",),
}
ITEM_KEYS = frozenset(
    {
        "side",
        "party_id",
        "party_kind",
        "role",
        "doc_no",
        "doc_date",
        "due_date",
        "original_amount",
        "open_amount",
        "invoice_no",
    }
)


def _invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


# --- 命令 -------------------------------------------------------------------------------------


def _lines(raw: object) -> list[service.OpeningLineIn]:
    if not isinstance(raw, list):
        raise _invalid("期初餘額的格式不正確")
    out: list[service.OpeningLineIn] = []
    for n, item in enumerate(raw, start=1):
        if not isinstance(item, dict) or not set(item) <= {"account_id", "debit", "credit"}:
            raise _invalid(f"第 {n} 列的欄位不正確")
        account_id = master.id_value(item.get("account_id"), "account_id", code="payload_invalid")
        if account_id is None:
            raise _invalid(f"第 {n} 列還沒選科目")
        out.append(
            service.OpeningLineIn(
                account_id=account_id, debit=item.get("debit", 0), credit=item.get("credit", 0)
            )
        )
    return out


def save(ctx: CommandContext, body: dict[str, Any], version: int | None) -> str:
    if set(body) != {"lines"}:
        raise _invalid("請送出期初餘額的明細（lines）")
    service.save(ctx, _lines(body["lines"]), expect_version=version)
    return str(ctx.require_workspace().id)


def post(ctx: CommandContext, body: dict[str, Any], _v: int | None) -> str:
    if not set(body) <= {"suspense"}:
        raise _invalid("欄位不正確")
    suspense = body.get("suspense", False)
    if not isinstance(suspense, bool):
        raise _invalid("是否把差額記到期初待確認只能選是或否")
    return str(service.post(ctx, suspense=suspense))


def reverse(ctx: CommandContext, body: dict[str, Any], _v: int | None) -> str:
    if not set(body) <= {"reason"}:
        raise _invalid("欄位不正確")
    return str(service.reverse(ctx, body.get("reason")))  # type: ignore[arg-type]


def skip(ctx: CommandContext, body: dict[str, Any], _v: int | None) -> str:
    if body:
        raise _invalid("欄位不正確")
    service.skip(ctx)
    return str(ctx.require_workspace().id)


def _day(value: object, what: str) -> Any:
    return routes.parse_date(value, "payload_invalid", f"{what}格式不正確，例如 2026-10-15")


def add_open_item(ctx: CommandContext, body: dict[str, Any], _v: int | None) -> str:
    if not set(body) <= ITEM_KEYS:
        raise _invalid("欄位不正確")
    due = body.get("due_date")
    item_id = service.add_open_item(
        ctx,
        body.get("side"),  # type: ignore[arg-type]
        master.id_value(body.get("party_id"), "party_id", code="payload_invalid"),
        body.get("doc_no"),  # type: ignore[arg-type]
        _day(body.get("doc_date"), "單據日期"),
        _day(due, "到期日") if due not in (None, "") else None,
        body.get("original_amount"),  # type: ignore[arg-type]
        body.get("open_amount"),  # type: ignore[arg-type]
        body.get("invoice_no"),
        party_kind=body.get("party_kind"),
        role=body.get("role"),
    )
    return str(item_id)


CommandFn = Callable[[CommandContext, dict[str, Any], int | None], str]


def _add(path: str, method: str, verb: str, fn: CommandFn, *, version: bool) -> None:
    action = f"{PREFIX}.{verb}"

    def endpoint(
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        header = request.headers.get(RECORD_VERSION_HEADER)

        def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
            return fn(ctx, body, parse_record_version(header) if version else None)

        return pipeline.mutate(request, raw, action=action, handler=handler, module=MODULE)

    router.add_api_route(path, endpoint, methods=[method], name=action)


_add(BASE, "PATCH", "save", save, version=True)
_add(f"{BASE}/post", "POST", "post", post, version=False)
_add(f"{BASE}/reverse", "POST", "reverse", reverse, version=False)
_add(f"{BASE}/skip", "POST", "skip", skip, version=False)
_add(f"{BASE}/open-items", "POST", "add_open_item", add_open_item, version=False)


# --- 讀取 -------------------------------------------------------------------------------------


@router.get(BASE, dependencies=[Gate])
def read_opening(ctx: CommandContext = Depends(company_read("accounting:read"))) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    data = service.status(ctx.db, ctx.require_workspace().id)
    data["actions"] = [
        {"verb": verb, "label": ACTION_LABELS[verb]}
        for verb in STATE_VERBS[data["state"]]
        if routes.may_run(ctx, f"{PREFIX}.{verb}")
    ]
    return data


@router.get(f"{BASE}/open-items", dependencies=[Gate])
def list_open_items(
    ctx: CommandContext = Depends(company_read("accounting:read")),
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return {"items": service.open_items_out(ctx.db, ctx.require_workspace().id)}
