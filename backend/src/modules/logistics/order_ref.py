"""訂單編號 → 本系統的訂單（裁定 R-26：以權威鍵完全相符查詢，不依字首判斷）。

`resolve(ctx, ref) -> ResolvedOrder`，依序：
1. 本公司銷售訂單的 `doc_no`（例如 `SO-202611-0001`）；
2. 本公司出貨單的 `doc_no`（例如 `SH-202611-0003`；刷出貨單條碼），帶回出貨單；
3. 本公司所有通路帳號的平台訂單編號（`channel_order.external_order_id`，原樣比對）。

找不到 404 `order_ref_unknown`「找不到訂單 {ref}」；多個通路帳號都有同一個編號 → 409
`order_ref_ambiguous`（`detail.candidates: [{channel_order_id, channel_account_id,
account_label}]`）；平台訂單還沒轉成銷售訂單 → 409 `order_not_accepted`；出貨單不是由訂單轉出的
→ 409 `order_ref_no_order`。

輸入只做通用的機械正規化（NFKC、去除前後空白；條碼槍或全形輸入），沒有別名表。只讀不寫。
"""

import unicodedata
import uuid
from dataclasses import dataclass

from sqlalchemy import select

from src.core.problem import Problem
from src.modules.channels.entity import ChannelOrderRow
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.modules.erp.sales.entity import SalesOrderRow
from src.modules.erp.sales.shipment_entity import ShipmentRow
from src.platform.context import CommandContext

REF_MAX = 100


@dataclass(frozen=True)
class ResolvedOrder:
    channel_order_id: uuid.UUID | None
    sales_order_id: uuid.UUID
    shipment_id: uuid.UUID | None
    # 銷售訂單的單號（訊息用）
    sales_doc_no: str


def normalize(ref: object) -> str:
    """NFKC＋去除前後空白；空白或過長 422 `order_ref_invalid`（訊息不帶輸入值）。"""
    text = unicodedata.normalize("NFKC", ref).strip() if isinstance(ref, str) else ""
    if not text or len(text) > REF_MAX or any(ch.isspace() for ch in text):
        raise Problem(422, "order_ref_invalid", "訂單編號不正確")
    return text


def unknown(ref: str) -> Problem:
    return Problem(404, "order_ref_unknown", f"找不到訂單 {ref}")


def _channel_of(ctx: CommandContext, sales_order_id: uuid.UUID) -> uuid.UUID | None:
    return ctx.db.execute(
        select(ChannelOrderRow.id)
        .where(
            ChannelOrderRow.workspace_id == ctx.require_workspace().id,
            ChannelOrderRow.sales_order_id == sales_order_id,
        )
        .limit(1)
    ).scalar_one_or_none()


def _doc_no(ctx: CommandContext, sales_order_id: uuid.UUID) -> str:
    order = ctx.db.get(
        SalesOrderRow, {"workspace_id": ctx.require_workspace().id, "id": sales_order_id}
    )
    return order.doc_no if order is not None else ""


def resolve(ctx: CommandContext, ref: object) -> ResolvedOrder:
    text = normalize(ref)
    company_id = ctx.require_workspace().id
    order = ctx.db.execute(
        select(SalesOrderRow).where(
            SalesOrderRow.workspace_id == company_id, SalesOrderRow.doc_no == text
        )
    ).scalar_one_or_none()
    if order is not None:
        return ResolvedOrder(_channel_of(ctx, order.id), order.id, None, order.doc_no)
    shipment = ctx.db.execute(
        select(ShipmentRow).where(
            ShipmentRow.workspace_id == company_id, ShipmentRow.doc_no == text
        )
    ).scalar_one_or_none()
    if shipment is not None:
        if shipment.order_id is None:
            raise Problem(409, "order_ref_no_order", f"出貨單 {text} 不是由訂單轉出的")
        return ResolvedOrder(
            _channel_of(ctx, shipment.order_id),
            shipment.order_id,
            shipment.id,
            _doc_no(ctx, shipment.order_id),
        )
    rows = list(
        ctx.db.execute(
            select(ChannelOrderRow, ChannelAccountRow.display_name)
            .join(
                ChannelAccountRow,
                (ChannelAccountRow.company_id == ChannelOrderRow.workspace_id)
                & (ChannelAccountRow.id == ChannelOrderRow.channel_account_id),
            )
            .where(
                ChannelOrderRow.workspace_id == company_id,
                ChannelOrderRow.external_order_id == text,
            )
            .order_by(ChannelAccountRow.seq)  # type: ignore[arg-type]
        ).all()
    )
    if not rows:
        raise unknown(text)
    if len(rows) > 1:
        raise Problem(
            409,
            "order_ref_ambiguous",
            f"有多個通路都有訂單 {text}，請改用銷售訂單單號",
            detail={
                "candidates": [
                    {
                        "channel_order_id": str(row.id),
                        "channel_account_id": str(row.channel_account_id),
                        "account_label": label,
                    }
                    for row, label in rows
                ]
            },
        )
    row = rows[0][0]
    if row.sales_order_id is None:
        raise Problem(
            409,
            "order_not_accepted",
            f"平台訂單 {text} 還沒有轉成銷售訂單，請先到通路頁處理",
        )
    return ResolvedOrder(row.id, row.sales_order_id, None, _doc_no(ctx, row.sales_order_id))
