"""會計給其他模組呼叫的介面（藍圖 #25 等）。其他模組只 import 這個檔案，不碰會計的內部。

- `period_locked(db, company_id, yyyymm) -> bool`：總帳期間是否已鎖定。目前一律 False；
  傳票與期間鎖定的 Task 實作。
"""

import uuid

from sqlmodel import Session


def period_locked(_db: Session, _company_id: uuid.UUID, _yyyymm: str) -> bool:
    """總帳期間是否已鎖定（`yyyymm`）。期間鎖定尚未實作前一律 False。"""
    return False
