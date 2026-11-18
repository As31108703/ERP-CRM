"""通路測試的輔助：`ChnUser` 在 `EinvUser` 之上加入通路的操作；`FakeAdapter` 與 `registered`
給測試登記假的轉接器（結束時恢復原本的登記）。

後續 Task 只新增方法，不改既有方法的行為。
"""

import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from decimal import Decimal
from typing import Any, ClassVar

from src.core import clock
from src.modules.channels.adapters import base
from src.modules.channels.adapters.base import BaseAdapter, ChannelAdapter, FileKind
from src.modules.channels.unified import UnifiedOrder, with_digest
from src.platform import pipeline
from tests.erp.einvoice.helpers import EinvUser
from tests.erp.helpers import CHANNELS

CHN = "/api/v1/channels"


class FakeAdapter(BaseAdapter):
    """測試用的轉接器：kind、能力、憑證種類與報表都可以在建立時指定。"""

    kind: ClassVar[str] = "shopee"
    capabilities: ClassVar[frozenset[str]] = frozenset({"file_orders"})
    credential_kind: ClassVar[str | None] = None
    sku_fix_hint: ClassVar[str] = "請到平台後台把貨號填成本系統的商品編號"
    rate_per_second: ClassVar[float] = 5.0

    def __init__(
        self,
        kind: str = "shopee",
        capabilities: Sequence[str] = ("file_orders",),
        credential_kind: str | None = None,
        file_kinds: Sequence[FileKind] = (),
    ) -> None:
        # 以實例屬性蓋過類別屬性（每個假轉接器各自的設定）
        self.kind = kind  # type: ignore[misc]
        self.capabilities = frozenset(capabilities)  # type: ignore[misc]
        self.credential_kind = credential_kind  # type: ignore[misc]
        self._file_kinds = list(file_kinds)

    def file_kinds(self) -> list[FileKind]:
        return list(self._file_kinds)


@contextmanager
def registered(adapter: ChannelAdapter) -> Iterator[ChannelAdapter]:
    """暫時登記 `adapter`，結束時恢復同一個 kind 原本的登記（沒有就移除）。"""
    prior = base.find_adapter(adapter.kind)
    base.register_adapter(adapter)
    try:
        yield adapter
    finally:
        base.unregister_adapter(adapter.kind)
        if prior is not None:
            base.register_adapter(prior)


def _merge(default: Any, override: Any) -> Any:
    if isinstance(default, dict) and isinstance(override, dict):
        return {k: _merge(default.get(k), v) for k, v in {**default, **override}.items()}
    return override


class ChnUser(EinvUser):
    """正式模式的使用者，加上通路的操作。"""

    last_channel_account_id: str | None = None
    last_outcome: Any = None

    def ready_channels(self, industry: str = "retail", **kw: Any) -> str:
        """建立公司（範本預設模組含 channels、logistics、developer、settlement_inbox，電子發票
        已啟用），回傳公司 id。`kw` 照傳給 `ready`（例如 `tax_id`）。"""
        return self.ready_einvoice(industry, **kw)

    def channel_account(self, kind: str, name: str, external_shop_id: str | None = None) -> str:
        """經子專案 2 的 HTTP 建立通路帳號，回傳 id。平台通路沒給店鋪編號時自動產生一個。"""
        body: dict[str, Any] = {"kind": kind, "display_name": name}
        if external_shop_id is None and kind != "website":
            external_shop_id = f"{kind}-{uuid.uuid4().hex[:10]}"
        if external_shop_id is not None:
            body["external_shop_id"] = external_shop_id
        account_id = self.create_doc(CHANNELS, body)
        self.last_channel_account_id = account_id
        return account_id

    def item(  # type: ignore[override]
        self,
        code: str = "測試商品",
        qty_on_hand: int = 0,
        price_cents: int = 10000,
        **fields: Any,
    ) -> str:
        """以商品編號建立商品（品名同編號、售價 `price_cents` 分），`qty_on_hand` 大於 0 時放進
        總倉，回傳商品 id。

        帶其他欄位（例如 `sale_price_minor`、`item_type`）時照上層 `ErpUser.item(name, **fields)`
        的行為（第一個參數是品名），讓繼承來的輔助方法照舊可用。"""
        if fields:
            return super().item(code, **fields)
        item_id = self.create_doc(
            "/api/v1/inventory/items",
            {"code": code, "name": code, "sale_price_minor": price_cents},
        )
        if qty_on_hand > 0:
            self.stock(item_id, self.main_warehouse(), str(qty_on_hand))
        return item_id

    def unified(self, **overrides: Any) -> UnifiedOrder:
        """一張統一訂單（預設兩行、待出貨、通路帳號是最後建立的那一個），已填好 `raw_digest`。

        `overrides` 是最上層的欄位；值是 dict 時與預設值逐層合併
        （例如 `source={"origin": "api"}`）。"""
        now = clock.utcnow()
        default: dict[str, Any] = {
            "source": {
                "channel_account_id": self.last_channel_account_id,
                "external_order_id": f"ORD-{uuid.uuid4().hex[:10].upper()}",
                "external_shop_id": None,
                "origin": "file",
                "observed_at": now,
            },
            "status": "awaiting_shipment",
            "placed_at": now,
            "paid_at": now,
            "buyer": {"account_name": "buyer01", "name": "王小明", "phone": "0912345678"},
            "recipient": {
                "name": "王小明",
                "phone": "0912345678",
                "address": "臺北市中正區重慶南路一段 1 號",
            },
            "fulfillment": {"kind": "seller_home", "carrier": "tcat"},
            "amounts": {
                "items_total": 300,
                "seller_discount": 0,
                "platform_discount": 0,
                "shipping_fee_buyer": 60,
                "order_total": 360,
            },
            "lines": [
                {
                    "external_line_id": "1",
                    "seller_sku": "A001",
                    "name": "商品 A001",
                    "quantity": Decimal("1"),
                    "unit_price_cents": 10000,
                    "line_discount": 0,
                },
                {
                    "external_line_id": "2",
                    "seller_sku": "A002",
                    "name": "商品 A002",
                    "quantity": Decimal("2"),
                    "unit_price_cents": 10000,
                    "line_discount": 0,
                },
            ],
        }
        data = _merge(default, overrides)
        return with_digest(UnifiedOrder.model_validate(data))

    def ingest(
        self,
        order: UnifiedOrder,
        key: str | None = None,
        *,
        on_behalf_of: str | uuid.UUID | None = None,
    ) -> pipeline.SystemResult:
        """以系統身分執行 `channels.ingest_order`（Task 6）：handler 是內含 `order` 的閉包，
        `payload` 只放識別用的鍵。這次執行的 `IngestOutcome` 存在 `last_outcome`（重送同一把
        key 時是 None）。"""
        from src.modules.channels import api as channels_api

        result, outcome = channels_api.run_ingest(
            self.engine,
            self.app_settings,
            company_id=uuid.UUID(self.company_id),
            order=order,
            source="test",
            key=key or uuid.uuid4().hex,
            on_behalf_of_account_id=uuid.UUID(str(on_behalf_of)) if on_behalf_of else None,
        )
        self.last_outcome = outcome
        return result

    # --- Task 3 ------------------------------------------------------------------------

    def channel_accounts(self) -> list[dict[str, Any]]:
        return self.ok(self.get(f"{CHN}/accounts"))["items"]

    def channel_account_view(self, account_id: str) -> dict[str, Any]:
        return next(a for a in self.channel_accounts() if a["channel_account_id"] == account_id)

    def connection_cmd(
        self,
        account_id: str,
        verb: str,
        body: dict[str, Any] | None = None,
        *,
        record_version: int | None = None,
    ) -> Any:
        """`connection`（PATCH，帶 `If-Match-Record`）、`pause`／`resume`（POST）、
        `credentials`（PUT）。`connection` 沒給版本時取通路頁目前的 `row_version`（看不到這個
        帳號時用 0）。"""
        path = f"{CHN}/accounts/{account_id}/{verb}"
        method = {"connection": "PATCH", "credentials": "PUT"}.get(verb, "POST")
        if verb == "connection" and record_version is None:
            found = [a for a in self.channel_accounts() if a["channel_account_id"] == account_id]
            record_version = found[0]["row_version"] if found else 0
        return self.send(method, path, body or {}, record_version=record_version)

    # --- Task 6 ------------------------------------------------------------------------

    def channel_orders(self, **query: str) -> dict[str, Any]:
        """`GET /channels/orders`（`query` 是篩選條件）。"""
        params = "&".join(f"{k}={v}" for k, v in query.items())
        return self.ok(self.get(f"{CHN}/orders" + (f"?{params}" if params else "")))

    def channel_order(self, order_id: str) -> dict[str, Any]:
        return self.ok(self.get(f"{CHN}/orders/{order_id}"))

    def order_cmd(
        self,
        order_id: str,
        verb: str,
        body: dict[str, Any] | None = None,
        *,
        record_version: int | None = None,
    ) -> Any:
        """`POST /channels/orders/{id}/{rematch|resolve}`；沒給版本時取詳情目前的 `row_version`
        （看不到時用 1）。"""
        if record_version is None:
            res = self.get(f"{CHN}/orders/{order_id}")
            record_version = res.json()["row_version"] if res.status_code == 200 else 1
        path = f"{CHN}/orders/{order_id}/{verb}"
        return self.post(path, body or {}, record_version=record_version)

    def attention_count(self) -> dict[str, Any]:
        return self.ok(self.get(f"{CHN}/attention/count"))

    # --- Task 7 ------------------------------------------------------------------------

    def upload_report(
        self, data: bytes, file_name: str, channel_account_id: str | None = None, **kw: Any
    ) -> Any:
        """`POST /channels/imports`（自動辨識平台與賣場），回傳 HTTP 回應。"""
        import base64

        body: dict[str, Any] = {
            "file_name": file_name,
            "content_base64": base64.b64encode(data).decode("ascii"),
        }
        if channel_account_id is not None:
            body["channel_account_id"] = channel_account_id
        return self.post(f"{CHN}/imports", body, **kw)

    def import_summary(self, batch_id: str) -> dict[str, Any]:
        return self.ok(self.get(f"{CHN}/imports/{batch_id}/summary"))

    def confirm_import(self, batch_id: str) -> Any:
        """框架的確認：`POST /api/v1/imports/batches/{id}/confirm`。"""
        return self.post(f"/api/v1/imports/batches/{batch_id}/confirm", {})

    # --- Task 9 ------------------------------------------------------------------------

    def upload_report_as(
        self, data: bytes, file_name: str, import_kind: str, channel_account_id: str | None = None
    ) -> Any:
        """`POST /channels/imports` 並指定報表種類（`import_kind`，辨識有多個候選時使用者選定）。"""
        import base64

        body: dict[str, Any] = {
            "file_name": file_name,
            "content_base64": base64.b64encode(data).decode("ascii"),
            "import_kind": import_kind,
        }
        if channel_account_id is not None:
            body["channel_account_id"] = channel_account_id
        return self.post(f"{CHN}/imports", body)
