"""保存期限清除的共用工具（子專案 5 Task 17）。

`delete_in_batches(db, table, where, params)`：以 `DELETE … WHERE ctid IN (SELECT ctid … LIMIT n)`
分批刪除，每批各自提交，直到沒有符合的列；停機很久或上線時帶入大量舊資料後的第一次清除也不會
變成一個很長的交易。`table` 與 `where` 是呼叫端寫死的 SQL 片段（不接受外部輸入），值一律走
`params`。回傳刪除的總列數。
"""

from typing import Any

from sqlalchemy import text
from sqlmodel import Session

BATCH = 5000


def delete_in_batches(
    db: Session, table: str, where: str, params: dict[str, Any], *, batch: int = BATCH
) -> int:
    statement = text(
        f"DELETE FROM {table} WHERE ctid IN (SELECT ctid FROM {table} WHERE {where} LIMIT :_batch)"
    )
    total = 0
    while True:
        deleted = db.execute(statement, {**params, "_batch": batch}).rowcount
        db.commit()
        total += deleted
        if deleted < batch:
            return total
