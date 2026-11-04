"""給其他子專案呼叫的介面（藍圖）。

- `draft_counts(db, company_id, yyyymm)`（藍圖 #23 的 `erp.draft_counts`）：單據日期在這個月份、
  仍是草稿的單據張數，依單據種類（資料表名稱）；沒有草稿的種類不列出。
"""

import uuid

from sqlmodel import Session

from src.modules.erp.common import docs


def draft_counts(db: Session, company_id: uuid.UUID, yyyymm: str) -> dict[str, int]:
    return docs.draft_counts(db, company_id, yyyymm)
