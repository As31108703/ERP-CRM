"""庫存餘額與異動的一致性檢查（子專案 2 §5.3）：`inv_balance.qty` 必須等於 `inv_move` 依
`(公司, 商品, 倉庫, lot_key)` 的加總。不在每個命令執行（避免全表掃描），只在測試結束時與每日
排程工作 `erp.consistency_check` 執行。"""

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

_CHECK = """
WITH m AS (
    SELECT workspace_id, item_id, warehouse_id, COALESCE(lot_id::text, '') AS lot_key,
           sum(qty) AS qty
    FROM inv_move {where}
    GROUP BY 1, 2, 3, 4
), b AS (
    SELECT workspace_id, item_id, warehouse_id, lot_key, qty FROM inv_balance {where}
)
SELECT COALESCE(b.workspace_id, m.workspace_id), COALESCE(b.item_id, m.item_id),
       COALESCE(b.warehouse_id, m.warehouse_id), COALESCE(b.lot_key, m.lot_key),
       COALESCE(b.qty, 0), COALESCE(m.qty, 0)
FROM b FULL OUTER JOIN m
  ON b.workspace_id = m.workspace_id AND b.item_id = m.item_id
 AND b.warehouse_id = m.warehouse_id AND b.lot_key = m.lot_key
WHERE COALESCE(b.qty, 0) <> COALESCE(m.qty, 0)
ORDER BY 1, 2, 3, 4
"""


def check(db: Session, company_id: uuid.UUID | None = None) -> list[dict[str, Any]]:
    """不一致的 `(公司, 商品, 倉庫, lot_key)`；一致時是空清單。"""
    where = "WHERE workspace_id = :c" if company_id is not None else ""
    params = {"c": company_id} if company_id is not None else {}
    rows = db.execute(text(_CHECK.format(where=where)), params).all()
    return [
        {
            "company_id": str(c),
            "item_id": str(i),
            "warehouse_id": str(w),
            "lot_key": k,
            "balance": str(Decimal(b)),
            "moves": str(Decimal(m)),
        }
        for c, i, w, k, b, m in rows
    ]
