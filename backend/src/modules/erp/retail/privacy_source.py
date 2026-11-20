"""零售會員：當事人資料的來源與「顯示完整個資」的目標（子專案 6 Task 20，preflight R-44）。

- 查找：Email、手機（`phone_key`）、會員編號（`member_no_key`）、紀錄編號。
- 停止利用並遮蔽：個資欄位（`members.PERSONAL_FIELDS`：姓名、電話、email、生日）改成刪除字樣
  （生日是日期，清空），比對用的 `phone_key` 一併清空，並封存。
"""

import uuid

from sqlalchemy import text
from sqlmodel import Session

from src.modules.erp.retail.entity import MemberRow
from src.modules.erp.retail.members import PERSONAL_FIELDS
from src.modules.privacy import mask, retention, sources
from src.platform.context import CommandContext

SOURCE = "retail"
TABLE = MemberRow.__tablename__
_MATCH = {
    "email": "lower(btrim(m.email)) = :v",
    "phone": sources.phone_sql("m.phone_key") + " = :v",
    "member_no": "m.member_no_key = :v",
    "record_id": "m.id::text = :v",
}


def find(
    db: Session, company_id: uuid.UUID, key: sources.SubjectKey, prior: list[sources.Hit]
) -> list[sources.Hit]:
    del prior
    where = _MATCH.get(key.kind)
    if where is None:
        return []
    rows = db.execute(
        text(
            "SELECT m.id, m.member_no FROM rtl_member m WHERE m.workspace_id = :c "
            f"AND {where} ORDER BY m.seq LIMIT 500"
        ),
        {"c": company_id, "v": key.value},
    ).all()
    return [
        sources.Hit(
            source=SOURCE,
            label="會員",
            target_table=TABLE,
            target_id=str(r.id),
            display=r.member_no,
            record_class="crm",
            doc_date=None,
        )
        for r in rows
    ]


def erase(ctx: CommandContext, hit: sources.Hit) -> bool:
    row = ctx.db.get(
        MemberRow, (ctx.require_workspace().id, uuid.UUID(hit.target_id)), with_for_update=True
    )
    if row is None:
        return False
    changed = False
    for name in sorted(PERSONAL_FIELDS):
        value = getattr(row, name)
        # 日期之類不是文字的個資欄位清空
        new = retention.erased_value(name, value) if isinstance(value, str) else None
        if new != value:
            setattr(row, name, new)
            changed = True
    if row.phone_key is not None:
        row.phone_key = None
        changed = True
    if row.archived_at is None:
        row.archived_at = ctx.now
        changed = True
    if changed:
        row.row_version += 1
        row.updated_at = ctx.now
        ctx.db.add(row)
    return changed


sources.register_source(
    SOURCE,
    find,
    label="會員",
    record_class="crm",
    order=30,
    table=TABLE,
    company_column="workspace_id",
    erase=erase,
    link="/erp/retail/members?record={id}",
)
mask.register_reveal("member", TABLE, "retail:read", company_column="workspace_id")
