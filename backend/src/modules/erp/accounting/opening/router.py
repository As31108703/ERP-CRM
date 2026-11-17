"""期初餘額的 HTTP 路由，只在正式模式掛上（模組 `accounting`）。

讀取（`accounting:read`）：
- `GET /api/v1/accounting/opening` → `service.status` 加上 `actions: [{verb, label}]`（依狀態與
  權限：草稿 `save`／`post`／`skip`；沒有期初餘額 `save`／`post`；已過帳 `reverse`）；
- `GET …/opening/open-items` → `{items, create_actions}`（期初未沖項目）。每個項目的 `actions`：
  開帳傳票還沒過帳、項目還沒被沖過、而且能執行時有 `update_open_item`（修改）與
  `delete_open_item`（移除）；
  `create_actions` 是 `[{verb: "add_open_item", label}]`（開帳傳票還沒過帳、能執行時）。

寫入（`accounting:settings`）：
- `PATCH …/opening {lines: [{account_id, debit, credit}]}`（`acc_opening.save`，需要
  `If-Match-Record`）；
- `POST …/opening/post {suspense?}`（`acc_opening.post`）→ `{result: 開帳傳票 id}`；
- `POST …/opening/reverse {reason}`（`acc_opening.reverse`）→ `{result: 沖回傳票 id}`；
- `POST …/opening/skip {}`（`acc_opening.skip`）；
- `POST …/opening/open-items {side, party_id?, party_kind?, role?, doc_no, doc_date, due_date?,
  original_amount, open_amount, invoice_no?}`（`acc_opening.add_open_item`）→ `{result: 項目 id}`；
- `PATCH …/opening/open-items/{id}`（同新增的欄位，整份取代；`acc_opening.update_open_item`）、
  `DELETE …/opening/open-items/{id}`（`acc_opening.delete_open_item`，移除；命令類型是
  update）：開帳傳票已過帳 409
  `opening_posted`，已被沖過 409 `opening_item_matched`，被單據用過不能移除 409
  `opening_item_in_use`，不是這家公司的期初項目 404 `record_missing`。
"""

import uuid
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
    Command(f"{PREFIX}.update_open_item", SETTINGS, "update", label="修改期初未沖項目"),
    # 正式模式不提供刪除類型的命令：還沒過帳的期初未沖項目是期初草稿的一部分（就像草稿存檔
    # 整份取代一般列），移除它算修改期初草稿；稽核記下移除的內容
    Command(f"{PREFIX}.delete_open_item", SETTINGS, "update", label="移除期初未沖項目"),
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
ITEM_ACTION_LABELS = {
    "add_open_item": "新增期初未沖項目",
    "update_open_item": "修改",
    "delete_open_item": "移除",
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


def _item_args(body: dict[str, Any]) -> tuple[Any, ...]:
    if not set(body) <= ITEM_KEYS:
        raise _invalid("欄位不正確")
    due = body.get("due_date")
    return (
        body.get("side"),
        master.id_value(body.get("party_id"), "party_id", code="payload_invalid"),
        body.get("doc_no"),
        _day(body.get("doc_date"), "單據日期"),
        _day(due, "到期日") if due not in (None, "") else None,
        body.get("original_amount"),
        body.get("open_amount"),
        body.get("invoice_no"),
    )


def add_open_item(ctx: CommandContext, body: dict[str, Any], _v: int | None) -> str:
    args = _item_args(body)
    item_id = service.add_open_item(
        ctx, *args, party_kind=body.get("party_kind"), role=body.get("role")
    )
    return str(item_id)


def _item_id(rid: str) -> uuid.UUID:
    try:
        return uuid.UUID(rid)
    except ValueError:
        raise Problem(
            404, "record_missing", "找不到這個期初未沖項目，可能已被刪除或不屬於這家公司"
        ) from None


def update_open_item(ctx: CommandContext, body: dict[str, Any], rid: str) -> str:
    args = _item_args(body)
    item_id = _item_id(rid)
    service.update_open_item(
        ctx, item_id, *args, party_kind=body.get("party_kind"), role=body.get("role")
    )
    return str(item_id)


def delete_open_item(ctx: CommandContext, body: dict[str, Any], rid: str) -> str:
    if body:
        raise _invalid("欄位不正確")
    item_id = _item_id(rid)
    service.delete_open_item(ctx, item_id)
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

ItemFn = Callable[[CommandContext, dict[str, Any], str], str]


def _add_item(method: str, verb: str, fn: ItemFn) -> None:
    action = f"{PREFIX}.{verb}"

    def endpoint(
        rid: str,
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
            return fn(ctx, body, rid)

        return pipeline.mutate(request, raw, action=action, handler=handler, module=MODULE)

    router.add_api_route(f"{BASE}/open-items/{{rid}}", endpoint, methods=[method], name=action)


_add_item("PATCH", "update_open_item", update_open_item)
_add_item("DELETE", "delete_open_item", delete_open_item)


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
    company_id = ctx.require_workspace().id
    state, _voucher = service.state_of(ctx.db, company_id)
    editable = state != service.POSTED

    def allowed(verb: str) -> bool:
        return editable and routes.may_run(ctx, f"{PREFIX}.{verb}")

    items = service.open_items_out(ctx.db, company_id)
    for item in items:
        item["actions"] = [
            {"verb": verb, "label": ITEM_ACTION_LABELS[verb]}
            for verb in ("update_open_item", "delete_open_item")
            if allowed(verb) and not item["matched"]
        ]
    create = (
        [{"verb": "add_open_item", "label": ITEM_ACTION_LABELS["add_open_item"]}]
        if allowed("add_open_item")
        else []
    )
    return {"items": items, "create_actions": create}
