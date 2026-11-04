"""庫存單據與庫存查詢的 HTTP（子專案 2 §5.4），只在正式模式掛上（模組 `inventory`）。

單據（`routes.mount`，形狀見 `common.routes`）：
- 期初開帳 `/api/v1/inventory/openings`（`opening.*`，`inventory:manage`）
- 調撥 `/api/v1/inventory/transfers`（`transfer.*`，`inventory:write`）
- 調整 `/api/v1/inventory/adjustments`（`adjust.*`，`inventory:manage`）
- 盤點 `/api/v1/inventory/counts`（`count.*`，`inventory:write`）

查詢（都需 `inventory:read`）：
- `GET /balances?warehouse_id=&q=&cursor=&limit=` → `{items: [{item_id, code, name, unit,
  warehouse_id, warehouse_name, on_hand, committed, available}], next_cursor}`：依商品、倉庫，
  批號合計，只列在庫不為 0 的組合；`cursor` 是上一頁最後一列的 `{商品 seq}.{倉庫 seq}`
- `GET /available?item_ids=a,b&warehouse_ids=c` → `{items: [{item_id, available}]}`
  （勞務與找不到的商品不列）
- `GET /pending` → `{negative: [...], expiring_lots: [30 天內到期（含已過期）且有庫存],
  below_reorder: [可售量 ≤ 再訂購點（再訂購點大於 0）]}`，三個鍵一律存在；每列有
  `item_id, item_code, item_name, unit`，另依清單帶 `warehouse_id, warehouse_name, lot_no,
  expiry_date, on_hand, qty`（`qty` 與 `on_hand` 相同）或 `available, reorder_point`
- `GET /lots/trace?item_id=&lot_no=` → `{lot, inbound: [...], outbound: [...]}`
"""

import re
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import text

from src.core.problem import Problem
from src.modules.erp.common import master, routes
from src.modules.erp.common.qty import format_qty
from src.modules.erp.inventory import adjustments, availability, counts, lots, opening, transfers
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.inventory.ledger_entity import AdjustRow, CountRow, OpeningRow, TransferRow
from src.platform import commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import company_read
from src.platform.records import parse_id

MODULE = "inventory"
BASE = "/api/v1/inventory"
IDS_MAX = 200
EXPIRING_DAYS = 30
PENDING_MAX = 200

commands.register_production(
    MODULE,
    Command("opening.create", "inventory:manage", "create", label="新增期初開帳單"),
    Command("opening.update", "inventory:manage", "update", label="修改期初開帳單"),
    Command("opening.post", "inventory:manage", "transition", label="過帳期初開帳單"),
    Command("opening.void", "inventory:manage", "transition", label="作廢期初開帳單"),
    Command("transfer.create", "inventory:write", "create", label="新增調撥單"),
    Command("transfer.update", "inventory:write", "update", label="修改調撥單"),
    Command("transfer.post", "inventory:write", "transition", label="過帳調撥單"),
    Command("transfer.void", "inventory:write", "transition", label="作廢調撥單"),
    Command("adjust.create", "inventory:manage", "create", label="新增調整單"),
    Command("adjust.update", "inventory:manage", "update", label="修改調整單"),
    Command("adjust.post", "inventory:manage", "transition", label="過帳調整單"),
    Command("adjust.void", "inventory:manage", "transition", label="作廢調整單"),
    Command("count.create", "inventory:write", "create", label="新增盤點單"),
    Command("count.update", "inventory:write", "update", label="修改盤點單"),
    Command("count.post", "inventory:write", "transition", label="過帳盤點單"),
    Command("count.void", "inventory:write", "transition", label="作廢盤點單"),
)

router = APIRouter(prefix=BASE)
Gate = Depends(commands.available(MODULE))
Read = Depends(company_read("inventory:read"))


def _mount(path: str, prefix: str, model: type[Any], mod: Any, **fns: Any) -> None:
    """`path` 相對於 router 的 prefix。"""
    create = fns.get("create", getattr(mod, "create", None))
    update = fns.get("update", getattr(mod, "update", None))
    post = fns.get("post", getattr(mod, "post", None))
    void = fns.get("void", getattr(mod, "void", None))
    routes.mount(
        router,
        routes.DocResource(
            base=path,
            action_prefix=prefix,
            module=MODULE,
            read_permission="inventory:read",
            model=model,
            create=create,
            update=update,
            verbs={"post": (f"{prefix}.post", post), "void": (f"{prefix}.void", void)},
            out=mod.out,
            summary=mod.summary,
        ),
    )


_mount(
    "/openings",
    opening.PREFIX,
    OpeningRow,
    opening,
    create=opening.http_create,
    update=opening.http_update,
    post=opening.http_post,
    void=opening.http_void,
)
_mount("/transfers", transfers.PREFIX, TransferRow, transfers)
_mount("/adjustments", adjustments.PREFIX, AdjustRow, adjustments)
_mount("/counts", counts.PREFIX, CountRow, counts)


# --- 查詢 -------------------------------------------------------------------------------


def _query_invalid() -> Problem:
    return Problem(422, "query_invalid", "查詢條件不正確")


def _ids(value: str | None) -> list[uuid.UUID] | None:
    if value is None or value == "":
        return None
    parts = [p for p in value.split(",") if p.strip()]
    if len(parts) > IDS_MAX:
        raise _query_invalid()
    out: list[uuid.UUID] = []
    for p in parts:
        parsed = parse_id(p.strip())
        if parsed is None:
            raise _query_invalid()
        out.append(parsed)
    return out


_CURSOR_RE = re.compile(r"([0-9]{1,18})\.([0-9]{1,18})", re.ASCII)


@router.get("/balances", dependencies=[Gate])
def read_balances(
    ctx: CommandContext = Read,
    warehouse_id: str | None = None,
    q: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    company = ctx.require_workspace()
    n = routes._limit(limit)
    sql = (
        "SELECT i.id, i.code, i.name, i.stock_unit, w.id, w.name, i.seq, w.seq, sum(b.qty) "
        "FROM inv_balance b "
        "JOIN inv_item i ON i.workspace_id = b.workspace_id AND i.id = b.item_id "
        "JOIN inv_warehouse w ON w.workspace_id = b.workspace_id AND w.id = b.warehouse_id "
        "WHERE b.workspace_id = :c"
    )
    params: dict[str, Any] = {"c": company.id, "n": n + 1}
    if warehouse_id:
        house = parse_id(warehouse_id)
        if house is None:
            raise _query_invalid()
        sql += " AND b.warehouse_id = :w"
        params["w"] = house
    if (text_q := master.query_text(q)) is not None:
        sql += " AND (i.name ILIKE :q ESCAPE '\\' OR i.code ILIKE :q ESCAPE '\\')"
        params["q"] = f"%{master.escape_like(text_q)}%"
    sql += " GROUP BY i.id, i.code, i.name, i.stock_unit, w.id, w.name, i.seq, w.seq"
    sql += " HAVING sum(b.qty) <> 0"
    if cursor:
        m = _CURSOR_RE.fullmatch(cursor)
        if m is None:
            raise _query_invalid()
        sql += " AND (i.seq, w.seq) > (:ci, :cw)"
        params["ci"], params["cw"] = int(m.group(1)), int(m.group(2))
    sql += " ORDER BY i.seq, w.seq LIMIT :n"
    rows = ctx.db.execute(text(sql), params).all()
    more = len(rows) > n
    rows = rows[:n]
    promised = availability.committed_by_warehouse(
        ctx.db, company.id, list({r[0] for r in rows}), None
    )
    items = []
    for item_id, code, name, unit, house_id, house_name, _iseq, _wseq, qty in rows:
        hand = Decimal(qty)
        held = promised.get((item_id, house_id), Decimal(0))
        items.append(
            {
                "item_id": str(item_id),
                "code": code,
                "name": name,
                "unit": unit,
                "warehouse_id": str(house_id),
                "warehouse_name": house_name,
                "on_hand": format_qty(hand),
                "committed": format_qty(held),
                "available": format_qty(hand - held),
            }
        )
    last = rows[-1] if rows else None
    return {
        "items": items,
        "next_cursor": f"{last[6]}.{last[7]}" if more and last is not None else None,
    }


@router.get("/available", dependencies=[Gate])
def read_available(
    ctx: CommandContext = Read, item_ids: str | None = None, warehouse_ids: str | None = None
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    company = ctx.require_workspace()
    ids = _ids(item_ids) or []
    got = availability.available(ctx.db, company.id, ids, _ids(warehouse_ids))
    return {
        "items": [
            {"item_id": str(i), "available": format_qty(got[i])}
            for i in dict.fromkeys(ids)
            if i in got
        ]
    }


@router.get("/pending", dependencies=[Gate])
def read_pending(ctx: CommandContext = Read) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    company = ctx.require_workspace()
    negative = ctx.db.execute(
        text(
            "SELECT i.id, i.code, i.name, i.stock_unit, w.id, w.name, l.lot_no, b.qty "
            "FROM inv_balance b "
            "JOIN inv_item i ON i.workspace_id = b.workspace_id AND i.id = b.item_id "
            "JOIN inv_warehouse w ON w.workspace_id = b.workspace_id AND w.id = b.warehouse_id "
            "LEFT JOIN inv_lot l ON l.workspace_id = b.workspace_id AND l.id::text = b.lot_key "
            "WHERE b.workspace_id = :c AND b.qty < 0 ORDER BY i.seq, w.seq LIMIT :n"
        ),
        {"c": company.id, "n": PENDING_MAX},
    ).all()
    until = dl.today(ctx) + timedelta(days=EXPIRING_DAYS)
    expiring = ctx.db.execute(
        text(
            "SELECT i.id, i.code, i.name, i.stock_unit, w.id, w.name, l.id, l.lot_no, "
            "l.expiry_date, b.qty "
            "FROM inv_balance b "
            "JOIN inv_lot l ON l.workspace_id = b.workspace_id AND l.id::text = b.lot_key "
            "JOIN inv_item i ON i.workspace_id = b.workspace_id AND i.id = b.item_id "
            "JOIN inv_warehouse w ON w.workspace_id = b.workspace_id AND w.id = b.warehouse_id "
            "WHERE b.workspace_id = :c AND b.qty > 0 AND l.expiry_date IS NOT NULL "
            "AND l.expiry_date <= :until ORDER BY l.expiry_date, i.seq, w.seq LIMIT :n"
        ),
        {"c": company.id, "until": until, "n": PENDING_MAX},
    ).all()
    reorder_rows = ctx.db.execute(
        text(
            "SELECT id, code, name, stock_unit, reorder_point FROM inv_item "
            "WHERE workspace_id = :c AND archived_at IS NULL AND reorder_point > 0 "
            "AND item_type IN ('goods', 'material', 'semi', 'finished') ORDER BY seq"
        ),
        {"c": company.id},
    ).all()
    avail = availability.available(ctx.db, company.id, [r[0] for r in reorder_rows])
    below = [
        {
            "item_id": str(i),
            "item_code": code,
            "item_name": name,
            "unit": unit,
            "available": format_qty(avail.get(i, Decimal(0))),
            "reorder_point": format_qty(point),
        }
        for i, code, name, unit, point in reorder_rows
        if avail.get(i, Decimal(0)) <= point
    ][:PENDING_MAX]
    return {
        "negative": [
            {
                "item_id": str(r[0]),
                "item_code": r[1],
                "item_name": r[2],
                "unit": r[3],
                "warehouse_id": str(r[4]),
                "warehouse_name": r[5],
                "lot_no": r[6],
                "on_hand": format_qty(Decimal(r[7])),
                "qty": format_qty(Decimal(r[7])),
            }
            for r in negative
        ],
        "expiring_lots": [
            {
                "item_id": str(r[0]),
                "item_code": r[1],
                "item_name": r[2],
                "unit": r[3],
                "warehouse_id": str(r[4]),
                "warehouse_name": r[5],
                "lot_id": str(r[6]),
                "lot_no": r[7],
                "expiry_date": r[8].isoformat(),
                "on_hand": format_qty(Decimal(r[9])),
                "qty": format_qty(Decimal(r[9])),
            }
            for r in expiring
        ],
        "below_reorder": below,
    }


@router.get("/lots/trace", dependencies=[Gate])
def read_lot_trace(
    ctx: CommandContext = Read, item_id: str | None = None, lot_no: str | None = None
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    company = ctx.require_workspace()
    parsed = parse_id(item_id)
    item = ctx.db.get(ItemRow, {"workspace_id": company.id, "id": parsed}) if parsed else None
    if item is None:
        raise dl.item_missing()
    if not lot_no or len(lot_no) > lots.LOT_NO_MAX:
        raise _query_invalid()
    return lots.trace(ctx.db, company.id, item.id, lot_no)
