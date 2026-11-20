"""客戶交易資料的地址：當事人資料的來源與「顯示完整個資」的目標（子專案 6 Task 20，R-44）。

- 查找：前面找到的客戶（crm 來源）的交易資料、統一編號、紀錄編號；有地址才列出。
- 停止利用並遮蔽：個資欄位（`service.PERSONAL`：發票與送貨地址）改成刪除字樣（統一編號是
  營業人的識別，不是個人資料，保留）。
"""

import uuid

from sqlalchemy import text
from sqlmodel import Session

from src.modules.erp.parties.entity import ProfileRow
from src.modules.erp.parties.service import PERSONAL
from src.modules.privacy import mask, retention, sources
from src.platform.context import CommandContext

SOURCE = "parties"
TABLE = ProfileRow.__tablename__


def find(
    db: Session, company_id: uuid.UUID, key: sources.SubjectKey, prior: list[sources.Hit]
) -> list[sources.Hit]:
    parties = sources.ids_of(prior, "crm_record")
    conds = ["p.party_id::text = ANY(CAST(:parties AS text[]))"]
    if key.kind == "tax_id":
        conds.append("p.tax_id = :v")
    elif key.kind == "record_id":
        conds.append("p.party_id::text = :v")
    rows = db.execute(
        text(
            "SELECT p.party_id, p.code FROM party_trade_profile p WHERE p.company_id = :c "
            "AND p.collection = 'customers' "
            "AND (p.billing_address IS NOT NULL OR p.shipping_address IS NOT NULL) "
            f"AND ({' OR '.join(conds)}) ORDER BY p.code LIMIT 500"
        ),
        {"c": company_id, "v": key.value, "parties": parties},
    ).all()
    return [
        sources.Hit(
            source=SOURCE,
            label="客戶交易資料",
            target_table=TABLE,
            target_id=str(r.party_id),
            display=r.code,
            record_class="crm",
            doc_date=None,
        )
        for r in rows
    ]


def erase(ctx: CommandContext, hit: sources.Hit) -> bool:
    row = ctx.db.get(
        ProfileRow, (ctx.require_workspace().id, uuid.UUID(hit.target_id)), with_for_update=True
    )
    if row is None:
        return False
    changed = False
    for name in sorted(PERSONAL):
        value = getattr(row, name)
        new = retention.erased_value(name, value)
        if new != value:
            setattr(row, name, new)
            changed = True
    if changed:
        row.row_version += 1
        row.updated_at = ctx.now
        ctx.db.add(row)
    return changed


sources.register_source(
    SOURCE,
    find,
    label="客戶交易資料",
    record_class="crm",
    order=20,
    table=TABLE,
    id_column="party_id",
    erase=erase,
    link="/m/crm?record={id}",
)
mask.register_reveal("customer_profile", TABLE, "crm:read", id_column="party_id")
