"""電子發票測試的輔助：`EinvUser` 在 `AccUser` 之上加入電子發票的操作。

後續 Task 只新增方法，不改既有方法的行為。
"""

import uuid
from datetime import datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.core import clock
from src.modules.erp import invoice_requests
from src.platform import pipeline
from src.platform.context import CommandContext
from tests.erp.accounting.helpers import AccUser
from tests.erp.helpers import SALES_ORDERS
from tests.erp.system_helpers import EMIT
from tests.job_helpers import run_due_once

SELLER = {
    "seller_name": "測試商行有限公司",
    "seller_address": "臺北市中正區重慶南路一段 1 號",
    "person_in_charge": "王大明",
    "phone": "02-2345-6789",
}
EINV = "/api/v1/einvoice"
# run_jobs 的上限：超過表示工作一直重新排入（測試寫錯或程式無窮重試）
MAX_JOBS = 500


class EinvUser(AccUser):
    """正式模式的使用者，加上電子發票的操作。"""

    def __init__(self, app: FastAPI, engine: Engine, email: str, *, create: bool = True) -> None:
        super().__init__(app, engine, email, create=create)
        self.app_settings: Settings = app.state.settings

    def ready_einvoice(self, industry: str = "retail", live: bool = True, **kw: Any) -> str:
        """建立公司（啟用 einvoice），直接寫入賣方資料與設定狀態，回傳公司 id。

        `live=True` 為已啟用（`live`，測試與正式連線都確認過）；`live=False` 為設定中
        （`testing`：賣方資料已填，還沒切換為正式），發票會建立但暫不送出。"""
        company_id = self.ready_books(industry, **kw)
        status = "live" if live else "testing"
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE einvoice_setting SET seller_name = :seller_name, "
                    "seller_address = :seller_address, person_in_charge = :person_in_charge, "
                    "phone = :phone, status = :status, test_ok_at = now(), "
                    "live_ok_at = CASE WHEN :live THEN now() END, "
                    "activated_at = CASE WHEN :live THEN now() END, "
                    "activated_by = CASE WHEN :live THEN CAST(:account AS uuid) END, "
                    "row_version = row_version + 1, updated_at = now() "
                    "WHERE company_id = :c"
                ),
                {
                    **SELLER,
                    "status": status,
                    "live": live,
                    "account": str(self.account_id),
                    "c": company_id,
                },
            )
        return company_id

    def make_request(
        self,
        kind: str,
        content: dict[str, Any],
        *,
        source_kind: str = "shipment",
        source_id: uuid.UUID | None = None,
        original_request_id: int | None = None,
    ) -> int:
        """以系統身分寫入一筆子專案 2 的發票請求（同交易呼叫已登記的處理器），回傳請求 id。

        沒給 `source_id` 時產生新的 uuid，單號依來源種類產生（裁定 R-7）。"""
        assert self.company_id is not None, "請先建立公司"
        assert source_kind in invoice_requests.SOURCE_KINDS
        source = source_id or uuid.uuid4()
        doc_no = f"{source_kind[:2].upper()}-T-{source.hex[:8]}"

        def handler(ctx: CommandContext, _payload: dict[str, Any]) -> str:
            row = invoice_requests.create(
                ctx,
                kind=kind,
                source_kind=source_kind,
                source_id=source,
                source_doc_no=doc_no,
                content=content,
                original_request_id=original_request_id,
            )
            return str(row.id)

        result = pipeline.run_system(
            self.engine,
            self.app_settings,
            company_id=uuid.UUID(self.company_id),
            action=EMIT,
            handler=handler,
            payload={},
            key=uuid.uuid4().hex,
        )
        assert result.result is not None
        return int(result.result)

    def run_jobs(self, kind: str | None = None) -> int:
        """反覆執行背景工作直到沒有可執行的工作，回傳執行的件數。"""
        total = 0
        while run_due_once(self.engine, self.app_settings, kind=kind):
            total += 1
            assert total <= MAX_JOBS, "背景工作一直沒有做完"
        return total

    def invoice(self, invoice_id: uuid.UUID | str) -> dict[str, Any]:
        """發票主檔的資料列（直接讀資料庫）。"""
        with self.engine.connect() as conn:
            row = (
                conn.execute(text("SELECT * FROM einvoice WHERE id = :i"), {"i": str(invoice_id)})
                .mappings()
                .one()
            )
        return dict(row)

    # --- Task 3 ------------------------------------------------------------------------

    def rows(self, sql: str, **params: Any) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            return [dict(r._mapping) for r in conn.execute(text(sql), params)]

    def sale_order(
        self, lines_minor: list[int] | None = None, *, confirm: bool = True, **fields: Any
    ) -> str:
        """建立商品、客戶與庫存，下一張含稅訂單（每個商品數量 1，單價依 `lines_minor`，
        預設一列 10,500 元），回傳訂單 id。`fields` 是訂單的其他表頭欄位（載具、買方等）；
        沒給買方時帶買方 Email（B2C 發票可以用會員載具交付）。"""
        tag = uuid.uuid4().hex[:6]
        main = self.main_warehouse()
        customer = self.create_customer(f"客戶{tag}")
        lines = []
        for i, minor in enumerate(lines_minor or [1050000]):
            item = self.item(f"商品{tag}-{i}", sale_price_minor=minor)
            self.stock(item, main, "100")
            lines.append({"item_id": item, "qty": "1", "unit_price_minor": minor})
        fields.setdefault("buyer", {"email": "buyer@example.com"})
        body = {"customer_id": customer, "lines": lines, "price_includes_tax": True, **fields}
        order = self.create_doc(SALES_ORDERS, body)
        if confirm:
            res = self.verb(SALES_ORDERS, order, "confirm")
            assert res.status_code == 200, res.text
        return order

    def sell(self, lines_minor: list[int] | None = None, **fields: Any) -> tuple[str, int]:
        """下訂單並出貨，回傳（出貨單 id, 開立請求 id）。"""
        shipment = self.ship(self.sale_order(lines_minor, **fields))
        [row] = self.rows("SELECT sale_request_id FROM sal_shipment WHERE id = :s", s=shipment)
        return shipment, int(row["sale_request_id"])

    def invoices_of(self, request_id: int) -> list[dict[str, Any]]:
        return self.rows(
            "SELECT * FROM einvoice WHERE request_id = :r ORDER BY created_at, id", r=request_id
        )

    def invoice_of(self, request_id: int) -> dict[str, Any]:
        [row] = self.invoices_of(request_id)
        return row

    def lines_of(self, invoice_id: uuid.UUID | str) -> list[dict[str, Any]]:
        return self.rows(
            "SELECT * FROM einvoice_line WHERE invoice_id = :i ORDER BY seq", i=str(invoice_id)
        )

    def events_of(self, event_type: str) -> list[dict[str, Any]]:
        return self.rows(
            "SELECT * FROM evt_business_event WHERE event_type = :t ORDER BY id", t=event_type
        )

    def jobs_of(self, kind: str) -> list[dict[str, Any]]:
        return self.rows("SELECT * FROM bg_job WHERE kind = :k ORDER BY id", k=kind)

    def make_due(self) -> None:
        """讓退避中的工作立刻可以再執行（測試不等真的時間過去）。"""
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE bg_job SET run_after = '2000-01-01T00:00:00Z' "
                    "WHERE status IN ('queued', 'failed')"
                )
            )

    def set_einvoice(self, **fields: Any) -> None:
        """直接改電子發票設定的欄位（例如 `auto_issue=False`）。"""
        assert self.company_id is not None
        sets = ", ".join(f"{k} = :{k}" for k in fields)
        with self.engine.begin() as conn:
            conn.execute(
                text(f"UPDATE einvoice_setting SET {sets} WHERE company_id = :c"),
                {**fields, "c": self.company_id},
            )

    # --- Task 5 ------------------------------------------------------------------------

    def sell_qty(self, unit_minor: int, qty: str, **fields: Any) -> tuple[str, int]:
        """一個商品、數量 `qty`、含稅單價 `unit_minor` 的訂單出貨；回傳（出貨單 id, 請求 id）。"""
        tag = uuid.uuid4().hex[:6]
        main = self.main_warehouse()
        customer = self.create_customer(f"客戶{tag}")
        item = self.item(f"商品{tag}", sale_price_minor=unit_minor)
        self.stock(item, main, "100")
        fields.setdefault("buyer", {"email": "buyer@example.com"})
        body = {
            "customer_id": customer,
            "lines": [{"item_id": item, "qty": qty, "unit_price_minor": unit_minor}],
            "price_includes_tax": True,
            **fields,
        }
        order = self.create_doc(SALES_ORDERS, body)
        res = self.verb(SALES_ORDERS, order, "confirm")
        assert res.status_code == 200, res.text
        shipment = self.ship(order)
        [row] = self.rows("SELECT sale_request_id FROM sal_shipment WHERE id = :s", s=shipment)
        return shipment, int(row["sale_request_id"])

    def einv_post(self, path: str, record_version: int, body: dict[str, Any]) -> httpx.Response:
        return self.post(f"{EINV}{path}", body, record_version=record_version)

    def void_invoice(self, invoice_id: Any, body: dict[str, Any]) -> httpx.Response:
        version = self.invoice(invoice_id)["row_version"]
        return self.einv_post(f"/invoices/{invoice_id}/void", version, body)

    def cancel_reissue(self, invoice_id: Any, body: dict[str, Any]) -> httpx.Response:
        version = self.invoice(invoice_id)["row_version"]
        return self.einv_post(f"/invoices/{invoice_id}/cancel-reissue", version, body)

    def manual_allowance(
        self, invoice_id: Any, total: int, reason: str = "價格調整"
    ) -> httpx.Response:
        """手動折讓一列應稅 `total` 元（發票口徑：B2C 含稅、B2B 未稅）。"""
        version = self.invoice(invoice_id)["row_version"]
        line = {"description": "折讓", "qty": "1", "unit_price_minor": total * 100}
        return self.einv_post(
            f"/invoices/{invoice_id}/allowances",
            version,
            {"reason": reason, "lines": [{**line, "tax_type": "taxable"}]},
        )

    def allowance_row(self, allowance_id: Any) -> dict[str, Any]:
        [row] = self.rows("SELECT * FROM einvoice_allowance WHERE id = :i", i=str(allowance_id))
        return row

    def allowances_of(self, invoice_id: Any) -> list[dict[str, Any]]:
        return self.rows(
            "SELECT * FROM einvoice_allowance WHERE invoice_id = :i ORDER BY created_at, id",
            i=str(invoice_id),
        )

    def void_allowance(
        self, allowance_id: Any, reason: str = "折讓開錯", *, acknowledge: bool = False
    ) -> httpx.Response:
        """作廢折讓單；`acknowledge` 送 `acknowledge_warning: true`（系統自動開立的折讓必填）。"""
        version = self.allowance_row(allowance_id)["row_version"]
        body: dict[str, Any] = {"reason": reason}
        if acknowledge:
            body["acknowledge_warning"] = True
        return self.einv_post(f"/allowances/{allowance_id}/void", version, body)

    def voids_of(self, invoice_id: Any) -> list[dict[str, Any]]:
        return self.rows(
            "SELECT * FROM einvoice_void WHERE invoice_id = :i ORDER BY created_at, id",
            i=str(invoice_id),
        )

    # --- Task 8 ------------------------------------------------------------------------

    def einv_settings(self) -> dict[str, Any]:
        res = self.get(f"{EINV}/settings")
        assert res.status_code == 200, res.text
        return res.json()

    def put_keys(
        self, environment: str, merchant_id: str, hash_key: str, hash_iv: str
    ) -> httpx.Response:
        body = {"merchant_id": merchant_id, "hash_key": hash_key, "hash_iv": hash_iv}
        return self.send("PUT", f"{EINV}/credentials/{environment}", body)

    def check_connection(self, environment: str) -> httpx.Response:
        return self.post(f"{EINV}/settings/test-connection", {"environment": environment})

    def trial(self, kind: str) -> httpx.Response:
        return self.post(f"{EINV}/trials", {"kind": kind})

    def void_trial(self, trial_id: str) -> httpx.Response:
        return self.post(f"{EINV}/trials/{trial_id}/void", {})

    def patch_einvoice(self, body: dict[str, Any]) -> httpx.Response:
        version = self.einv_settings()["row_version"]
        return self.patch(f"{EINV}/settings", body, record_version=version)

    def activate(self, confirm: bool = True) -> httpx.Response:
        return self.post(f"{EINV}/settings/activate", {"confirm": confirm})

    def go_live(
        self,
        merchant_id: str = "MERCHANT1",
        hash_key: str = "HK_TEST_KEY_00001",
        hash_iv: str = "IV_TEST_IV_000001",
    ) -> None:
        """走完設定精靈（金鑰、兩個環境的連線測試、B2C 與 B2B 試開並作廢）再啟用。
        賣方資料要先填好（例如 `ready_einvoice(live=False)`）。"""
        for environment in ("test", "live"):
            assert self.put_keys(environment, merchant_id, hash_key, hash_iv).status_code == 200
            res = self.check_connection(environment)
            assert res.status_code == 200, res.text
        for kind in ("b2c", "b2b"):
            trial_id = self.ok(self.trial(kind))["result"]
            res = self.void_trial(trial_id)
            assert res.status_code == 200, res.text
        res = self.activate()
        assert res.status_code == 200, res.text


class PinnedClock:
    """固定 `clock.utcnow`（裁定 R-9）；`set` 換時間並讓使用者重新登入（閒置逾時依這個時間）。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, when: datetime) -> None:
        self.now = when
        monkeypatch.setattr(clock, "utcnow", lambda: self.now)

    def set(self, when: datetime, *users: EinvUser) -> None:
        self.now = when
        for user in users:
            user.login()
