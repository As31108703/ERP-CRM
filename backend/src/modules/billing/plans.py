"""方案（`billing_plan`，細部設計 §5.5.1）：設定資料，由平台管理後台維護，不寫死在程式。

種子方案 `trial`、`standard`、`advanced` 由 migration 寫入（計畫裁定 21，價格 0）。`trial` 是
建立公司時自動開始的試用，不是可以選的方案。

`plan_for_module(db, module)` 是 `limits.register_plan_lookup` 的查詢：最便宜、而且含這個模組的
有效方案名稱（比 `monthly_price`，同價取 `sort`），給 403 plan_module 的訊息
「製造模組包含在進階方案」。
"""

from typing import Any

from sqlalchemy import any_, literal
from sqlmodel import Session, col, select

from src.modules.billing.entity import PlanRow

TRIAL = "trial"


def get(db: Session, code: str) -> PlanRow | None:
    return db.get(PlanRow, code)


def choosable(db: Session) -> list[PlanRow]:
    """可以選擇的方案：有效、不是試用，依 `sort`。"""
    return list(
        db.exec(
            select(PlanRow)
            .where(col(PlanRow.active).is_(True), col(PlanRow.code) != TRIAL)
            .order_by(col(PlanRow.sort), col(PlanRow.code))
        ).all()
    )


def plan_for_module(db: Session, module: str) -> str | None:
    """最便宜而且含 `module` 的可選方案名稱；沒有時 None（訊息改用通用句）。"""
    row = db.exec(
        select(PlanRow)
        .where(
            col(PlanRow.active).is_(True),
            col(PlanRow.code) != TRIAL,
            literal(module) == any_(col(PlanRow.modules)),
        )
        .order_by(col(PlanRow.monthly_price), col(PlanRow.sort), col(PlanRow.code))
        .limit(1)
    ).first()
    return row.name if row is not None else None


def plan_out(row: PlanRow) -> dict[str, Any]:
    return {
        "code": row.code,
        "name": row.name,
        "monthly_price": row.monthly_price,
        "yearly_price": row.yearly_price,
        "extra_seat_monthly_price": row.extra_seat_monthly_price,
        "extra_seat_yearly_price": row.extra_seat_yearly_price,
        "seats": row.seats,
        "record_limit": row.record_limit,
        "rate_limit_per_minute": row.rate_limit_per_minute,
        "modules": list(row.modules),
        "api_keys": row.api_keys,
    }
