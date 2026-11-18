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


def _channels_of(
    ctx: CommandContext, sales_order_ids: set[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    if not sales_order_ids:
        return {}
    rows = ctx.db.execute(
        select(ChannelOrderRow.sales_order_id, ChannelOrderRow.id).where(
            ChannelOrderRow.workspace_id == ctx.require_workspace().id,
            ChannelOrderRow.sales_order_id.in_(sales_order_ids),  # type: ignore[union-attr]
        )
    ).all()
    return {so: co for so, co in rows if so is not None}


def _doc_nos(ctx: CommandContext, sales_order_ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not sales_order_ids:
        return {}
    rows = ctx.db.execute(
        select(SalesOrderRow.id, SalesOrderRow.doc_no).where(
            SalesOrderRow.workspace_id == ctx.require_workspace().id,
            SalesOrderRow.id.in_(sales_order_ids),  # type: ignore[attr-defined]
        )
    ).all()
    return dict(rows)


def resolve_many(ctx: CommandContext, refs: set[str]) -> dict[str, ResolvedOrder | Problem]:
    """一次查好多個已正規化的編號（託運單號檔案的預檢用；查詢數量與列數無關）。每個編號的結果
    與 `resolve` 相同：`ResolvedOrder`，或要拋出的 `Problem`。"""
    company_id = ctx.require_workspace().id
    out: dict[str, ResolvedOrder | Problem] = {}
    if not refs:
        return out
    orders = {
        no: oid
        for oid, no in ctx.db.execute(
            select(SalesOrderRow.id, SalesOrderRow.doc_no).where(
                SalesOrderRow.workspace_id == company_id,
                SalesOrderRow.doc_no.in_(refs),  # type: ignore[attr-defined]
            )
        ).all()
    }
    left = refs - set(orders)
    shipments = (
        {
            no: (sid, order_id)
            for sid, no, order_id in ctx.db.execute(
                select(ShipmentRow.id, ShipmentRow.doc_no, ShipmentRow.order_id).where(
                    ShipmentRow.workspace_id == company_id,
                    ShipmentRow.doc_no.in_(left),  # type: ignore[attr-defined]
                )
            ).all()
        }
        if left
        else {}
    )
    left -= set(shipments)
    channel: dict[str, list[tuple[ChannelOrderRow, str]]] = {}
    if left:
        for row, label in ctx.db.execute(
            select(ChannelOrderRow, ChannelAccountRow.display_name)
            .join(
                ChannelAccountRow,
                (ChannelAccountRow.company_id == ChannelOrderRow.workspace_id)
                & (ChannelAccountRow.id == ChannelOrderRow.channel_account_id),
            )
            .where(
                ChannelOrderRow.workspace_id == company_id,
                ChannelOrderRow.external_order_id.in_(left),  # type: ignore[attr-defined]
            )
            .order_by(ChannelAccountRow.seq)  # type: ignore[arg-type]
        ).all():
            channel.setdefault(row.external_order_id, []).append((row, label))
    so_ids = set(orders.values()) | {o for _s, o in shipments.values() if o is not None}
    so_ids |= {r.sales_order_id for rows in channel.values() for r, _ in rows if r.sales_order_id}
    links = _channels_of(ctx, set(orders.values()) | {o for _s, o in shipments.values() if o})
    doc_nos = _doc_nos(ctx, so_ids)
    for text in refs:
        if text in orders:
            oid = orders[text]
            out[text] = ResolvedOrder(links.get(oid), oid, None, text)
        elif text in shipments:
            sid, order_id = shipments[text]
            out[text] = (
                ResolvedOrder(links.get(order_id), order_id, sid, doc_nos.get(order_id, ""))
                if order_id is not None
                else Problem(409, "order_ref_no_order", f"出貨單 {text} 不是由訂單轉出的")
            )
        elif text not in channel:
            out[text] = unknown(text)
        elif len(channel[text]) > 1:
            out[text] = Problem(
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
                        for row, label in channel[text]
                    ]
                },
            )
        else:
            row = channel[text][0][0]
            out[text] = (
                ResolvedOrder(row.id, row.sales_order_id, None, doc_nos.get(row.sales_order_id, ""))
                if row.sales_order_id is not None
                else Problem(
                    409,
                    "order_not_accepted",
                    f"平台訂單 {text} 還沒有轉成銷售訂單，請先到通路頁處理",
                )
            )
    return out


def resolve(ctx: CommandContext, ref: object) -> ResolvedOrder:
    text = normalize(ref)
    found = resolve_many(ctx, {text})[text]
    if isinstance(found, Problem):
        raise found
    return found
