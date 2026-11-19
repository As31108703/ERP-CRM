"""官網轉接器（細部設計 §5.4、§5.11）：官網訂單來自開放 API，不上傳報表、也不向官網抓單。

與平台訂單走同一套進件與「待處理」；開放 API 的路由與驗證在 `developer.open_api`。

`to_unified(order_in, account, now)`：開放 API 的訂單（已通過 `OpenOrderIn` 驗證與金額檢查）
→ 統一訂單，一律經 `unified.parse_order`（驗證錯誤是 `RowError`，不會變成 500）：
- `source`：通路帳號是金鑰綁定的官網，`origin = "open_api"`、`observed_at = now`；
  `external_shop_id` 一律是 None：內容雜湊（`raw_digest`，同一編號重送時判斷內容是否相同）只由
  請求本文與金鑰綁定的通路帳號決定，店家之後改了官網的賣場編號，同一份本文重送仍是 200；
- `status = "awaiting_shipment"`（官網只送已收款或貨到付款的訂單）；
- 付款：`paid` 的 `paid_at` 沒填時以下單時間記錄；`cod` 的取貨付款金額是訂單總額
  （子專案 2 據此記為 `cod`）；`cod` 而訂單總額是 0（全額折抵，取貨時不必付錢）視為已收款，
  `paid_at` 是下單時間；`method_note` 存成 `payment_note`；
- 品項：`seller_sku` 是商品編號 `code`（比對的權威鍵），品名沒填時用商品編號，
  `external_line_id` 是品項順序（1 起算）；
- 官網沒有平台折扣（`platform_discount = 0`）。
"""

from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar

from src.modules.channels.adapters.base import BaseAdapter, register_adapter
from src.modules.channels.unified import UnifiedOrder, parse_order
from src.modules.erp.sales.channel_entity import ChannelAccountRow

if TYPE_CHECKING:
    from src.modules.developer.open_api.models import OpenOrderIn


class WebsiteAdapter(BaseAdapter):
    kind: ClassVar[str] = "website"
    capabilities: ClassVar[frozenset[str]] = frozenset({"open_api"})
    credential_kind: ClassVar[str | None] = None
    sku_fix_hint: ClassVar[str] = "請官網工程師在送出訂單時，把商品貨號填成本系統的商品編號"
    rate_per_second: ClassVar[float] = 0.0


register_adapter(WebsiteAdapter())


def _blank(value: str | None) -> str | None:
    return value if value is not None and value.strip() else None


def to_unified(order_in: "OpenOrderIn", account: ChannelAccountRow, now: datetime) -> UnifiedOrder:
    payment = order_in.payment
    # 貨到付款但總額 0：沒有要收的錢，記為已收款（否則子專案 2 會記成 unpaid）
    paid = payment.status == "paid" or order_in.amounts.order_total == 0
    recipient = order_in.recipient
    hint = order_in.invoice_hint
    data: dict[str, Any] = {
        "source": {
            "channel_account_id": str(account.id),
            "external_order_id": order_in.external_order_id,
            "external_shop_id": None,
            "origin": "open_api",
            "observed_at": now,
        },
        "status": "awaiting_shipment",
        "placed_at": order_in.placed_at,
        "paid_at": (payment.paid_at or order_in.placed_at) if paid else None,
        "payment_note": _blank(payment.method_note),
        "buyer": order_in.buyer.model_dump(),
        "recipient": {
            "name": recipient.name,
            "phone": recipient.phone,
            "address": _blank(recipient.address),
            "cvs": recipient.cvs.model_dump() if recipient.cvs is not None else None,
        },
        "fulfillment": {
            "kind": order_in.fulfillment.kind,
            "carrier": order_in.fulfillment.carrier,
            "cod_amount": None if paid else order_in.amounts.order_total,
        },
        "amounts": {
            "items_total": order_in.amounts.items_total,
            "seller_discount": order_in.amounts.seller_discount,
            "platform_discount": 0,
            "shipping_fee_buyer": order_in.amounts.shipping_fee_buyer,
            "order_total": order_in.amounts.order_total,
        },
        "lines": [
            {
                "external_line_id": str(n),
                "seller_sku": line.code,
                "name": _blank(line.name) or line.code,
                "quantity": str(line.quantity),
                "unit_price_cents": line.unit_price_cents,
                "line_discount": line.line_discount,
            }
            for n, line in enumerate(order_in.lines, start=1)
        ],
        "invoice_hint": (
            {
                "buyer_tax_id": _blank(hint.buyer_tax_id),
                "carrier_type": _blank(hint.carrier_type),
                "carrier_id": _blank(hint.carrier_id),
                "npoban": _blank(hint.npoban),
            }
            if hint is not None
            else None
        ),
        "note": _blank(order_in.note),
    }
    return parse_order(data, row_no=0)
