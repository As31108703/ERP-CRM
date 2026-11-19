"""物流測試的輔助：`LogUser` 在 `ChnUser` 之上加入物流的操作；`FakeEcpay` 給測試登記一個有
API 憑證的假轉接器（綠界的真轉接器在 Task 13）。"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, ClassVar

import httpx

from src.modules.logistics.adapters import base
from src.modules.logistics.adapters.base import BaseLogisticsAdapter
from src.platform import credentials
from tests.erp.channels.helpers import ChnUser

LOG = "/api/v1/logistics"
FAKE_CREDENTIAL = "test_logistics_api"


class FakeEcpay(BaseLogisticsAdapter):
    provider: ClassVar[str] = "ecpay"
    capabilities: ClassVar[frozenset[str]] = frozenset({"create", "status_push"})
    credential_kind: ClassVar[str | None] = FAKE_CREDENTIAL


@contextmanager
def fake_ecpay() -> Iterator[FakeEcpay]:
    credentials.register_kind(
        FAKE_CREDENTIAL,
        ("merchant_id", "hash_key", "hash_iv"),
        "hash_key",
        {"merchant_id": "特店編號", "hash_key": "HashKey", "hash_iv": "HashIV"},
    )
    prior = base.find_logistics_adapter("ecpay")
    adapter = FakeEcpay()
    base.register_logistics_adapter(adapter)
    try:
        yield adapter
    finally:
        base.unregister_logistics_adapter("ecpay")
        if prior is not None:
            base.register_logistics_adapter(prior)


class LogUser(ChnUser):
    """正式模式的使用者，加上物流的操作。"""

    def put(self, path: str, body: dict[str, Any] | None = None, **kw: Any) -> httpx.Response:
        return self.send("PUT", path, body, **kw)

    def logistics_accounts(self) -> list[dict[str, Any]]:
        return self.ok(self.get(f"{LOG}/accounts"))["items"]

    def new_logistics_account(self, **body: Any) -> httpx.Response:
        return self.post(f"{LOG}/accounts", body)

    def attach(self, order_ref: str, tracking: str, carrier: str = "hct") -> httpx.Response:
        body = {"order_ref": order_ref, "carrier": carrier, "tracking_number": tracking}
        return self.post(f"{LOG}/consignments/attach", body)

    def scan(self, order_barcode: str, tracking: str, carrier: str = "hct") -> httpx.Response:
        body = {"order_barcode": order_barcode, "tracking_barcode": tracking, "carrier": carrier}
        return self.post(f"{LOG}/scan", body)

    def consignments(self, **query: str) -> dict[str, Any]:
        params = "&".join(f"{k}={v}" for k, v in query.items())
        return self.ok(self.get(f"{LOG}/consignments" + (f"?{params}" if params else "")))

    def accepted(self, external_order_id: str | None = None, **overrides: Any) -> dict[str, Any]:
        """進件一張待出貨的平台訂單（最後建立的通路帳號），回傳 `{channel_order_id,
        sales_order_id, doc_no, external_order_id}`。"""
        ext = external_order_id or f"ORD-{uuid.uuid4().hex[:8].upper()}"
        self.ingest(self.unified(source={"external_order_id": ext}, **overrides))
        outcome = self.last_outcome
        assert outcome is not None and outcome.sales_order_id is not None, outcome
        [order] = self.rows("SELECT doc_no FROM sal_order WHERE id = :i", i=outcome.sales_order_id)
        return {
            "channel_order_id": str(outcome.channel_order_id),
            "sales_order_id": str(outcome.sales_order_id),
            "doc_no": order["doc_no"],
            "external_order_id": ext,
        }

    def item_id(self, code: str) -> str:
        [row] = self.rows(
            "SELECT id FROM inv_item WHERE workspace_id = :c AND code = :k",
            c=self.company_id,
            k=code,
        )
        return str(row["id"])

    def shipments_of(self, sales_order_id: str) -> list[dict[str, Any]]:
        return self.rows(
            "SELECT id, doc_no, status, carrier, tracking_no FROM sal_shipment "
            "WHERE order_id = :o ORDER BY seq",
            o=sales_order_id,
        )

    def events(self, event_type: str) -> list[dict[str, Any]]:
        return self.rows(
            "SELECT payload FROM evt_business_event WHERE company_id = :c AND event_type = :t "
            "ORDER BY seq",
            c=self.company_id,
            t=event_type,
        )
