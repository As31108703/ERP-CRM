"""方案的筆數上限：哪些「集合」要計數、這次命令新增了哪些集合（計畫裁定 8、preflight R-12）。

- 集合由各模組在載入時以 `register_counted(name, label, count)` 登記，這裡不 import 任何
  `src.modules`（平台層不依賴業務模組）：crm 的正式集合、`docs.register_doc_table` 登記的單據表、
  `inv_item`、`inv_warehouse`、`rtl_member`。
- 集合名稱：資料表名稱；同一張表以 `collection` 欄位區分集合時（crm 的通用紀錄）是
  `"{資料表}.{collection}"`（`collection_key`）。
- `before_flush` 監聽器把 `Session.new` 的集合名稱記進 `db.info["inserted"]`；只有本次命令
  新增了該集合的列時才計數（修改既有資料不受上限影響）。只看 ORM 新增的物件：以 Core 語句
  （`insert(...)`／`pg_insert(...)`）直接寫入的列不會被記下，該次命令也就不檢查那個集合
  （例如託外加工自動建立的協力廠倉庫 `manufacturing/subcontract.py`）。
- `check_plan_records(ctx)`：命令管線在 handler 之後、一致性檢查之前呼叫。有方案或授權來源、
  `record_limit` 不是 None，且新增的集合筆數超過上限時 403 `plan_record_limit`。沒有來源時
  不做事（沿用地基的 422 `record_limit`，見 `records.record_limit`）。
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import event, func, select
from sqlalchemy.orm import Session as OrmSession
from sqlmodel import Session

from src.core.problem import Problem
from src.platform import limits
from src.platform.context import CommandContext

INSERTED_KEY = "inserted"


CountMany = Callable[[Session, list[uuid.UUID]], dict[uuid.UUID, int]]


@dataclass(frozen=True)
class Counted:
    name: str
    label: str
    count: Callable[[Session, uuid.UUID], int]
    # 一次算多家公司（平台後台的公司清單）；沒有時逐家呼叫 `count`
    count_many: CountMany | None = None


_COUNTED: dict[str, Counted] = {}


def register_counted(
    name: str,
    label: str,
    count: Callable[[Session, uuid.UUID], int],
    *,
    count_many: CountMany | None = None,
) -> None:
    """登記計數的集合（`label` 是訊息用的白話名稱，例如「商品」）。同名重複登記時取代。"""
    _COUNTED[name] = Counted(name, label, count, count_many)


def register_table(model: Any, label: str) -> None:
    """以資料表為集合登記（名稱是資料表名稱，筆數是這家公司的列數）。"""

    def count(db: Session, company_id: uuid.UUID) -> int:
        stmt = select(func.count()).select_from(model).where(model.workspace_id == company_id)
        return int(db.execute(stmt).scalar_one())

    def count_many(db: Session, company_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
        stmt = (
            select(model.workspace_id, func.count())
            .select_from(model)
            .where(model.workspace_id.in_(company_ids))
            .group_by(model.workspace_id)
        )
        return {row[0]: int(row[1]) for row in db.execute(stmt)}

    register_counted(model.__tablename__, label, count, count_many=count_many)


def collection_key(table: str, collection: str | None = None) -> str:
    return f"{table}.{collection}" if collection else table


def counted_collections() -> list[Counted]:
    """所有登記的集合，依名稱排序。"""
    return [_COUNTED[n] for n in sorted(_COUNTED)]


def _names_of(obj: Any) -> list[str]:
    table = getattr(obj, "__tablename__", None)
    if not isinstance(table, str):
        return []
    names = [table]
    collection = getattr(obj, "collection", None)
    if isinstance(collection, str) and collection:
        names.append(collection_key(table, collection))
    return names


@event.listens_for(OrmSession, "before_flush")
def _collect_inserted(session: OrmSession, _context: Any, _instances: Any) -> None:
    if not session.new:
        return
    inserted: set[str] = session.info.setdefault(INSERTED_KEY, set())
    for obj in session.new:
        inserted.update(_names_of(obj))


def inserted_collections(db: OrmSession) -> set[str]:
    """這個 Session 新增過列的集合名稱（含未登記的資料表）。"""
    return set(db.info.get(INSERTED_KEY, ()))


def check_plan_records(ctx: CommandContext) -> None:
    """本次命令新增的集合筆數超過方案上限時 403 `plan_record_limit`；沒有來源時不檢查。"""
    workspace = ctx.workspace
    if workspace is None or not limits.sourced(ctx):
        return
    limit = limits.for_company(ctx).record_limit
    if limit is None:
        return
    ctx.db.flush()
    for name in sorted(inserted_collections(ctx.db)):
        counted = _COUNTED.get(name)
        if counted is None:
            continue
        if counted.count(ctx.db, workspace.id) > limit:
            # 自架版沒有『方案與帳單』，筆數上限來自授權檔
            message = (
                f"{counted.label}已達授權上限 {limit} 筆，請老闆聯絡我們增加授權筆數"
                if ctx.settings.app.deployment == "self_hosted"
                else f"{counted.label}已達方案上限 {limit} 筆，請老闆到『方案與帳單』升級方案"
            )
            raise Problem(
                403,
                "plan_record_limit",
                message,
                detail={"collection": name, "limit": limit},
            )


def usage(db: Session, company_id: uuid.UUID) -> dict[str, int]:
    """每個登記集合目前的筆數。"""
    return {c.name: c.count(db, company_id) for c in counted_collections()}


def usage_many(db: Session, company_ids: list[uuid.UUID]) -> dict[uuid.UUID, dict[str, int]]:
    """多家公司各登記集合的筆數：有 `count_many` 的集合每個一次查詢，其他逐家計算。"""
    out: dict[uuid.UUID, dict[str, int]] = {c: {} for c in company_ids}
    if not company_ids:
        return out
    for counted in counted_collections():
        if counted.count_many is not None:
            found = counted.count_many(db, company_ids)
            for company_id in company_ids:
                out[company_id][counted.name] = found.get(company_id, 0)
        else:
            for company_id in company_ids:
                out[company_id][counted.name] = counted.count(db, company_id)
    return out
