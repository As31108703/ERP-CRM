"""開放 API 測試的輔助（子專案 5 Task 8）：`OpenUser` 在 `ChnUser` 之上加入官網、API 金鑰、
webhook 端點與開放 API 的呼叫。

開放 API 以另一個沒有 cookie 的用戶端呼叫（只帶 `Authorization` 與 `Idempotency-Key`）。
"""

import runpy
import uuid
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.modules.channels import dispatch
from src.modules.developer.webhooks import WEBHOOK_EVENTS
from src.platform import events
from tests.erp.channels.helpers import ChnUser
from tests.erp.developer.helpers import DEV, HOOK_URL, run_jobs
from tests.erp.helpers import SHIPMENTS

OPEN = "/api/open/v1"
ALL_SCOPES = [
    "orders:write",
    "orders:read",
    "products:read",
    "inventory:read",
    "logistics:cvs_map",
    "events:read",
]
VERIFY_PY = (
    Path(__file__).resolve().parents[4] / "frontend/src/modules/developer/docs/examples/verify.py"
)


def verify_erp_signature() -> Any:
    """公開文件的 Python 範例（`runpy` 載入，與官網工程師拿到的同一份）。"""
    return runpy.run_path(str(VERIFY_PY))["verify_erp_signature"]


def order_body(external_order_id: str = "W1001", **overrides: Any) -> dict[str, Any]:
    """一張合法的官網訂單：A001 兩件、每件 150 元，運費 60 元，已收款。"""
    body: dict[str, Any] = {
        "external_order_id": external_order_id,
        "placed_at": "2026-11-18T10:00:00+08:00",
        "payment": {
            "status": "paid",
            "paid_at": "2026-11-18T10:01:00+08:00",
            "method_note": "信用卡",
        },
        "buyer": {"name": "林買家", "phone": "0911222333", "email": "buyer@example.com"},
        "recipient": {
            "name": "陳收件",
            "phone": "0922333444",
            "address": "臺北市中正區測試路 1 號",
        },
        "fulfillment": {"kind": "seller_home"},
        "lines": [{"code": "A001", "quantity": 2, "unit_price_cents": 15000}],
        "amounts": {"items_total": 300, "shipping_fee_buyer": 60, "order_total": 360},
    }
    body.update(overrides)
    return body


class OpenUser(ChnUser):
    """正式模式的 owner，加上官網的開放 API 操作。"""

    token: str = ""
    website_id: str = ""

    def __init__(self, app: FastAPI, engine: Engine, email: str, *, create: bool = True) -> None:
        super().__init__(app, engine, email, create=create)
        # 開放 API 的用戶端：沒有登入的 cookie
        self.api = TestClient(app, base_url="http://testserver")

    def ready_open(self, *, tax_id: str | None = None, scopes: list[str] | None = None) -> str:
        """建立公司（含電子發票）、官網通路帳號與一把綁定官網的金鑰，回傳公司 id。"""
        company = self.ready_channels(**({"tax_id": tax_id} if tax_id else {}))
        self.website_id = self.channel_account("website", "官網")
        self.token = self.new_key(scopes or ALL_SCOPES)
        return company

    def new_key(self, scopes: list[str], channel_account_id: str | None = None) -> str:
        body: dict[str, Any] = {"name": "官網", "scopes": scopes}
        if channel_account_id is not None:
            body["channel_account_id"] = channel_account_id
        res = self.post(f"{DEV}/keys", body)
        assert res.status_code == 200, res.text
        return str(res.json()["reveal"]["key"])

    def open_hook(self, url: str = HOOK_URL) -> str:
        """訂閱全部事件的 webhook 端點，回傳密鑰原文。"""
        res = self.post(f"{DEV}/webhooks", {"url": url, "events": list(WEBHOOK_EVENTS)})
        assert res.status_code == 200, res.text
        return str(res.json()["reveal"]["secret"])

    # --- 開放 API ---------------------------------------------------------------------

    def _auth(self, token: str | None) -> dict[str, str]:
        return {"Authorization": f"Bearer {token or self.token}"}

    def api_post(
        self,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        key: str | None = None,
        token: str | None = None,
    ) -> httpx.Response:
        headers = {**self._auth(token), "Idempotency-Key": key or uuid.uuid4().hex}
        return self.api.post(f"{OPEN}{path}", json=body or {}, headers=headers)

    def api_get(self, path: str, *, token: str | None = None) -> httpx.Response:
        return self.api.get(f"{OPEN}{path}", headers=self._auth(token))

    def create_order(self, body: dict[str, Any] | None = None, **kw: Any) -> httpx.Response:
        return self.api_post("/orders", body or order_body(), **kw)

    # --- 背景：事件分派與投遞 ---------------------------------------------------------

    def dispatch(self) -> int:
        """處理事件分派（`channels.dispatch`），再送出到期的 webhook。"""
        done = events.consume(self.engine, dispatch.NAME, settings=self.app_settings)
        run_jobs(self.engine, self.app_settings)
        return done

    def ship_with_tracking(self, sales_order_id: str, tracking_no: str = "TC123456789") -> str:
        """由訂單建立出貨單（帶物流單號）並過帳，回傳出貨單 id。"""
        shipment = self.create_doc(
            SHIPMENTS,
            {
                "source_kind": "sal_order",
                "source_id": sales_order_id,
                "carrier": "tcat",
                "tracking_no": tracking_no,
            },
        )
        res = self.verb(SHIPMENTS, shipment, "post")
        assert res.status_code == 200, res.text
        return shipment

    def channel_row(self, external_order_id: str) -> dict[str, Any]:
        with self.engine.connect() as conn:
            row = (
                conn.execute(
                    text(
                        "SELECT * FROM channel_order WHERE workspace_id = :w "
                        "AND external_order_id = :e"
                    ),
                    {"w": self.company_id, "e": external_order_id},
                )
                .mappings()
                .one()
            )
        return dict(row)

    def channel_order_ids(self) -> list[dict[str, Any]]:
        return self.rows("SELECT id FROM channel_order WHERE workspace_id = :w", w=self.company_id)

    def outbound(self) -> list[dict[str, Any]]:
        return self.rows(
            "SELECT * FROM outbound_event WHERE workspace_id = :w ORDER BY id",
            w=self.company_id,
        )
