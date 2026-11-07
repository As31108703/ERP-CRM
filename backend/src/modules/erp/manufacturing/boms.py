"""BOM（物料清單）：多階、版本、循環檢查（子專案 2 §5.9）。

- 主件只能是半成品或製成品，元件只能是有庫存的單品（`bundles.STOCKED_TYPES`）；組合商品沒有
  自己的庫存，放進 BOM 時 409 `bundle_not_stocked`。
- 版本：同一主件的版本號依序遞增；`draft` 可以修改，啟用過（`active`、`inactive`）就不能再改，
  要改請「複製成新版本」。同一主件同時最多一個 `active`，啟用新版本時舊的使用中版本改為 `inactive`。
- 循環：以「其他主件的使用中 BOM ＋ 這個 BOM」組成的圖檢查（`graph.find_cycle`），建立、修改、
  啟用時都檢查，有循環 422 `bom_cycle`，`detail.path` 是循環路徑上的商品。
- 用量計算只有 `need` 一個函式：工單應領量、倒扣料、MRP 展開、BOM 展開頁都呼叫它。
"""

import re
import uuid
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import delete, func, select
from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem, ensure
from src.core.twd import decimal_context
from src.modules.erp.common import docs, master, routes
from src.modules.erp.common.qty import QTY_PLACES, format_qty, parse_qty
from src.modules.erp.inventory import bundles
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.manufacturing import graph
from src.modules.erp.manufacturing.entity import MfgBomLineRow, MfgBomRow
from src.platform import audit
from src.platform.context import CommandContext
from src.platform.records import parse_id

PREFIX = "mfg_bom"
DRAFT = "draft"
ACTIVE = "active"
INACTIVE = "inactive"
# BOM 狀態的白話名稱（輸出的 `status_label`）
STATUS_LABELS: dict[str, str] = {DRAFT: "草稿", ACTIVE: "使用中", INACTIVE: "停用"}
# 主件與元件可以是哪些商品種類
PARENT_TYPES = frozenset({"semi", "finished"})
COMPONENT_TYPES = bundles.STOCKED_TYPES
LINES_MAX = 200
NOTES_MAX = 500
SCRAP_MAX = Decimal(100)
_SCRAP_RE = re.compile(r"[0-9]{1,3}(\.[0-9]{1,2})?", re.ASCII)
_QUANTUM = Decimal(1).scaleb(-QTY_PLACES)
# 數量欄位 NUMERIC(18,4) 的上限（不含）
QTY_MAX = Decimal(10) ** (18 - QTY_PLACES)

CREATE_KEYS = frozenset({"item_id", "base_qty", "notes", "lines"})
UPDATE_KEYS = frozenset({"base_qty", "notes", "lines"})
LINE_KEYS = frozenset({"component_item_id", "qty", "scrap_pct", "backflush", "notes"})
# 稽核紀錄記錄差異的欄位（明細另以 `lines` 記下整份內容）
AUDIT_FIELDS = ("item_id", "version", "base_qty", "status", "notes", "activated_at")

audit.register_table(MfgBomRow.__tablename__, AUDIT_FIELDS)
audit.register_target(PREFIX, "BOM")


# --- 用量 -------------------------------------------------------------------------------


def need(
    output_qty: Decimal,
    line_qty: Decimal,
    base_qty: Decimal,
    scrap_pct: Decimal,
    allow_fraction: bool,
    *,
    field: str = "qty",
) -> Decimal:
    """`output_qty × line_qty ÷ base_qty × (1 + scrap_pct/100)`。

    允許小數的元件四捨五入到 4 位，不允許小數的無條件進位到整數。先把分子乘完再做唯一一次
    除法：剛好整除時結果精確，不會因為中間值的尾數讓整數多進位 1。

    `field` 是呼叫端要標示的輸入欄位（例如工單的 `planned_qty`）。
    結果超出數量的範圍（`NUMERIC(18,4)`，整數部分最多 14 位）時 422 `quantity_invalid`：
    例如多階展開時極大的數量逐階相乘，不讓它在四捨五入時超出精度而變成 500。"""
    with decimal_context():
        raw = (output_qty * line_qty * (100 + scrap_pct)) / (base_qty * 100)
        if abs(raw) >= QTY_MAX:
            raise _need_too_large(field)
        if allow_fraction:
            out = raw.quantize(_QUANTUM, rounding=ROUND_HALF_UP)
        else:
            out = raw.to_integral_value(rounding=ROUND_CEILING)
        if abs(out) >= QTY_MAX:
            raise _need_too_large(field)
        return out


def _need_too_large(field: str) -> Problem:
    return Problem(
        422,
        "quantity_invalid",
        "算出的用量太大，超出數量的範圍。請確認數量、用量與基準數量是否填錯",
        detail={"field": field},
    )


# --- 查詢 -------------------------------------------------------------------------------


def active_bom(db: Session, company_id: uuid.UUID, item_id: uuid.UUID) -> MfgBomRow | None:
    stmt = select(MfgBomRow).where(
        MfgBomRow.workspace_id == company_id,
        MfgBomRow.item_id == item_id,
        MfgBomRow.status == ACTIVE,
    )
    return db.execute(stmt).scalars().first()


def bom_lines(db: Session, company_id: uuid.UUID, bom_id: uuid.UUID) -> list[MfgBomLineRow]:
    stmt = (
        select(MfgBomLineRow)
        .where(MfgBomLineRow.workspace_id == company_id, MfgBomLineRow.bom_id == bom_id)
        .order_by(MfgBomLineRow.line_no)
    )
    return list(db.execute(stmt).scalars())


def active_bom_edges(db: Session, company_id: uuid.UUID) -> dict[uuid.UUID, set[uuid.UUID]]:
    """使用中 BOM 的主件 → 元件。"""
    stmt = (
        select(MfgBomRow.item_id, MfgBomLineRow.component_item_id)
        .join(
            MfgBomLineRow,
            (MfgBomLineRow.workspace_id == MfgBomRow.workspace_id)
            & (MfgBomLineRow.bom_id == MfgBomRow.id),
        )
        .where(MfgBomRow.workspace_id == company_id, MfgBomRow.status == ACTIVE)
    )
    out: dict[uuid.UUID, set[uuid.UUID]] = {}
    for parent, child in db.execute(stmt).all():
        out.setdefault(parent, set()).add(child)
    return out


def items_by_id(
    db: Session, company_id: uuid.UUID, item_ids: set[uuid.UUID] | list[uuid.UUID]
) -> dict[uuid.UUID, ItemRow]:
    ids = list(dict.fromkeys(item_ids))
    if not ids:
        return {}
    stmt = select(ItemRow).where(ItemRow.workspace_id == company_id, ItemRow.id.in_(ids))
    return {row.id: row for row in db.execute(stmt).scalars()}


# --- 錯誤 -------------------------------------------------------------------------------


def bom_missing() -> Problem:
    return Problem(404, "record_missing", "找不到這個 BOM，可能已被刪除或屬於其他公司")


def item_missing() -> Problem:
    return Problem(404, "record_missing", "找不到這項商品，請確認商品編號後重新選擇")


def bom_invalid(message: str, field: str | None = None) -> Problem:
    return Problem(422, "bom_invalid", message, detail={"field": field} if field else None)


def _bundle_not_stocked(item: ItemRow) -> Problem:
    return Problem(
        409,
        "bundle_not_stocked",
        f"『{item.name}』是組合商品，沒有自己的庫存，不能放進 BOM。請改用組成的單品",
    )


def _item_archived(item: ItemRow) -> Problem:
    return Problem(
        409, "item_archived", f"『{item.name}』已封存，不能放進 BOM。請先還原商品或改用其他商品"
    )


def _locked() -> Problem:
    return Problem(
        409,
        "bom_locked",
        "這個 BOM 已經啟用過，不能修改。請按『複製成新版本』，改好後再啟用",
    )


def _status(bom: MfgBomRow, *allowed: str, verb: str) -> None:
    if bom.status not in allowed:
        label = STATUS_LABELS.get(bom.status, bom.status)
        raise Problem(
            409,
            "doc_status",
            f"這個 BOM 目前是「{label}」，不能{verb}",
            detail={"status": bom.status},
        )


# --- 解析 -------------------------------------------------------------------------------


def _company_id(ctx: CommandContext) -> uuid.UUID:
    return ctx.require_workspace().id


def _load_item(ctx: CommandContext, raw: object) -> ItemRow:
    """公司內的商品；格式不對、不存在或屬於其他公司一律 404 record_missing（不透露名稱）。"""
    item_id = parse_id(raw)
    item = (
        ctx.db.get(ItemRow, {"workspace_id": _company_id(ctx), "id": item_id})
        if item_id is not None
        else None
    )
    if item is None:
        raise item_missing()
    return item


def _usable(item: ItemRow, allowed: frozenset[str], role: str) -> None:
    if item.item_type == "bundle":
        raise _bundle_not_stocked(item)
    if item.archived_at is not None:
        raise _item_archived(item)
    if item.item_type not in allowed:
        if role == "主件":
            message = f"『{item.name}』不能當 BOM 的主件：主件只能是半成品或製成品"
        else:
            message = f"『{item.name}』不能當元件：元件只能是有庫存的商品（勞務不行）"
        raise bom_invalid(message)


def parse_scrap(value: object) -> Decimal:
    """損耗率（%）：`0 <= x < 100`、最多兩位小數；沒填為 0。"""
    if value is None or value == "":
        return Decimal(0)
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or _SCRAP_RE.fullmatch(value.strip()) is None:
        raise bom_invalid("損耗率要填 0 以上、未滿 100 的數字，最多兩位小數", "scrap_pct")
    pct = Decimal(value.strip())
    if pct >= SCRAP_MAX:
        raise bom_invalid("損耗率要填 0 以上、未滿 100 的數字，最多兩位小數", "scrap_pct")
    return pct


def _parse_lines(
    ctx: CommandContext, raw: object, parent: ItemRow
) -> list[tuple[ItemRow, dict[str, Any]]]:
    if not isinstance(raw, list) or len(raw) == 0:
        raise bom_invalid("BOM 至少要有一項元件", "lines")
    ensure(len(raw) <= LINES_MAX, 422, "bom_invalid", f"一個 BOM 最多 {LINES_MAX} 項元件")
    out: list[tuple[ItemRow, dict[str, Any]]] = []
    seen: set[uuid.UUID] = set()
    for line in raw:
        if not isinstance(line, dict) or not set(line) <= LINE_KEYS:
            raise bom_invalid("元件要有商品與用量", "lines")
        if "component_item_id" not in line or "qty" not in line:
            raise bom_invalid("元件要有商品與用量", "lines")
        item = _load_item(ctx, line["component_item_id"])
        _usable(item, COMPONENT_TYPES, "元件")
        if item.id == parent.id:
            raise bom_invalid(f"『{item.name}』是主件本身，不能當自己的元件")
        if item.id in seen:
            raise bom_invalid(f"『{item.name}』在元件中重複，同一個元件只能一列")
        seen.add(item.id)
        fields = {
            "qty": parse_qty(line["qty"], allow_fraction=item.allow_fraction, field="qty"),
            "scrap_pct": parse_scrap(line.get("scrap_pct")),
            "backflush": (
                master.bool_value(line["backflush"], "backflush") if "backflush" in line else True
            ),
            "notes": master.text_value(line.get("notes"), field="notes", max_len=NOTES_MAX),
        }
        out.append((item, fields))
    return out


def _base_qty(value: object) -> Decimal:
    return parse_qty(value, allow_fraction=True, field="base_qty")


# --- 循環檢查 ---------------------------------------------------------------------------


def check_cycle(ctx: CommandContext, parent_id: uuid.UUID, components: set[uuid.UUID]) -> None:
    """以「其他主件的使用中 BOM ＋ 這個 BOM」組成的圖檢查循環；有循環 422 bom_cycle。"""
    company_id = _company_id(ctx)
    others = active_bom_edges(ctx.db, company_id)
    others.pop(parent_id, None)
    # 這個 BOM 的主件放第一個鍵：循環路徑從它開始
    edges: dict[uuid.UUID, Any] = {parent_id: sorted(components), **others}
    path = graph.find_cycle(edges)
    if path is None:
        return
    found = items_by_id(ctx.db, company_id, set(path))
    nodes = [
        {"item_id": str(i), "code": found[i].code, "name": found[i].name}
        for i in path
        if i in found
    ]
    text = " → ".join(f"{n['code']} {n['name']}" for n in nodes)
    raise Problem(
        422,
        "bom_cycle",
        f"BOM 形成循環：{text}。請移除其中一項用料",
        detail={"path": nodes},
    )


# --- 命令 -------------------------------------------------------------------------------


def _view(ctx: CommandContext, bom: MfgBomRow) -> dict[str, Any]:
    """稽核紀錄用的欄位值（含整份明細）。"""
    out: dict[str, Any] = {f: getattr(bom, f) for f in AUDIT_FIELDS}
    out["lines"] = [
        {
            "component_item_id": str(line.component_item_id),
            "qty": format_qty(line.qty),
            "scrap_pct": format_qty(Decimal(line.scrap_pct)),
            "backflush": line.backflush,
            "notes": line.notes,
        }
        for line in bom_lines(ctx.db, bom.workspace_id, bom.id)
    ]
    return out


def _replace_lines(
    ctx: CommandContext, bom: MfgBomRow, lines: list[tuple[ItemRow, dict[str, Any]]]
) -> None:
    ctx.db.flush()
    ctx.db.execute(
        delete(MfgBomLineRow)
        .where(MfgBomLineRow.workspace_id == bom.workspace_id)
        .where(MfgBomLineRow.bom_id == bom.id)
        .execution_options(synchronize_session=False)
    )
    for n, (item, fields) in enumerate(lines, start=1):
        ctx.db.add(
            MfgBomLineRow(
                workspace_id=bom.workspace_id,
                bom_id=bom.id,
                line_no=n,
                component_item_id=item.id,
                **fields,
            )
        )
    ctx.db.flush()


def _next_version(ctx: CommandContext, item_id: uuid.UUID) -> int:
    stmt = select(func.coalesce(func.max(MfgBomRow.version), 0)).where(
        MfgBomRow.workspace_id == _company_id(ctx), MfgBomRow.item_id == item_id
    )
    return int(ctx.db.execute(stmt).scalar_one()) + 1


def _new_bom(ctx: CommandContext, item: ItemRow, base_qty: Decimal, notes: str | None) -> MfgBomRow:
    bom = MfgBomRow(
        workspace_id=_company_id(ctx),
        item_id=item.id,
        version=_next_version(ctx, item.id),
        base_qty=base_qty,
        status=DRAFT,
        notes=notes,
        created_by=docs._account_id(ctx),
        created_at=ctx.now,
        updated_at=ctx.now,
    )
    ctx.db.add(bom)
    ctx.db.flush()
    return bom


def get_bom(ctx: CommandContext, bom_id: object, *, expect_version: int | None = None) -> MfgBomRow:
    return master.load_row(
        ctx,
        MfgBomRow,
        {"workspace_id": _company_id(ctx)},
        bom_id,
        bom_missing(),
        expect_version=expect_version,
    )


def _touch(ctx: CommandContext, bom: MfgBomRow) -> None:
    bom.row_version += 1
    bom.updated_at = ctx.now
    ctx.db.add(bom)


def create_bom(ctx: CommandContext, body: dict[str, Any], *_: Any) -> str:
    """`mfg_bom.create {item_id, base_qty, notes, lines}`：新的草稿，版本號為該主件最大版本 + 1。"""
    master.only_keys(body, CREATE_KEYS)
    ensure("item_id" in body, 422, "bom_invalid", "請選擇主件")
    parent = _load_item(ctx, body["item_id"])
    _usable(parent, PARENT_TYPES, "主件")
    base_qty = _base_qty(body.get("base_qty", "1"))
    notes = master.text_value(body.get("notes"), field="notes", max_len=NOTES_MAX)
    lines = _parse_lines(ctx, body.get("lines"), parent)
    check_cycle(ctx, parent.id, {item.id for item, _ in lines})
    bom = _new_bom(ctx, parent, base_qty, notes)
    _replace_lines(ctx, bom, lines)
    audit.note(ctx, changes=audit.diff({}, _view(ctx, bom), frozenset()))
    return str(bom.id)


def update_bom(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    """`mfg_bom.update`：只限草稿，否則 409 bom_locked；有 `lines` 時整份取代明細。"""
    master.only_keys(body, UPDATE_KEYS)
    bom = get_bom(ctx, rid, expect_version=version)
    if bom.status != DRAFT:
        raise _locked()
    before = _view(ctx, bom)
    parent = _load_item(ctx, bom.item_id)
    if parent.archived_at is not None:
        raise _item_archived(parent)
    if "base_qty" in body:
        bom.base_qty = _base_qty(body["base_qty"])
    if "notes" in body:
        bom.notes = master.text_value(body["notes"], field="notes", max_len=NOTES_MAX)
    if "lines" in body:
        lines = _parse_lines(ctx, body["lines"], parent)
        check_cycle(ctx, parent.id, {item.id for item, _ in lines})
        _replace_lines(ctx, bom, lines)
    _touch(ctx, bom)
    ctx.db.flush()
    audit.note(ctx, changes=audit.diff(before, _view(ctx, bom), frozenset()))
    return str(bom.id)


def activate_bom(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    """`mfg_bom.activate`：只限草稿或停用；檢查循環後，同主件原本使用中的版本改為停用。"""
    master.only_keys(body, frozenset())
    bom = get_bom(ctx, rid, expect_version=version)
    _status(bom, DRAFT, INACTIVE, verb="啟用")
    company_id = _company_id(ctx)
    parent = _load_item(ctx, bom.item_id)
    if parent.archived_at is not None:
        raise _item_archived(parent)
    lines = bom_lines(ctx.db, company_id, bom.id)
    components = items_by_id(ctx.db, company_id, {line.component_item_id for line in lines})
    for item in components.values():
        if item.archived_at is not None:
            raise _item_archived(item)
    check_cycle(ctx, parent.id, set(components))
    current = active_bom(ctx.db, company_id, parent.id)
    if current is not None:
        current.status = INACTIVE
        _touch(ctx, current)
        # 部分唯一索引：先讓舊版本離開 active，再啟用新版本
        ctx.db.flush()
    bom.status = ACTIVE
    bom.activated_at = ctx.now
    _touch(ctx, bom)
    return str(bom.id)


def deactivate_bom(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    """`mfg_bom.deactivate`：只限使用中。"""
    master.only_keys(body, frozenset())
    bom = get_bom(ctx, rid, expect_version=version)
    _status(bom, ACTIVE, verb="停用")
    bom.status = INACTIVE
    _touch(ctx, bom)
    return str(bom.id)


def copy_bom(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    """`mfg_bom.copy`：任何狀態都可以，產生下一版草稿，明細相同；回傳新版本的 id。"""
    master.only_keys(body, frozenset())
    source = get_bom(ctx, rid, expect_version=version)
    company_id = _company_id(ctx)
    parent = _load_item(ctx, source.item_id)
    bom = _new_bom(ctx, parent, Decimal(source.base_qty), source.notes)
    for line in bom_lines(ctx.db, company_id, source.id):
        ctx.db.add(
            MfgBomLineRow(
                workspace_id=company_id,
                bom_id=bom.id,
                line_no=line.line_no,
                component_item_id=line.component_item_id,
                qty=line.qty,
                scrap_pct=line.scrap_pct,
                backflush=line.backflush,
                notes=line.notes,
            )
        )
    ctx.db.flush()
    audit.note(
        ctx,
        target_id=str(bom.id),
        changes={"copied_from": str(source.id)} | audit.diff({}, _view(ctx, bom), frozenset()),
    )
    return str(bom.id)


# --- 輸出 -------------------------------------------------------------------------------


def _action(verb: str, label: str) -> dict[str, str]:
    return {"verb": verb, "label": label}


def _actions(bom: MfgBomRow) -> tuple[dict[str, str] | None, list[dict[str, str]]]:
    """草稿：啟用；使用中：複製成新版本、停用；停用：啟用，另可複製成新版本。"""
    copy = _action("copy", "複製成新版本")
    if bom.status == DRAFT:
        return _action("activate", "啟用"), []
    if bom.status == ACTIVE:
        return None, [copy, _action("deactivate", "停用")]
    return _action("activate", "啟用"), [copy]


def summary_out(bom: MfgBomRow, item: ItemRow | None) -> dict[str, Any]:
    return {
        "id": str(bom.id),
        "item_id": str(bom.item_id),
        "item_code": item.code if item else None,
        "item_name": item.name if item else None,
        "item_unit": item.stock_unit if item else None,
        "version": bom.version,
        "base_qty": format_qty(Decimal(bom.base_qty)),
        "status": bom.status,
        "status_label": STATUS_LABELS.get(bom.status, bom.status),
        "notes": bom.notes,
        "activated_at": clock.iso(bom.activated_at) if bom.activated_at is not None else None,
        "row_version": bom.row_version,
    }


def _line_out(line: MfgBomLineRow, comp: ItemRow | None) -> dict[str, Any]:
    return {
        "id": str(line.id),
        "line_no": line.line_no,
        "component_item_id": str(line.component_item_id),
        "code": comp.code if comp else None,
        "name": comp.name if comp else None,
        "unit": comp.stock_unit if comp else None,
        "qty": format_qty(line.qty),
        "scrap_pct": format_qty(Decimal(line.scrap_pct)),
        "backflush": line.backflush,
        "notes": line.notes,
    }


def bom_out(ctx: CommandContext, bom: MfgBomRow) -> dict[str, Any]:
    company_id = _company_id(ctx)
    lines = bom_lines(ctx.db, company_id, bom.id)
    found = items_by_id(
        ctx.db, company_id, {bom.item_id, *(line.component_item_id for line in lines)}
    )
    data = summary_out(bom, found.get(bom.item_id))
    data["created_at"] = clock.iso(bom.created_at)
    data["updated_at"] = clock.iso(bom.updated_at)
    data["lines"] = [_line_out(line, found.get(line.component_item_id)) for line in lines]
    data["next_action"], data["secondary_actions"] = _actions(bom)
    # 只留下目前身分能執行的動作（與單據相同的 `routes.gate_actions`）
    return routes.gate_actions(ctx, PREFIX, data)


def list_boms(
    ctx: CommandContext,
    *,
    item_id: str | None,
    status: str | None,
    cursor: str | None,
    limit: str | None,
) -> dict[str, Any]:
    """`{items, next_cursor}`，新建的在前（`seq DESC`）；游標是上一頁最後一列的 `seq`。"""
    company_id = _company_id(ctx)
    n = routes._limit(limit)
    stmt = select(MfgBomRow).where(MfgBomRow.workspace_id == company_id)
    if item_id:
        parsed = parse_id(item_id)
        ensure(parsed is not None, 422, "query_invalid", "查詢條件不正確")
        stmt = stmt.where(MfgBomRow.item_id == parsed)
    if status:
        ensure(status in STATUS_LABELS, 422, "query_invalid", "查詢條件不正確")
        stmt = stmt.where(MfgBomRow.status == status)
    if (before := master.cursor_value(cursor)) is not None:
        stmt = stmt.where(MfgBomRow.seq < before)
    rows = list(ctx.db.execute(stmt.order_by(MfgBomRow.seq.desc()).limit(n + 1)).scalars())
    more = len(rows) > n
    rows = rows[:n]
    found = items_by_id(ctx.db, company_id, {r.item_id for r in rows})
    return {
        "items": [summary_out(r, found.get(r.item_id)) for r in rows],
        "next_cursor": str(rows[-1].seq) if more and rows else None,
    }
