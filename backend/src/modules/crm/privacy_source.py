"""crm 客戶與聯絡人：當事人資料的來源與「顯示完整個資」的目標（子專案 6 Task 20，preflight R-44）。

- 查找：Email（去空白、不分大小寫）、手機（只留數字）、統一編號（客戶交易資料的統編）、紀錄編號；
  客戶關係資料（`crm` 類）。
- 停止利用並遮蔽：姓名與個資欄位（`personal.personal_fields`：電話、email）改成刪除字樣並封存
  （id 與其他欄位保留）；經 ORM 寫入，稽核照 `personal.py` 的宣告只記「已變更」。
"""

import uuid

from sqlalchemy import text
from sqlmodel import Session

from src.modules.crm.entity import CrmRecordRow
from src.modules.crm.personal import TABLE, personal_fields
from src.modules.privacy import mask, retention, sources
from src.platform.context import CommandContext

SOURCE = "crm"
COLLECTIONS = {"customers": "客戶", "contacts": "聯絡人"}
_MATCH = {
    "email": "lower(btrim(r.email)) = :v",
    "phone": sources.phone_sql("r.phone") + " = :v",
    "tax_id": (
        "r.id IN (SELECT p.party_id FROM party_trade_profile p "
        "WHERE p.company_id = r.workspace_id AND p.tax_id = :v)"
    ),
    "record_id": "r.id::text = :v",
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
            "SELECT r.id, r.collection, r.name FROM crm_record r WHERE r.workspace_id = :c "
            f"AND r.collection IN ('customers', 'contacts') AND {where} ORDER BY r.seq LIMIT 500"
        ),
        {"c": company_id, "v": key.value},
    ).all()
    return [
        sources.Hit(
            source=SOURCE,
            label=COLLECTIONS[r.collection],
            target_table=TABLE,
            target_id=str(r.id),
            display=r.name or "",
            record_class="crm",
            doc_date=None,
        )
        for r in rows
    ]


def erase(ctx: CommandContext, hit: sources.Hit) -> bool:
    row = ctx.db.get(
        CrmRecordRow, (ctx.require_workspace().id, uuid.UUID(hit.target_id)), with_for_update=True
    )
    if row is None:
        return False
    changed = False
    for name in sorted(personal_fields(row) | {"name"}):
        value = getattr(row, name)
        new = retention.erased_value(name, value)
        if new != value:
            setattr(row, name, new)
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
    label="客戶與聯絡人",
    record_class="crm",
    order=10,
    table=TABLE,
    company_column="workspace_id",
    erase=erase,
    link="/m/crm?record={id}",
)
mask.register_reveal("customer", TABLE, "crm:read", company_column="workspace_id")
mask.register_reveal("contact", TABLE, "crm:read", company_column="workspace_id")
