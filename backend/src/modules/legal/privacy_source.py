"""同意紀錄的來源 IP：當事人資料的來源（子專案 6 final wave，T21 n-2）。

- 查找：老闆代表公司同意個資委託處理條款的紀錄（`legal_acceptance.company_id` 是這家公司），
  以代表同意的帳號 Email 找（去空白、不分大小寫）。帳號自己的同意（`company_id` 為 NULL）是平台
  與帳號之間的紀錄，不屬於任何公司，不在這裡。
- 個資欄位是 `ip`（`audit.register_table(..., personal=…)` 宣告）。
- 停止利用並遮蔽：`ip` 清成 NULL。同意紀錄是契約證據，trigger 拒絕其他任何修改，只放行把 IP
  清成 NULL（種類、版本、時間與帳號都不變）。
"""

import uuid
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.core import clock
from src.modules.legal.entity import KIND_LABELS, LegalAcceptanceRow
from src.modules.privacy import sources
from src.platform import audit
from src.platform.context import CommandContext

SOURCE = "legal_acceptance"
TABLE = LegalAcceptanceRow.__tablename__
LABEL = "條款同意紀錄"
PERSONAL = frozenset({"ip"})

audit.register_table(TABLE, (), personal=PERSONAL)


def find(
    db: Session, company_id: uuid.UUID, key: sources.SubjectKey, prior: list[sources.Hit]
) -> list[sources.Hit]:
    del prior
    if key.kind != "email":
        return []
    rows = db.execute(
        text(
            "SELECT l.id, l.document_kind, l.version, l.accepted_at FROM legal_acceptance l "
            "JOIN account a ON a.id = l.account_id "
            "WHERE l.company_id = :c AND lower(btrim(a.email)) = :v "
            "ORDER BY l.accepted_at, l.id LIMIT 500"
        ),
        {"c": company_id, "v": key.value},
    ).all()
    return [
        sources.Hit(
            source=SOURCE,
            label=LABEL,
            target_table=TABLE,
            target_id=str(r.id),
            display=(
                f"{KIND_LABELS.get(r.document_kind, r.document_kind)} 第 {r.version} 版"
                f"（{clock.slash_date(r.accepted_at)}）"
            ),
            record_class="crm",
            doc_date=None,
        )
        for r in rows
    ]


def erase(ctx: CommandContext, hit: sources.Hit) -> bool:
    """來源 IP 清成 NULL（trigger 唯一放行的修改）；已經是 NULL 時不改。"""
    result = ctx.db.execute(
        text(
            "UPDATE legal_acceptance SET ip = NULL "
            "WHERE company_id = :c AND id = :i AND ip IS NOT NULL"
        ),
        {"c": ctx.require_workspace().id, "i": int(hit.target_id)},
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


def export(db: Session, company_id: uuid.UUID, hit: sources.Hit) -> dict[str, Any] | None:
    row = db.execute(
        text(
            "SELECT document_kind, version, accepted_at, ip FROM legal_acceptance "
            "WHERE company_id = :c AND id = :i"
        ),
        {"c": company_id, "i": int(hit.target_id)},
    ).first()
    if row is None:
        return None
    return {
        "文件": KIND_LABELS.get(row.document_kind, row.document_kind),
        "版本": row.version,
        "同意時間": clock.iso(row.accepted_at),
        "來源 IP": row.ip,
    }


sources.register_source(
    SOURCE,
    find,
    label=LABEL,
    record_class="crm",
    order=95,
    table=TABLE,
    erase=erase,
    export=export,
)
