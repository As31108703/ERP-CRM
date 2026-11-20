"""方案設定（admin，細部設計 §5.5.1）：方案是設定資料（`billing_plan`），由平台後台維護。

- 清單含停用的方案與試用方案（`trial`）；
- 新增：`code`（小寫英文字母開頭，2–32 個小寫英數字或底線，之後不能改）、`name` 與各項限制；
- 修改：價格、人數、筆數、速率、模組、API 金鑰數、`active`（以及名稱與排序）。
  模組只能是正式版已登記的業務模組（`registry.PRODUCTION_MODULES`）。
  試用方案不能停用（新公司建立時一律從試用開始）。
降級或停用方案不刪除任何資料，已訂閱的公司照原方案計算到下一期（`billing` 的規則）。
"""

import re
from typing import Any

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import Session, col, select

from src.core.problem import Problem, ensure
from src.modules.billing import plans
from src.modules.billing.entity import PlanRow
from src.platform import registry

_CODE_RE = re.compile(r"[a-z][a-z0-9_]{1,31}", re.ASCII)
NAME_MAX = 50
PRICE_MAX = 100_000_000
COUNT_MAX = 100_000_000

# 可以修改的欄位（code 是主鍵，不能改）
_PRICE_FIELDS = (
    "monthly_price",
    "yearly_price",
    "extra_seat_monthly_price",
    "extra_seat_yearly_price",
)
_NULLABLE_COUNTS = ("seats", "record_limit", "api_keys")
FIELDS = (
    "name",
    *_PRICE_FIELDS,
    *_NULLABLE_COUNTS,
    "rate_limit_per_minute",
    "modules",
    "active",
    "sort",
)


def plan_out(row: PlanRow) -> dict[str, Any]:
    return {**plans.plan_out(row), "active": row.active, "sort": row.sort}


def module_options() -> list[dict[str, str]]:
    return plans.module_options()


def list_plans(db: Session) -> list[dict[str, Any]]:
    rows = db.exec(select(PlanRow).order_by(col(PlanRow.sort), col(PlanRow.code))).all()
    return [plan_out(r) for r in rows]


def _int(value: object, name: str, low: int, high: int) -> int:
    ensure(
        isinstance(value, int) and not isinstance(value, bool) and low <= value <= high,
        422,
        "payload_invalid",
        f"{name}需為 {low} 到 {high} 的整數",
    )
    return value  # type: ignore[return-value]


def _value(field: str, value: object) -> Any:
    if field == "name":
        ensure(
            isinstance(value, str) and 0 < len(value.strip()) <= NAME_MAX,
            422,
            "payload_invalid",
            f"方案名稱需為 1 到 {NAME_MAX} 個字",
        )
        return value.strip()  # type: ignore[union-attr]
    if field in _PRICE_FIELDS:
        return _int(value, "價格", 0, PRICE_MAX)
    if field in _NULLABLE_COUNTS:
        if value is None:
            return None
        low = 0 if field == "api_keys" else 1
        return _int(value, "人數、筆數與 API 金鑰數", low, COUNT_MAX)
    if field == "rate_limit_per_minute":
        return _int(value, "每分鐘寫入次數", 1, COUNT_MAX)
    if field == "sort":
        return _int(value, "排序", 0, 10_000)
    if field == "active":
        ensure(isinstance(value, bool), 422, "payload_invalid", "啟用狀態需為 true 或 false")
        return value
    # modules
    known = registry.PRODUCTION_MODULES
    ensure(
        isinstance(value, list) and all(isinstance(m, str) for m in value),
        422,
        "payload_invalid",
        "模組需為模組代碼的清單",
    )
    assert isinstance(value, list)
    unknown = sorted(set(value) - set(known))
    if unknown:
        message = "沒有這些模組：" + "、".join(unknown)
        raise Problem(422, "payload_invalid", message, detail={"unknown": unknown})
    # 依登記順序，去除重複
    return [m for m in known if m in set(value)]


def _changes(body: dict[str, Any], *, require: tuple[str, ...] = ()) -> dict[str, Any]:
    extra = sorted(set(body) - set(FIELDS) - {"code"})
    ensure(not extra, 422, "payload_invalid", "不能修改這些欄位：" + "、".join(extra))
    missing = [f for f in require if f not in body]
    ensure(not missing, 422, "payload_invalid", "缺少欄位：" + "、".join(missing))
    return {f: _value(f, body[f]) for f in FIELDS if f in body}


def create_plan(db: Session, body: dict[str, Any]) -> tuple[PlanRow, dict[str, Any]]:
    """`POST /plans`：新增方案（code 已存在 409 `plan_exists`）。回傳 (方案, 平台稽核的 detail)。"""
    code = body.get("code")
    ensure(
        isinstance(code, str) and _CODE_RE.fullmatch(code) is not None,
        422,
        "payload_invalid",
        "方案代碼需以小寫英文字母開頭，2 到 32 個小寫英數字或底線",
    )
    assert isinstance(code, str)
    values = _changes(body, require=("name", "monthly_price", "yearly_price", "modules"))
    defaults = PlanRow(code=code, **values)
    inserted = db.execute(
        pg_insert(PlanRow)
        .values(**{c.name: getattr(defaults, c.name) for c in PlanRow.__table__.columns})  # type: ignore[attr-defined]
        .on_conflict_do_nothing(index_elements=["code"])
        .returning(col(PlanRow.code))
    ).scalar()
    if inserted is None:
        raise Problem(409, "plan_exists", "已經有這個方案代碼")
    row = db.get(PlanRow, code, populate_existing=True)
    assert row is not None
    return row, {"code": code, "fields": sorted(values)}


def update_plan(db: Session, code: str, body: dict[str, Any]) -> tuple[PlanRow, dict[str, Any]]:
    """`PATCH /plans/{code}`：只改有給的欄位。回傳 (方案, 平台稽核的 detail：各欄位的前後值)。"""
    values = _changes({k: v for k, v in body.items() if k != "code"})
    ensure("code" not in body, 422, "payload_invalid", "方案代碼不能修改")
    ensure(bool(values), 422, "payload_invalid", "請至少修改一個欄位")
    row = db.get(PlanRow, code, with_for_update=True, populate_existing=True)
    if row is None:
        raise Problem(404, "plan_missing", "找不到這個方案")
    if code == plans.TRIAL and values.get("active") is False:
        raise Problem(409, "plan_trial_required", "試用方案不能停用：新公司建立時一律從試用開始")
    changes: dict[str, list[Any]] = {}
    for field, value in values.items():
        before = getattr(row, field)
        before = list(before) if field == "modules" else before
        if before != value:
            changes[field] = [before, value]
            setattr(row, field, value)
    db.add(row)
    db.flush()
    return row, {"code": code, "changes": changes}
