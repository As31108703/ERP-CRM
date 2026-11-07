"""單號與主檔編號的取號（子專案 2 §5.2）。

`doc_sequence (company_id, doc_code, yyyymm, last_no)` 以 `INSERT … ON CONFLICT DO UPDATE …
RETURNING` 取號：同一列的並行取號由資料列鎖依序執行；取得後不回收（取號的交易回滾時，
號碼跟著回滾；已提交的號碼即使單據作廢也保留）。
"""

import uuid
from datetime import date

from sqlalchemy import text
from sqlmodel import Session

from src.platform.context import CommandContext

# 主檔編號（例如商品 P000001）與單號共用同一張表，年月固定為這個值
CODE_PERIOD = "000000"

_NEXT = text(
    """
    INSERT INTO doc_sequence (company_id, doc_code, yyyymm, last_no)
    VALUES (:company, :code, :yyyymm, 1)
    ON CONFLICT (company_id, doc_code, yyyymm)
    DO UPDATE SET last_no = doc_sequence.last_no + 1
    RETURNING last_no
    """
)


def _next(db: Session, company_id: uuid.UUID | str, code: str, yyyymm: str) -> int:
    params = {"company": str(company_id), "code": code, "yyyymm": yyyymm}
    return int(db.execute(_NEXT, params).scalar_one())


def next_doc_no(ctx: CommandContext, code: str, doc_date: date) -> str:
    """`{code}-{yyyymm}-{n:04d}`，例如 `SO-202611-0007`；超過 9999 自然變長。"""
    yyyymm = f"{doc_date.year:04d}{doc_date.month:02d}"
    n = _next(ctx.db, ctx.workspace_id, code, yyyymm)
    return f"{code}-{yyyymm}-{n:04d}"


def next_code_db(db: Session, company_id: uuid.UUID | str, prefix: str, width: int = 6) -> str:
    """主檔編號，例如 `P000001`（給建立公司的掛鉤這類沒有命令 context 的地方用）。"""
    n = _next(db, company_id, prefix, CODE_PERIOD)
    return f"{prefix}{n:0{width}d}"


def next_code(ctx: CommandContext, prefix: str, width: int = 6) -> str:
    """主檔編號，與 `next_code_db` 是同一個計數器。"""
    return next_code_db(ctx.db, ctx.workspace_id, prefix, width)
