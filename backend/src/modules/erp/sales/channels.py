"""通路帳號主檔的命令與查詢（子專案 2 §5.3，藍圖 #29）。

`(kind, external_shop_id)` 在同一家公司內唯一（使用者決定，migration 000515）：不同公司可以
登記同一個平台賣場編號，衝突檢查只看本公司（含已封存的帳號），不透露其他公司是否登記過。
官網（`website`）沒有店鋪編號。建立後通路種類不能改。
"""

import unicodedata
import uuid
from typing import Any

from sqlalchemy import select, text

from src.core import clock
from src.core.problem import Problem, ensure
from src.modules.erp.common import master
from src.modules.erp.inventory.entity import WarehouseRow
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.platform import audit
from src.platform.context import CommandContext

# 通路種類與白話名稱（輸出的 `kind_label`、`GET /erp/options` 都取自這裡）
KIND_LABELS: dict[str, str] = {
    "shopee": "蝦皮購物",
    "momo_supplier": "momo 供應商",
    "momo_store": "momo 店家",
    "pchome_24h": "PChome 24h",
    "website": "自家官網",
}
KINDS = tuple(KIND_LABELS)
NAME_MAX = 100
SHOP_ID_MAX = 100
# 不需要店鋪編號的通路種類（自家官網）；其他平台通路一定要填
SHOP_ID_OPTIONAL = frozenset({"website"})


def shop_id_required(kind: str) -> bool:
    """這種通路建立帳號時是否必須填店鋪編號（通路頁的平台清單也讀這個規則）。"""
    return kind not in SHOP_ID_OPTIONAL


ALLOWED_CREATE = frozenset({"kind", "display_name", "external_shop_id", "default_warehouse_id"})
ALLOWED_UPDATE = frozenset({"display_name", "external_shop_id", "default_warehouse_id"})

audit.register_table(
    ChannelAccountRow.__tablename__,
    ("kind", "display_name", "external_shop_id", "default_warehouse_id", "archived_at"),
)
audit.register_target("channel_account", "通路帳號")


def _missing() -> Problem:
    return Problem(404, "channel_account_missing", "找不到這個通路帳號")


def _taken() -> Problem:
    return Problem(
        409, "channel_account_taken", "你已經用這個店鋪編號建立過這個通路的帳號（含已封存的帳號）"
    )


def get_channel(
    ctx: CommandContext, rid: object, *, expect_version: int | None = None
) -> ChannelAccountRow:
    return master.load_row(
        ctx,
        ChannelAccountRow,
        {"company_id": ctx.require_workspace().id},
        rid,
        _missing(),
        expect_version=expect_version,
    )


def _shop_id(value: object) -> str | None:
    text_value = master.text_value(value, field="external_shop_id", max_len=SHOP_ID_MAX)
    # 通用機械正規化：NFKC 與前後空白；不改大小寫（店鋪編號可能區分大小寫）
    return unicodedata.normalize("NFKC", text_value).strip() if text_value else None


def _warehouse(ctx: CommandContext, value: object) -> uuid.UUID | None:
    warehouse_id = master.id_value(value, "default_warehouse_id")
    if warehouse_id is not None:
        row = ctx.db.get(
            WarehouseRow, {"workspace_id": ctx.require_workspace().id, "id": warehouse_id}
        )
        if row is None:
            raise Problem(404, "warehouse_missing", "找不到預設倉庫")
        if row.archived_at is not None:
            raise Problem(409, "record_archived", "這個倉庫已封存，不能設為預設倉庫")
    return warehouse_id


def _check_unique(
    ctx: CommandContext, kind: str, shop_id: str | None, exclude: uuid.UUID | None
) -> None:
    """本公司內檢查（含已封存的帳號）；先用 advisory lock 序列化同一家公司同一個店鋪編號的並行
    建立。資料庫的 `(company_id, kind, external_shop_id)` 唯一索引是最後防線。"""
    if shop_id is None:
        return
    company_id = ctx.require_workspace().id
    ctx.db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"channel:{company_id}:{kind}:{shop_id}"},
    )
    stmt = select(ChannelAccountRow.id).where(
        ChannelAccountRow.company_id == company_id,
        ChannelAccountRow.kind == kind,
        ChannelAccountRow.external_shop_id == shop_id,
    )
    if any(i != exclude for i in ctx.db.execute(stmt).scalars()):
        raise _taken()


def create_channel(ctx: CommandContext, body: dict[str, Any], *_: Any) -> str:
    master.only_keys(body, ALLOWED_CREATE)
    kind = body.get("kind")
    ensure(kind in KINDS, 422, "channel_kind_invalid", "通路種類不正確")
    name = master.text_value(
        body.get("display_name"), field="display_name", max_len=NAME_MAX, required=True
    )
    shop_id = _shop_id(body.get("external_shop_id"))
    ensure(
        not shop_id_required(kind) or shop_id is not None,
        422,
        "external_shop_id_required",
        "請填這個通路的店鋪編號",
    )
    warehouse_id = _warehouse(ctx, body.get("default_warehouse_id"))
    _check_unique(ctx, kind, shop_id, None)  # type: ignore[arg-type]
    row = ChannelAccountRow(
        company_id=ctx.require_workspace().id,
        kind=kind,
        display_name=name,
        external_shop_id=shop_id,
        default_warehouse_id=warehouse_id,
        created_at=ctx.now,
        updated_at=ctx.now,
    )
    ctx.db.add(row)
    ctx.db.flush()
    return str(row.id)


def update_channel(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    row = get_channel(ctx, rid, expect_version=version)
    ensure(row.archived_at is None, 409, "record_archived", "這筆資料已封存")
    master.only_keys(body, ALLOWED_UPDATE)
    if "display_name" in body:
        row.display_name = master.text_value(  # type: ignore[assignment]
            body["display_name"], field="display_name", max_len=NAME_MAX, required=True
        )
    if "external_shop_id" in body:
        shop_id = _shop_id(body["external_shop_id"])
        ensure(
            not shop_id_required(row.kind) or shop_id is not None,
            422,
            "external_shop_id_required",
            "請填這個通路的店鋪編號",
        )
        _check_unique(ctx, row.kind, shop_id, row.id)
        row.external_shop_id = shop_id
    if "default_warehouse_id" in body:
        row.default_warehouse_id = _warehouse(ctx, body["default_warehouse_id"])
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    return str(row.id)


def archive_channel(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    master.only_keys(body, frozenset())
    row = get_channel(ctx, rid, expect_version=version)
    ensure(row.archived_at is None, 409, "record_archived", "這筆資料已封存")
    row.archived_at = ctx.now
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    return str(row.id)


def channel_out(row: ChannelAccountRow) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "kind": row.kind,
        "kind_label": KIND_LABELS.get(row.kind, row.kind),
        "display_name": row.display_name,
        "external_shop_id": row.external_shop_id,
        "default_warehouse_id": (
            str(row.default_warehouse_id) if row.default_warehouse_id is not None else None
        ),
        "archived_at": clock.iso(row.archived_at) if row.archived_at is not None else None,
        "row_version": row.row_version,
    }


def list_channels(ctx: CommandContext, *, include_archived: bool) -> dict[str, Any]:
    stmt = select(ChannelAccountRow).where(
        ChannelAccountRow.company_id == ctx.require_workspace().id
    )
    if not include_archived:
        stmt = stmt.where(ChannelAccountRow.archived_at.is_(None))
    rows = ctx.db.execute(stmt.order_by(ChannelAccountRow.seq)).scalars()
    return {"items": [channel_out(r) for r in rows]}
