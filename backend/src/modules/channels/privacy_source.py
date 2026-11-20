"""平台訂單：當事人資料的來源與「顯示完整個資」的目標（子專案 6 Task 20，preflight R-44）。

- 查找：轉成的銷售訂單是前面找到的訂單，或買方、收件人的 Email、手機相符，或紀錄編號
  （id 或平台訂單編號）。帳務單據（`voucher`）：停止利用時內容不改，只限制顯示並登記保存期滿
  清除：買方與收件人的文字鍵（超商門市除外）、買家備註與發票載具號碼。平台訂單另有自己的遮蔽
  （`channels.purge_pii`：結案 180 天、或建立 365 天後），通常早於保存期滿。
"""

import uuid
from datetime import date
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.core import clock
from src.modules.channels import retention
from src.modules.channels.entity import ChannelOrderRow
from src.modules.privacy import mask, sources

SOURCE = "channels"
TABLE = ChannelOrderRow.__tablename__
PARTIES = ("buyer", "recipient")
# 超商門市不是個人資料（`privacy.mask_person` 也保留）
KEEP = frozenset({"cvs"})
_MATCH = {
    "email": (
        "(lower(btrim(o.unified #>> '{buyer,email}')) = :v "
        "OR lower(btrim(o.unified #>> '{recipient,email}')) = :v)"
    ),
    "phone": (
        "("
        + sources.phone_sql("o.unified #>> '{buyer,phone}'")
        + " = :v OR "
        + sources.phone_sql("o.unified #>> '{recipient,phone}'")
        + " = :v)"
    ),
    "record_id": "(o.id::text = :v OR upper(o.external_order_id) = :v)",
}


def _order_date(unified: dict[str, Any], created: Any) -> date:
    """單據日期：與 R-47 遮蔽相同的訂單日期（`retention.ordered_at`），以台北日期計。"""
    return retention.ordered_at(unified, created).astimezone(clock.TAIPEI).date()


def find(
    db: Session, company_id: uuid.UUID, key: sources.SubjectKey, prior: list[sources.Hit]
) -> list[sources.Hit]:
    conds = ["o.sales_order_id::text = ANY(CAST(:orders AS text[]))"]
    if (match := _MATCH.get(key.kind)) is not None:
        conds.append(match)
    rows = db.execute(
        text(
            "SELECT o.id, o.external_order_id, o.unified, o.created_at FROM channel_order o "
            f"WHERE o.workspace_id = :c AND ({' OR '.join(conds)}) ORDER BY o.created_at, o.id "
            "LIMIT 500"
        ),
        {"c": company_id, "v": key.value, "orders": sources.ids_of(prior, "sal_order")},
    ).all()
    return [
        sources.Hit(
            source=SOURCE,
            label="平台訂單",
            target_table=TABLE,
            target_id=str(r.id),
            display=r.external_order_id,
            record_class="voucher",
            doc_date=_order_date(r.unified or {}, r.created_at),
        )
        for r in rows
    ]


def personal_paths(unified: dict[str, Any]) -> list[str]:
    """平台訂單內容中有值的個資位置（`unified.買方.鍵`、買家備註、發票載具號碼）。"""
    paths: list[str] = []
    for party in PARTIES:
        data = unified.get(party)
        if isinstance(data, dict):
            paths.extend(
                f"unified.{party}.{k}"
                for k, v in data.items()
                if k not in KEEP and isinstance(v, str) and v
            )
    if isinstance(unified.get("note"), str) and unified["note"]:
        paths.append("unified.note")
    hint = unified.get("invoice_hint")
    if isinstance(hint, dict) and isinstance(hint.get("carrier_id"), str) and hint["carrier_id"]:
        paths.append("unified.invoice_hint.carrier_id")
    return sorted(paths)


def retain(db: Session, company_id: uuid.UUID, hit: sources.Hit) -> list[sources.RetainTarget]:
    row = sources.fetch_row(db, TABLE, "id", "workspace_id", company_id, hit.target_id)
    if row is None:
        return []
    paths = personal_paths(row.get("unified") or {})
    return [sources.RetainTarget(TABLE, hit.target_id, (), tuple(paths))]


def restricted_unified(unified: dict[str, Any]) -> dict[str, Any]:
    """限制顯示：買方與收件人的文字（超商門市除外）、買家備註與載具號碼改成 None。"""
    out = dict(unified)
    for party in PARTIES:
        data = out.get(party)
        if isinstance(data, dict):
            out[party] = {k: (v if k in KEEP else mask.blank_personal(v)) for k, v in data.items()}
    if "note" in out:
        out["note"] = None
    hint = out.get("invoice_hint")
    if isinstance(hint, dict) and "carrier_id" in hint:
        out["invoice_hint"] = {**hint, "carrier_id": None}
    return out


sources.register_source(
    SOURCE,
    find,
    label="平台訂單",
    record_class="voucher",
    order=70,
    table=TABLE,
    company_column="workspace_id",
    retain=retain,
    link="/erp/channels/orders/{id}",
)
mask.register_reveal("channel_order", TABLE, "channels:read", company_column="workspace_id")
