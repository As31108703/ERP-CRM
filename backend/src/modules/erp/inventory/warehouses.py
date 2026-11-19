"""倉庫主檔（`inv_warehouse`，子專案 2 §5.3）。

建立公司時自動建立「總倉」（見 `bootstrap`）。倉庫種類建立後不能改；委外廠倉預設不計入
MRP 與可售量（`nettable = false`）。有庫存的倉庫不能封存。委外工單下達時自動建立的協力廠倉
帶 `party_id`（委外供應商，見 `manufacturing.subcontract.ensure_warehouse`）。
"""

import uuid
from typing import Any

from sqlalchemy import select, text
from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem, ensure
from src.modules.erp.common import master
from src.modules.erp.common.sequence import next_code
from src.modules.erp.inventory.codes import normalize_code
from src.modules.erp.inventory.entity import WarehouseRow
from src.platform import audit, limits_counted
from src.platform.context import CommandContext

# 倉庫種類與白話名稱（`GET /erp/options` 的 `warehouse_kinds`、搬遷範本的下拉選單都取自這裡）
KIND_LABELS: dict[str, str] = {
    "warehouse": "一般倉庫",
    "store": "門市",
    "subcontractor": "委外加工廠",
}
KINDS = tuple(KIND_LABELS)
CODE_MAX = 40
NAME_MAX = 100
ALLOWED_CREATE = frozenset({"code", "name", "kind", "nettable"})
ALLOWED_UPDATE = frozenset({"code", "name", "nettable"})

audit.register_table(
    WarehouseRow.__tablename__, ("code", "name", "kind", "nettable", "archived_at")
)
audit.register_target("warehouse", "倉庫")
limits_counted.register_table(WarehouseRow, "倉庫")


def warehouse_missing() -> Problem:
    return Problem(404, "warehouse_missing", "找不到這個倉庫")


def get_warehouse(
    ctx: CommandContext, warehouse_id: object, *, expect_version: int | None = None
) -> WarehouseRow:
    return master.load_row(
        ctx,
        WarehouseRow,
        {"workspace_id": ctx.require_workspace().id},
        warehouse_id,
        warehouse_missing(),
        expect_version=expect_version,
    )


def _code_free(db: Session, company_id: uuid.UUID, key: str, exclude: uuid.UUID | None) -> bool:
    stmt = select(WarehouseRow.id).where(
        WarehouseRow.workspace_id == company_id, WarehouseRow.code_key == key
    )
    return all(i == exclude for i in db.execute(stmt).scalars())


def _parse_code(ctx: CommandContext, value: object, exclude: uuid.UUID | None) -> tuple[str, str]:
    code = master.text_value(value, field="code", max_len=CODE_MAX, required=True)
    assert code is not None
    key = normalize_code(code)
    if not _code_free(ctx.db, ctx.require_workspace().id, key, exclude):
        raise Problem(409, "code_taken", "這個倉庫編號已經有人使用")
    return code, key


def auto_code(ctx: CommandContext) -> tuple[str, str]:
    for _ in range(1000):
        code = next_code(ctx, "WH", 2)
        key = normalize_code(code)
        if _code_free(ctx.db, ctx.require_workspace().id, key, None):
            return code, key
    raise RuntimeError("倉庫編號流水號用盡")


def create_warehouse(ctx: CommandContext, body: dict[str, Any], *_: Any) -> str:
    master.only_keys(body, ALLOWED_CREATE)
    name = master.text_value(body.get("name"), field="name", max_len=NAME_MAX, required=True)
    kind = body.get("kind", "warehouse")
    ensure(kind in KINDS, 422, "warehouse_kind_invalid", "倉庫種類不正確")
    nettable = (
        master.bool_value(body["nettable"], "nettable")
        if "nettable" in body
        else kind != "subcontractor"
    )
    if body.get("code") not in (None, ""):
        code, key = _parse_code(ctx, body["code"], None)
    else:
        code, key = auto_code(ctx)
    row = WarehouseRow(
        workspace_id=ctx.require_workspace().id,
        code=code,
        code_key=key,
        name=name,
        kind=kind,
        nettable=nettable,
        created_at=ctx.now,
        updated_at=ctx.now,
    )
    ctx.db.add(row)
    ctx.db.flush()
    return str(row.id)


def update_warehouse(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    row = get_warehouse(ctx, rid, expect_version=version)
    ensure(row.archived_at is None, 409, "record_archived", "這筆資料已封存")
    master.only_keys(body, ALLOWED_UPDATE)
    if "name" in body:
        row.name = master.text_value(body["name"], field="name", max_len=NAME_MAX, required=True)  # type: ignore[assignment]
    if "code" in body:
        row.code, row.code_key = _parse_code(ctx, body["code"], row.id)
    if "nettable" in body:
        row.nettable = master.bool_value(body["nettable"], "nettable")
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    return str(row.id)


def has_stock(db: Session, company_id: uuid.UUID, warehouse_id: uuid.UUID) -> bool:
    return (
        db.execute(
            text(
                "SELECT 1 FROM inv_balance WHERE workspace_id = :c AND warehouse_id = :w "
                "AND qty <> 0 LIMIT 1"
            ),
            {"c": company_id, "w": warehouse_id},
        ).first()
        is not None
    )


def archive_warehouse(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    master.only_keys(body, frozenset())
    row = get_warehouse(ctx, rid, expect_version=version)
    ensure(row.archived_at is None, 409, "record_archived", "這筆資料已封存")
    if has_stock(ctx.db, row.workspace_id, row.id):
        raise Problem(409, "warehouse_has_stock", "這個倉庫還有庫存，不能封存")
    row.archived_at = ctx.now
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    return str(row.id)


def warehouse_out(row: WarehouseRow) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "code": row.code,
        "name": row.name,
        "kind": row.kind,
        "nettable": row.nettable,
        "archived_at": clock.iso(row.archived_at) if row.archived_at is not None else None,
        "row_version": row.row_version,
    }


def list_warehouses(ctx: CommandContext, *, include_archived: bool) -> dict[str, Any]:
    stmt = select(WarehouseRow).where(WarehouseRow.workspace_id == ctx.require_workspace().id)
    if not include_archived:
        stmt = stmt.where(WarehouseRow.archived_at.is_(None))
    rows = ctx.db.execute(stmt.order_by(WarehouseRow.seq)).scalars()
    return {"items": [warehouse_out(r) for r in rows]}
