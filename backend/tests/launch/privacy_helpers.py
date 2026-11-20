"""個資保護（子專案 6 Task 20）測試的共用資料：一位當事人（王小明）在一家公司裡的客戶、
交易資料的地址、會員、訂單、出貨單、發票請求與已開立的電子發票，加上同名、手機不同的另一位客戶，
與業務、記帳士兩位成員（自架版，記帳士可以直接指派）。"""

import uuid
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.platform import jobs
from tests.erp.einvoice.helpers import EinvUser
from tests.erp.helpers import MEMBERS, add_member
from tests.prod_helpers import CUSTOMERS, TAX_IDS

PHONE = "0912-345-678"
EMAIL = "ming@example.com"
ADDRESS = "臺北市大安區忠孝東路四段 1 號"
OTHER_PHONE = "0922-000-111"
PRIVACY = "/api/v1/privacy"


class PrivUser(EinvUser):
    """正式模式的使用者，加上個資請求的操作。"""

    def lookup(self, key_kind: str, key_value: str) -> httpx.Response:
        return self.client.get(
            f"{PRIVACY}/lookup",
            params={"key_kind": key_kind, "key_value": key_value},
            headers={"X-Company-Id": str(self.company_id)},
        )

    def new_request(
        self, key_kind: str = "phone", key_value: str = PHONE, kind: str = "erasure"
    ) -> httpx.Response:
        body = {
            "kind": kind,
            "received_on": "2026-11-01",
            "verification_note": "當事人帶身分證到門市，核對過",
            "key_kind": key_kind,
            "key_value": key_value,
        }
        return self.post(f"{PRIVACY}/requests", body)

    def subject(
        self, verb: str, request_id: str, key_kind: str = "phone", key_value: str = PHONE
    ) -> httpx.Response:
        body = {"request_id": request_id, "key_kind": key_kind, "key_value": key_value}
        return self.post(f"{PRIVACY}/{verb}", body)

    def audit_rows(self, event: str) -> list[dict[str, Any]]:
        return self.rows(
            "SELECT * FROM audit_log WHERE company_id = :c AND event = :e ORDER BY id",
            c=self.company_id,
            e=event,
        )

    def run_scheduled(self, kind: str) -> None:
        from sqlmodel import Session

        with Session(self.engine) as db:
            jobs.insert_job(db, kind, {}, company_id=None)
            db.commit()
        assert jobs.run_once(self.engine, self.app_settings, kind=kind) == 1


@dataclass
class World:
    owner: PrivUser
    sales: PrivUser
    bookkeeper: PrivUser
    company: str
    customer: str
    other: str
    member: str
    order: str
    shipment: str
    request_id: int
    invoice_id: str


def member_of(app: TestClient, engine: Engine, email: str, company: str, role: str) -> PrivUser:
    user = PrivUser(app.app, engine, email)
    add_member(engine, user, company, role)
    return user


def build_world(
    app: TestClient, engine: Engine, prefix: str = "", tax_id: str = TAX_IDS[0]
) -> World:
    owner = PrivUser(app.app, engine, f"{prefix}owner@example.com")
    company = owner.ready_einvoice(tax_id=tax_id)
    res = owner.post(CUSTOMERS, {"name": "王小明", "phone": PHONE, "email": EMAIL})
    customer = owner.ok(res)["result"]
    profile = owner.ok(owner.get(f"{CUSTOMERS}/{customer}/profile"))
    res = owner.patch(
        f"{CUSTOMERS}/{customer}/profile",
        {"billing_address": ADDRESS, "shipping_address": ADDRESS},
        record_version=profile["row_version"],
    )
    assert res.status_code == 200, res.text
    other = owner.ok(owner.post(CUSTOMERS, {"name": "王小明", "phone": OTHER_PHONE}))["result"]
    member = owner.ok(
        owner.post(MEMBERS, {"name": "王小明", "phone": "0912345678", "email": EMAIL})
    )["result"]
    buyer = {"name": "王小明", "phone": PHONE, "email": EMAIL, "address": ADDRESS}
    order = owner.sale_order(customer_id=customer, buyer=buyer)
    shipment = owner.ship(order)
    [row] = owner.rows("SELECT sale_request_id FROM sal_shipment WHERE id = :s", s=shipment)
    request_id = int(row["sale_request_id"])
    owner.run_jobs()
    invoice = owner.invoice_of(request_id)
    assert invoice["status"] == "issued" and invoice["buyer_email"] == EMAIL
    sales = member_of(app, engine, f"{prefix}sales@example.com", company, "sales")
    bookkeeper = member_of(app, engine, f"{prefix}books@example.com", company, "bookkeeper")
    return World(
        owner=owner,
        sales=sales,
        bookkeeper=bookkeeper,
        company=company,
        customer=customer,
        other=other,
        member=member,
        order=order,
        shipment=shipment,
        request_id=request_id,
        invoice_id=str(invoice["id"]),
    )


def exec_sql(engine: Engine, sql: str, **params: Any) -> None:
    with engine.begin() as conn:
        conn.execute(text(sql), params)


def new_id() -> str:
    return str(uuid.uuid4())
