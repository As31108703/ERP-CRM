"""正式版進銷存測試的輔助：建立公司、單據的共同 HTTP 形狀，以及直接以命令 context 呼叫元件。

後續 Task 只在 `ErpUser` 新增方法，不改既有方法的行為。
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
from fastapi import FastAPI
from sqlalchemy import Engine
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.platform.context import CommandContext, WorkspaceRow
from tests.prod_helpers import TAX_IDS, User

ERP_SETTINGS = "/api/v1/erp/settings"
ITEMS = "/api/v1/inventory/items"
WAREHOUSES = "/api/v1/inventory/warehouses"
OPENINGS = "/api/v1/inventory/openings"
TRANSFERS = "/api/v1/inventory/transfers"
ADJUSTMENTS = "/api/v1/inventory/adjustments"
COUNTS = "/api/v1/inventory/counts"
SUPPLIERS = "/api/v1/purchasing/suppliers"
ORDERS = "/api/v1/purchasing/orders"
RECEIPTS = "/api/v1/purchasing/receipts"
RETURNS = "/api/v1/purchasing/returns"
REPLENISHMENT = "/api/v1/purchasing/replenishment"
QUOTES = "/api/v1/sales/quotes"
SALES_ORDERS = "/api/v1/sales/sales-orders"
CHANNELS = "/api/v1/sales/channel-accounts"
DEALS = "/api/v1/crm/deals"
SHIPMENTS = "/api/v1/sales/shipments"
SALES_RETURNS = "/api/v1/sales/returns"
MEMBERS = "/api/v1/retail/members"
PRICE_RULES = "/api/v1/retail/price-rules"
STORE_SALES = "/api/v1/retail/store-sales"
IMPORTS = "/api/v1/imports"
PERIODS = "/api/v1/costing/periods"
BOMS = "/api/v1/manufacturing/boms"
WORK_ORDERS = "/api/v1/manufacturing/work-orders"
ISSUES = "/api/v1/manufacturing/issues"
MAT_RETURNS = "/api/v1/manufacturing/returns"
FG_RECEIPTS = "/api/v1/manufacturing/fg-receipts"
DAILY_REPORT = "/api/v1/manufacturing/daily-report"


class ErpUser(User):
    """正式模式的使用者，加上單據的共同操作。"""

    def __init__(self, app: FastAPI, engine: Engine, email: str, *, create: bool = True) -> None:
        super().__init__(app, engine, email, create=create)
        self.engine = engine

    def ready(self, industry: str = "retail", tax_id: str = TAX_IDS[0]) -> str:
        """建立公司（並切換到這家公司），回傳公司 id。"""
        return self.create_company(tax_id, industry=industry)

    def ok(self, res: httpx.Response) -> dict[str, Any]:
        assert res.status_code == 200, res.text
        return res.json()

    def doc(self, base: str, doc_id: str) -> dict[str, Any]:
        return self.ok(self.get(f"{base}/{doc_id}"))

    def create_doc(self, base: str, body: dict[str, Any]) -> str:
        return self.ok(self.post(base, body))["result"]

    def verb(
        self, base: str, doc_id: str, verb: str, body: dict[str, Any] | None = None
    ) -> httpx.Response:
        """`POST {base}/{id}/{verb}`，自動帶單據目前的 row_version。"""
        version = self.doc(base, doc_id)["row_version"]
        return self.post(f"{base}/{doc_id}/{verb}", body, record_version=version)

    def settings(self) -> dict[str, Any]:
        return self.ok(self.get(ERP_SETTINGS))

    # --- 庫存（Task 7） -----------------------------------------------------------------

    def opening_date(self) -> str:
        return self.settings()["opening_date"]

    def item(self, name: str = "測試商品", **fields: Any) -> str:
        return self.create_doc(ITEMS, {"name": name, **fields})

    def main_warehouse(self) -> str:
        houses = self.ok(self.get(WAREHOUSES))["items"]
        return next(h["id"] for h in houses if h["name"] == "總倉")

    def warehouse(self, name: str, **fields: Any) -> str:
        return self.create_doc(WAREHOUSES, {"name": name, **fields})

    def post_doc(self, base: str, body: dict[str, Any]) -> str:
        """建立並過帳一張單據，回傳單據 id。"""
        doc_id = self.create_doc(base, body)
        res = self.verb(base, doc_id, "post")
        assert res.status_code == 200, res.text
        return doc_id

    def stock(
        self,
        item: str,
        warehouse: str,
        qty: str,
        *,
        unit_cost_minor: int = 0,
        lot_no: str | None = None,
        expiry_date: str | None = None,
    ) -> str:
        """以過帳的期初開帳單放入庫存，回傳開帳單 id。"""
        line: dict[str, Any] = {
            "item_id": item,
            "warehouse_id": warehouse,
            "qty": qty,
            "unit_cost_minor": unit_cost_minor,
        }
        if lot_no is not None:
            line["lot_no"] = lot_no
        if expiry_date is not None:
            line["expiry_date"] = expiry_date
        return self.post_doc(OPENINGS, {"lines": [line]})

    def balances(self, warehouse: str | None = None) -> dict[tuple[str, str], str]:
        """(商品 id, 倉庫 id) → 在庫數量。"""
        path = "/api/v1/inventory/balances?limit=200"
        if warehouse is not None:
            path += f"&warehouse_id={warehouse}"
        rows = self.ok(self.get(path))["items"]
        return {(r["item_id"], r["warehouse_id"]): r["on_hand"] for r in rows}

    # --- 採購（Task 9） -----------------------------------------------------------------

    def supplier(self, name: str = "供應商甲", **profile: Any) -> str:
        """建立供應商（`profile` 是交易資料欄位），回傳供應商 id。"""
        return self.create_doc(SUPPLIERS, {"name": name, "profile": profile})

    def update_doc(self, base: str, doc_id: str, body: dict[str, Any]) -> httpx.Response:
        """`PATCH {base}/{id}`，自動帶單據目前的 row_version。"""
        version = self.doc(base, doc_id)["row_version"]
        return self.patch(f"{base}/{doc_id}", body, record_version=version)

    # --- 銷售（Task 10） ----------------------------------------------------------------

    def available(self, item: str) -> str | None:
        """商品的可售量（勞務與找不到的商品為 None）。"""
        rows = self.ok(self.get(f"/api/v1/inventory/available?item_ids={item}"))["items"]
        return rows[0]["available"] if rows else None

    def deal(self, customer: str, name: str = "年度合約", **fields: Any) -> str:
        body = {"name": name, "customer_id": customer, "status": "new", **fields}
        return self.create_doc(DEALS, body)

    def deal_item(self, deal: str) -> dict[str, Any]:
        rows = self.ok(self.get("/api/v1/crm/records?collection=deals&include_archived=true"))
        return next(r for r in rows["items"] if r["id"] == deal)

    def channel(self, name: str = "官網") -> str:
        return self.create_doc(CHANNELS, {"kind": "website", "display_name": name})

    # --- 出貨與銷貨退回（Task 11） ------------------------------------------------------

    def confirmed_order(self, customer: str, lines: list[dict[str, Any]], **fields: Any) -> str:
        """建立並確認一張訂單，回傳訂單 id。"""
        so = self.create_doc(SALES_ORDERS, {"customer_id": customer, "lines": lines, **fields})
        res = self.verb(SALES_ORDERS, so, "confirm")
        assert res.status_code == 200, res.text
        return so

    def ship(self, order: str, qty: dict[str, str] | None = None) -> str:
        """由訂單轉出貨並過帳；`qty` 是「訂單明細 id → 這次出貨數量」，沒給時出完剩下的數量。"""
        sh = self.create_doc(SHIPMENTS, {"source_kind": "sal_order", "source_id": order})
        if qty is not None:
            lines = [
                {"source_line_id": line["source_line_id"], "item_id": line["item_id"], "qty": q}
                for line in self.doc(SHIPMENTS, sh)["lines"]
                if (q := qty.get(line["source_line_id"])) is not None
            ]
            res = self.update_doc(SHIPMENTS, sh, {"lines": lines})
            assert res.status_code == 200, res.text
        res = self.verb(SHIPMENTS, sh, "post")
        assert res.status_code == 200, res.text
        return sh

    # --- 零售（Task 12） ----------------------------------------------------------------

    def upload_import(
        self, kind: str, data: bytes, params: dict[str, Any], file_name: str = "sales.csv"
    ) -> str:
        """上傳匯入檔，回傳批次 id。"""
        import base64

        body = {
            "file_name": file_name,
            "content_base64": base64.b64encode(data).decode(),
            "params": params,
        }
        return self.create_doc(f"{IMPORTS}/{kind}/upload", body)

    def import_batch(self, batch_id: str) -> dict[str, Any]:
        return self.ok(self.get(f"{IMPORTS}/batches/{batch_id}"))

    def import_verb(
        self, batch_id: str, verb: str, body: dict[str, Any] | None = None
    ) -> httpx.Response:
        """`POST /imports/batches/{id}/{verb}`（mapping、skip、recheck、confirm）。"""
        return self.post(f"{IMPORTS}/batches/{batch_id}/{verb}", body or {})

    # --- 成本結算（Task 13） ------------------------------------------------------------

    def set_opening(self, day: str) -> None:
        """改開帳日（必須是某月 1 號，且還沒有過帳單據）。"""
        version = self.settings()["row_version"]
        res = self.patch(ERP_SETTINGS, {"opening_date": day}, record_version=version)
        assert res.status_code == 200, res.text

    def close_month(self, yyyymm: str, *, acknowledge_drafts: bool = False) -> httpx.Response:
        return self.post(f"{PERIODS}/{yyyymm}/close", {"acknowledge_drafts": acknowledge_drafts})

    def reopen_month(self, yyyymm: str) -> httpx.Response:
        return self.post(f"{PERIODS}/{yyyymm}/reopen", {})

    def receive(
        self,
        supplier: str,
        item: str,
        qty: str,
        price: int,
        doc_date: str | None = None,
        warehouse: str | None = None,
    ) -> str:
        """過帳一張未稅的進貨單（單價為每庫存單位的分），回傳進貨單 id。"""
        body: dict[str, Any] = {
            "supplier_id": supplier,
            "price_includes_tax": False,
            "lines": [{"item_id": item, "qty": qty, "unit_price_minor": price}],
        }
        if doc_date is not None:
            body["doc_date"] = doc_date
        if warehouse is not None:
            body["warehouse_id"] = warehouse
        return self.post_doc(RECEIPTS, body)

    def count_diff(self, warehouse: str, item: str, delta: int) -> str:
        """過帳一張盤點單，把 `item` 盤成帳面數量加 `delta`，回傳盤點單 id。"""
        count = self.create_doc(COUNTS, {"warehouse_id": warehouse})
        doc = self.doc(COUNTS, count)
        line = next(x for x in doc["lines"] if x["item_id"] == item)
        counted = str(int(line["snapshot_qty"]) + delta)
        res = self.patch(
            f"{COUNTS}/{count}",
            {"lines": [{"id": line["id"], "counted_qty": counted}]},
            record_version=doc["row_version"],
        )
        assert res.status_code == 200, res.text
        res = self.verb(COUNTS, count, "post")
        assert res.status_code == 200, res.text
        return count

    def return_shipment(self, shipment: str, qty: str) -> str:
        """過帳一張退回入庫的銷貨退回單（出貨單的第一列退 `qty`），回傳退回單 id。"""
        body = {"source_kind": "sal_shipment", "source_id": shipment, "shipment_id": shipment}
        rid = self.create_doc(SALES_RETURNS, body)
        [line] = [x for x in self.doc(SALES_RETURNS, rid)["lines"] if x["item_id"]]
        res = self.update_doc(
            SALES_RETURNS,
            rid,
            {"lines": [{"shipment_line_id": line["shipment_line_id"], "qty": qty}]},
        )
        assert res.status_code == 200, res.text
        res = self.verb(SALES_RETURNS, rid, "post")
        assert res.status_code == 200, res.text
        return rid

    # --- 製造（第二段 Task 1） ----------------------------------------------------------

    def bom(
        self,
        item_id: str,
        lines: list[dict[str, Any]],
        *,
        base_qty: str = "1",
        activate: bool = True,
    ) -> str:
        """建立 BOM（`lines` 是 `{component_item_id, qty, …}`），預設一併啟用；回傳 BOM id。"""
        bom_id = self.create_doc(BOMS, {"item_id": item_id, "base_qty": base_qty, "lines": lines})
        if activate:
            res = self.verb(BOMS, bom_id, "activate")
            assert res.status_code == 200, res.text
        return bom_id

    # --- 工單與領料（第二段 Task 3） ----------------------------------------------------

    def work_order(self, item_id: str, qty: str, *, release: bool = True, **fields: Any) -> str:
        """建立工單（`fields` 是其他表頭欄位，例如 `materials`），預設一併下達；回傳工單 id。"""
        wo = self.create_doc(WORK_ORDERS, {"item_id": item_id, "planned_qty": qty, **fields})
        if release:
            res = self.verb(WORK_ORDERS, wo, "release")
            assert res.status_code == 200, res.text
        return wo

    def issue(self, wo_id: str, lines: list[dict[str, Any]] | None = None) -> str:
        """由工單建立領料單並過帳；`lines` 為 None 時用工單帶入的數量。回傳領料單 id。"""
        body: dict[str, Any] = {"source_kind": "mfg_work_order", "source_id": wo_id}
        if lines is not None:
            body["lines"] = lines
        doc_id = self.create_doc(ISSUES, body)
        res = self.verb(ISSUES, doc_id, "post")
        assert res.status_code == 200, res.text
        return doc_id

    # --- 完工入庫（第二段 Task 5） ------------------------------------------------------

    def fg_receipt(self, wo_id: str, qty: str, *, hours: str | None = None, **fields: Any) -> str:
        """由工單建立完工入庫單並過帳（`fields` 是其他表頭欄位，例如 `lot_no`）；回傳單據 id。"""
        body: dict[str, Any] = {"source_kind": "mfg_work_order", "source_id": wo_id, "qty": qty}
        if hours is not None:
            body["labor_hours"] = hours
        doc_id = self.create_doc(FG_RECEIPTS, {**body, **fields})
        res = self.verb(FG_RECEIPTS, doc_id, "post")
        assert res.status_code == 200, res.text
        return doc_id


@contextmanager
def erp_ctx(
    engine: Engine, settings: Settings, company_id: str, *, commit: bool = True
) -> Iterator[CommandContext]:
    """直接呼叫元件用的正式模式 context（不經過 HTTP）；`settings` 用 `prod_settings`。"""
    with Session(engine, expire_on_commit=False) as db:
        company = db.get(WorkspaceRow, uuid.UUID(company_id))
        assert company is not None
        ctx = CommandContext(
            db=db,
            session_row=None,
            workspace=company,
            now=clock.utcnow(),
            settings=settings,
            mode="production",
        )
        yield ctx
        if commit:
            db.commit()


def add_member(engine: Engine, user: "ErpUser", company: str, role: str) -> None:
    """直接把 `user` 加為公司成員（略過邀請）；之後 `user` 的請求都帶這家公司。"""
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO membership (company_id, account_id, status, joined_at) "
                "VALUES (:c, :a, 'active', now())"
            ),
            {"c": company, "a": user.account_id},
        )
        conn.execute(
            text("INSERT INTO membership_role (company_id, account_id, role) VALUES (:c, :a, :r)"),
            {"c": company, "a": user.account_id, "r": role},
        )
    user.company_id = company
