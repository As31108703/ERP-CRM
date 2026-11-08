"""應收應付的 HTTP 路由（`/api/v1/accounting/…`），只在正式模式掛上（模組 `accounting`）。

讀取要 `arap:read`；供應商那一邊（付款單、開出的票、應付帳齡與對帳單、應付預測、供應商的往來
餘額、應付的未沖項目、供應商的沖帳單）另外要 `purchasing:read`（T11-I2 裁決：業務看不到
我們欠供應商的錢）。
- 單據（收款 `/receipts`、付款 `/payments`、沖帳 `/settlements`）：`GET {base}?status=&q=&from=&to=
  &cursor=&limit=` → `{items, next_cursor, create_actions}`；`GET {base}/{id}` → 明細，動作依
  目前身分過濾（`routes.gate_actions`）；`POST {base}`、`PATCH {base}/{id}`（收付款草稿）、
  `POST {base}/{id}/{verb}`（需要 `If-Match-Record`）；
- `POST /bad-debts {open_item_ids, doc_date, reason, attachment_ids?}`（`bad_debt.write_off`）→
  `{result: 沖帳單 id}`；
- `GET /checks?status=&due_before=`；`POST /checks/{id}/clear|bounce`（需要 `If-Match-Record`）；
- `GET /open-items?side=&party_kind=&party_id=&status=`、`GET /open-items/suggest?side=&party_kind=
  &party_id=&amount=&fee=[&allocated=][&method=]`（`party_kind=none` 是沒有往來對象的項目）；
- `GET /ar/aging?as_of=&group=party`、`/ap/aging`、`/ap/forecast?days=30`、
  `/ar/statement?party_kind=&party_id=&from=&to=`、`/ap/statement`（沒有 `from`／`to` 時
  從開帳日到今天；加 `format=xlsx|pdf` 下載對帳單檔案）；
- `GET /balances/views` → `[{key, label}]`：這個人可以看的欠款頁籤；
- `GET /party-balance?party_kind=&party_id=` → `{receivable, payable, advance, prepaid, overdue}`。
"""

import re
import uuid
from collections.abc import Callable
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import or_, select, tuple_

from src.core import clock
from src.core.problem import Problem, ensure
from src.modules.erp.accounting.arap import (
    bad_debt,
    checks,
    payments,
    receipts,
    reports,
    settlements,
    suggest,
)
from src.modules.erp.accounting.arap import common as arap_common
from src.modules.erp.accounting.ledger import export as ledger_export
from src.modules.erp.accounting.voucher import display
from src.modules.erp.accounting.voucher import open_items as core
from src.modules.erp.accounting.voucher import service as voucher_service
from src.modules.erp.common import docs, master, routes
from src.modules.erp.common.settings import opening_date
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
READ = "arap:read"
WRITE = "arap:write"

commands.register_production(
    MODULE,
    Command("cash_receipt.create", WRITE, "create", label="新增收款單"),
    Command("cash_receipt.update", WRITE, "update", label="修改收款單"),
    Command("cash_receipt.post", WRITE, "transition", label="確認收款"),
    Command("cash_receipt.void", WRITE, "transition", label="作廢收款單"),
    Command("cash_payment.create", WRITE, "create", label="新增付款單"),
    Command("cash_payment.update", WRITE, "update", label="修改付款單"),
    Command("cash_payment.post", WRITE, "transition", label="確認付款"),
    Command("cash_payment.void", WRITE, "transition", label="作廢付款單"),
    Command("settlement.create", WRITE, "create", label="沖帳"),
    Command("settlement.void", WRITE, "transition", label="取消沖帳"),
    Command("check_note.clear", WRITE, "transition", label="支票兌現"),
    Command("check_note.bounce", WRITE, "transition", label="支票退票"),
    Command("bad_debt.write_off", WRITE, "transition", label="沖銷呆帳"),
)

router = APIRouter(prefix="/api/v1/accounting")
Gate = Depends(commands.available(MODULE))
Read = Depends(company_read(READ))

_LIMIT_RE = re.compile(r"[0-9]{1,3}", re.ASCII)
_INT_RE = re.compile(r"[0-9]{1,15}", re.ASCII)


# --- 權限與查詢參數 ---------------------------------------------------------------------------


def _ready(ctx: CommandContext) -> uuid.UUID:
    master.require_module(ctx, MODULE)
    return ctx.require_workspace().id


sees_suppliers = arap_common.sees_suppliers
require_suppliers = arap_common.require_suppliers


def _query_invalid() -> Problem:
    return Problem(422, "query_invalid", "查詢條件不正確")


def _date(value: str | None) -> date | None:
    if value is None or value == "":
        return None
    return routes.parse_date(value, "query_invalid", "查詢條件不正確")


def _int(value: str | None) -> int | None:
    if value is None or value == "":
        return None
    if _INT_RE.fullmatch(value) is None:
        raise _query_invalid()
    return int(value)


def _uuid(value: str | None) -> uuid.UUID | None:
    if value is None or value == "":
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        raise _query_invalid() from None


def _today(ctx: CommandContext) -> date:
    return ctx.now.astimezone(clock.TAIPEI).date()


def _create_actions(ctx: CommandContext, prefix: str, label: str, to: str) -> list[dict[str, Any]]:
    if not routes.may_run(ctx, f"{prefix}.create"):
        return []
    return [{"verb": "create", "label": label, "to": to}]


# --- 單據 -------------------------------------------------------------------------------------

Filter = Callable[[CommandContext, Any], Any]


def _list(
    ctx: CommandContext,
    res: routes.DocResource,
    *,
    status: str | None,
    q: str | None,
    start: str | None,
    end: str | None,
    cursor: str | None,
    limit: str | None,
    where: Filter | None,
) -> dict[str, Any]:
    company_id = _ready(ctx)
    model: Any = res.model
    if limit in (None, ""):
        n = routes.DEFAULT_LIMIT
    elif _LIMIT_RE.fullmatch(limit) is None or not 1 <= int(limit) <= routes.MAX_LIMIT:
        raise _query_invalid()
    else:
        n = int(limit)
    stmt = select(model).where(model.workspace_id == company_id)
    if where is not None and (condition := where(ctx, model)) is not None:
        stmt = stmt.where(condition)
    if status:
        stmt = stmt.where(model.status == status)
    if (needle := master.query_text(q)) is not None:
        pattern = f"%{master.escape_like(needle)}%"
        stmt = stmt.where(
            or_(model.doc_no.ilike(pattern, escape="\\"), model.notes.ilike(pattern, escape="\\"))
        )
    if (since := _date(start)) is not None:
        stmt = stmt.where(model.doc_date >= since)
    if (until := _date(end)) is not None:
        stmt = stmt.where(model.doc_date <= until)
    if cursor:
        cursor_date, cursor_seq = routes.decode_cursor(cursor)
        stmt = stmt.where(tuple_(model.doc_date, model.seq) < tuple_(cursor_date, cursor_seq))
    stmt = stmt.order_by(model.doc_date.desc(), model.seq.desc()).limit(n + 1)
    rows = list(ctx.db.execute(stmt).scalars())
    more = len(rows) > n
    rows = rows[:n]
    labels = docs.table_of(model).status_labels
    items = []
    for row in rows:
        data = res.summary(ctx, row)
        data.setdefault("status_label", labels.get(row.status, row.status))
        items.append(data)
    return {"items": items, "next_cursor": routes.encode_cursor(rows[-1]) if more else None}


def _mount(
    res: routes.DocResource,
    *,
    create_label: str,
    new_path: str | None,
    readable: Callable[[CommandContext, Any], None],
    where: Filter | None,
    editable: bool,
) -> None:
    def list_endpoint(
        ctx: CommandContext = Read,
        status: str | None = None,
        q: str | None = None,
        from_: str | None = Query(None, alias="from"),
        to: str | None = None,
        cursor: str | None = None,
        limit: str | None = None,
    ) -> dict[str, Any]:
        readable(ctx, None)
        out = _list(
            ctx,
            res,
            status=status,
            q=q,
            start=from_,
            end=to,
            cursor=cursor,
            limit=limit,
            where=where,
        )
        actions = (
            _create_actions(ctx, res.action_prefix, create_label, new_path)
            if new_path is not None
            else []
        )
        return {**out, "create_actions": actions}

    def read_endpoint(doc_id: str, ctx: CommandContext = Read) -> dict[str, Any]:
        _ready(ctx)
        doc = docs.load(ctx, res.model, doc_id)
        readable(ctx, doc)
        data = res.out(ctx, doc)
        data.setdefault("status_label", docs.status_label(doc))
        return routes.gate_actions(ctx, res, data)

    def create_endpoint(
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        return pipeline.mutate(
            request, raw, action=f"{res.action_prefix}.create", handler=res.create, module=MODULE
        )

    def versioned(action: str, fn: routes.VerbFn) -> Callable[..., MutationResponse]:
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

    name = res.action_prefix
    router.add_api_route(
        res.base, list_endpoint, methods=["GET"], name=f"list_{name}", dependencies=[Gate]
    )
    router.add_api_route(
        f"{res.base}/{{doc_id}}",
        read_endpoint,
        methods=["GET"],
        name=f"read_{name}",
        dependencies=[Gate],
    )
    router.add_api_route(res.base, create_endpoint, methods=["POST"], name=f"create_{name}")
    if editable:
        router.add_api_route(
            f"{res.base}/{{doc_id}}",
            versioned(f"{name}.update", res.update),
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


def _anyone(_ctx: CommandContext, _doc: Any) -> None:
    return None


def _payment_readable(ctx: CommandContext, _doc: Any) -> None:
    require_suppliers(ctx)


def _settlement_readable(ctx: CommandContext, doc: Any) -> None:
    if doc is not None and doc.party_kind == "supplier":
        require_suppliers(ctx)


def _settlement_where(ctx: CommandContext, model: Any) -> Any:
    return None if sees_suppliers(ctx) else model.party_kind != "supplier"


def _no_update(_ctx: CommandContext, _body: dict[str, Any], _doc_id: str, _v: int) -> str:
    raise AssertionError("沖帳單沒有修改的路由")


_mount(
    routes.DocResource(
        base="/receipts",
        action_prefix=receipts.PREFIX,
        module=MODULE,
        read_permission=READ,
        model=receipts.ReceiptRow,
        create=receipts.create,
        update=receipts.update,
        verbs={
            "post": (f"{receipts.PREFIX}.post", receipts.post),
            "void": (f"{receipts.PREFIX}.void", receipts.void),
        },
        out=receipts.out,
        summary=receipts.summary,
    ),
    create_label="新增收款",
    new_path="/erp/money/receipts/new",
    readable=_anyone,
    where=None,
    editable=True,
)
_mount(
    routes.DocResource(
        base="/payments",
        action_prefix=payments.PREFIX,
        module=MODULE,
        read_permission=READ,
        model=payments.PaymentRow,
        create=payments.create,
        update=payments.update,
        verbs={
            "post": (f"{payments.PREFIX}.post", payments.post),
            "void": (f"{payments.PREFIX}.void", payments.void),
        },
        out=payments.out,
        summary=payments.summary,
    ),
    create_label="新增付款",
    new_path="/erp/money/payments/new",
    readable=_payment_readable,
    where=None,
    editable=True,
)
_mount(
    routes.DocResource(
        base="/settlements",
        action_prefix=settlements.PREFIX,
        module=MODULE,
        read_permission=READ,
        model=settlements.SettlementRow,
        create=settlements.create,
        update=_no_update,
        verbs={"void": (f"{settlements.PREFIX}.void", settlements.void)},
        out=settlements.out,
        summary=settlements.summary,
    ),
    create_label="沖帳",
    new_path=None,
    readable=_settlement_readable,
    where=_settlement_where,
    editable=False,
)

master.add_command(
    router,
    "/bad-debts",
    method="POST",
    action="bad_debt.write_off",
    module=MODULE,
    fn=bad_debt.write_off,
    versioned=False,
)
for _verb, _fn in (("clear", checks.clear), ("bounce", checks.bounce)):
    master.add_command(
        router,
        f"/checks/{{rid}}/{_verb}",
        method="POST",
        action=f"{checks.PREFIX}.{_verb}",
        module=MODULE,
        fn=_fn,
        versioned=True,
    )


# --- 支票 -------------------------------------------------------------------------------------


@router.get("/checks", dependencies=[Gate])
def list_checks(
    ctx: CommandContext = Read, status: str | None = None, due_before: str | None = None
) -> dict[str, Any]:
    _ready(ctx)
    if status not in (None, "") and status not in checks.STATUS_LABELS:
        raise _query_invalid()
    return checks.list_checks(
        ctx,
        status=status or None,
        due_before=_date(due_before),
        include_out=sees_suppliers(ctx),
        may_write=routes.may_run(ctx, f"{checks.PREFIX}.clear"),
    )


# --- 未沖項目與建議 ---------------------------------------------------------------------------


def _side(value: str | None) -> str:
    if value not in (core.RECEIVABLE, core.PAYABLE):
        raise _query_invalid()
    return str(value)


def _party_filter(
    ctx: CommandContext, side: str, party_kind: str | None, party_id: str | None
) -> tuple[str | None, uuid.UUID | None]:
    """`party_kind=none` 是沒有往來對象的項目；其他種類要有 `party_id`。"""
    if side == core.PAYABLE or party_kind == "supplier":
        require_suppliers(ctx)
    if party_kind == "none":
        if party_id not in (None, ""):
            raise _query_invalid()
        return None, None
    if party_kind not in ("customer", "supplier", "channel"):
        raise _query_invalid()
    pid = _uuid(party_id)
    if pid is None:
        raise _query_invalid()
    return party_kind, pid


@router.get("/open-items", dependencies=[Gate])
def list_open_items(
    ctx: CommandContext = Read,
    side: str | None = None,
    party_kind: str | None = None,
    party_id: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    company_id = _ready(ctx)
    which = _side(side)
    kind, pid = _party_filter(ctx, which, party_kind, party_id)
    if status not in (None, "") and status not in suggest.STATUSES:
        raise _query_invalid()
    items = suggest.open_items(ctx.db, company_id, which, kind, pid, status or None, _today(ctx))
    return {"items": items}


@router.get("/open-items/suggest", dependencies=[Gate])
def suggest_allocations(
    ctx: CommandContext = Read,
    side: str | None = None,
    party_kind: str | None = None,
    party_id: str | None = None,
    amount: str | None = None,
    fee: str | None = None,
    allocated: str | None = None,
    method: str | None = None,
) -> dict[str, Any]:
    company_id = _ready(ctx)
    which = _side(side)
    kind, pid = _party_filter(ctx, which, party_kind, party_id)
    total = _int(amount)
    if total is None:
        raise _query_invalid()
    return suggest.suggest(
        ctx.db,
        company_id,
        which,
        kind,
        pid,
        amount=total,
        fee=_int(fee) or 0,
        allocated=_int(allocated),
        method=_method(method),
    )


def _method(value: str | None) -> str | None:
    if value is None or value == "":
        return None
    if value not in arap_common.METHOD_LABELS:
        raise _query_invalid()
    return value


# --- 報表 -------------------------------------------------------------------------------------


def _aging(ctx: CommandContext, side: str, as_of: str | None, group: str | None) -> dict[str, Any]:
    company_id = _ready(ctx)
    if group not in (None, "", "party"):
        raise _query_invalid()
    when = _date(as_of) or _today(ctx)
    data = reports.aging(ctx.db, company_id, side, when)
    if side == reports.AR:
        data["create_actions"] = _create_actions(
            ctx, receipts.PREFIX, "新增收款", "/erp/money/receipts/new"
        )
    else:
        data["create_actions"] = _create_actions(
            ctx, payments.PREFIX, "新增付款", "/erp/money/payments/new"
        )
    return data


@router.get("/ar/aging", dependencies=[Gate])
def ar_aging(
    ctx: CommandContext = Read, as_of: str | None = None, group: str | None = None
) -> dict[str, Any]:
    return _aging(ctx, reports.AR, as_of, group)


@router.get("/ap/aging", dependencies=[Gate])
def ap_aging(
    ctx: CommandContext = Read, as_of: str | None = None, group: str | None = None
) -> dict[str, Any]:
    require_suppliers(ctx)
    return _aging(ctx, reports.AP, as_of, group)


@router.get("/ap/forecast", dependencies=[Gate])
def ap_forecast(ctx: CommandContext = Read, days: str | None = None) -> dict[str, Any]:
    company_id = _ready(ctx)
    require_suppliers(ctx)
    n = _int(days)
    if n is None:
        n = 30
    ensure(n <= 366, 422, "query_invalid", "查詢條件不正確")
    return reports.forecast(ctx.db, company_id, _today(ctx), n)


def _statement(
    ctx: CommandContext,
    side: str,
    party_kind: str | None,
    party_id: str | None,
    start: str | None,
    end: str | None,
) -> dict[str, Any]:
    company_id = _ready(ctx)
    allowed = ("customer", "channel") if side == reports.AR else ("supplier",)
    if party_kind not in allowed:
        raise _query_invalid()
    pid = _uuid(party_id)
    if pid is None:
        raise _query_invalid()
    if voucher_service.party_kind_of(ctx.db, company_id, pid) != party_kind:
        raise arap_common.record_missing("往來對象")
    until = _date(end) or _today(ctx)
    since = _date(start) or opening_date(ctx.db, company_id)
    if since > until:
        raise _query_invalid()
    return reports.statement(ctx.db, company_id, side, str(party_kind), pid, since, until)


_STATEMENT_TITLES = {reports.AR: "應收對帳單", reports.AP: "應付對帳單"}


def _statement_file(
    ctx: CommandContext, side: str, party_id: str, data: dict[str, Any], fmt: str
) -> Any:
    """對帳單的 Excel／PDF（`format=xlsx|pdf`）：期初、每筆異動、期末。"""
    company_id = ctx.require_workspace().id
    pid = uuid.UUID(party_id)
    kind = voucher_service.party_kind_of(ctx.db, company_id, pid)
    name = display.party_names(ctx.db, company_id, {(kind, pid)}).get((kind, pid), "")
    rows: list[dict[str, Any]] = [{"cells": {"kind": "期初餘額", "balance": data["opening"]}}]
    rows += [{"cells": dict(r)} for r in data["rows"]]
    rows.append({"cells": {"kind": "期末餘額", "balance": data["closing"]}})
    out = {
        "title": f"{_STATEMENT_TITLES[side]}—{name}",
        "period_label": f"{data['from']} 至 {data['to']}",
        "columns": [
            {"key": "date", "label": "日期", "numeric": False},
            {"key": "doc_no", "label": "單號", "numeric": False},
            {"key": "kind", "label": "種類", "numeric": False},
            {"key": "amount", "label": "金額", "numeric": True},
            {"key": "balance", "label": "餘額", "numeric": True},
        ],
        "rows": rows,
    }
    return ledger_export.respond(ctx, f"{side}-statement", out, fmt)


@router.get("/ar/statement", dependencies=[Gate])
def ar_statement(
    ctx: CommandContext = Read,
    party_kind: str | None = None,
    party_id: str | None = None,
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    fmt: str | None = Query(None, alias="format"),
) -> Any:
    kind = ledger_export.parse_format(fmt)
    data = _statement(ctx, reports.AR, party_kind, party_id, from_, to)
    if kind == ledger_export.JSON:
        return data
    return _statement_file(ctx, reports.AR, str(party_id), data, kind)


@router.get("/ap/statement", dependencies=[Gate])
def ap_statement(
    ctx: CommandContext = Read,
    party_kind: str | None = None,
    party_id: str | None = None,
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    fmt: str | None = Query(None, alias="format"),
) -> Any:
    require_suppliers(ctx)
    kind = ledger_export.parse_format(fmt)
    data = _statement(ctx, reports.AP, party_kind, party_id, from_, to)
    if kind == ledger_export.JSON:
        return data
    return _statement_file(ctx, reports.AP, str(party_id), data, kind)


@router.get("/balances/views", dependencies=[Gate])
def balance_views(ctx: CommandContext = Read) -> list[dict[str, str]]:
    _ready(ctx)
    keys = [reports.AR] + ([reports.AP] if sees_suppliers(ctx) else [])
    return [{"key": key, "label": reports.VIEW_LABELS[key]} for key in keys]


@router.get("/party-balance", dependencies=[Gate])
def party_balance(
    ctx: CommandContext = Read, party_kind: str | None = None, party_id: str | None = None
) -> dict[str, int]:
    company_id = _ready(ctx)
    if party_kind not in ("customer", "supplier", "channel"):
        raise _query_invalid()
    if party_kind == "supplier":
        require_suppliers(ctx)
    pid = _uuid(party_id)
    if pid is None:
        raise _query_invalid()
    if voucher_service.party_kind_of(ctx.db, company_id, pid) != party_kind:
        raise arap_common.record_missing("往來對象")
    return reports.party_balance(ctx.db, company_id, str(party_kind), pid, _today(ctx))
