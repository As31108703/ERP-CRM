"""營業稅申報檔與已申報的測試共用操作（Task 19）。"""

from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from src.core import clock
from src.modules.erp.accounting.vat import output_sources
from src.modules.erp.accounting.vat.output_sources import Page, VatDetailRow, VatPeriodSummary
from tests.erp.accounting.closing_helpers import DEC, NOV, NOW, drop_module, lock, setup_books
from tests.erp.accounting.helpers import ACC, INPUT_DOCS, AccUser

SELLER = "12345675"
VAT = f"{ACC}/vat-periods"


def summary(**kw: Any) -> VatPeriodSummary:
    base = output_sources.empty_summary()
    for key, value in kw.items():
        setattr(base, key, value)
    return base


# Task 18 的手算範例：101 = 49,000
HAND = summary(
    einvoice_taxable_net=1_000_000,
    einvoice_taxable_tax=50_000,
    zero_rated_non_customs=200_000,
    returns={"taxable": {"net": 20_000, "tax": 1_000}},
)


class FakeSource:
    """測試替身：記錄每次呼叫的參數。"""

    def __init__(self, data: VatPeriodSummary, pages: list[Page] | None = None) -> None:
        self.data = data
        self.pages = pages or [Page([], None)]
        self.calls: list[tuple[Any, ...]] = []

    def period_summary(self, *args: Any) -> VatPeriodSummary:
        self.calls.append(("summary", *args))
        return self.data

    def period_details(self, *args: Any) -> Page:
        self.calls.append(("details", *args))
        cursor = args[3]
        return self.pages[int(cursor) if cursor else 0]


def detail(kind: str, no: str, net: int, tax: int, **kw: Any) -> VatDetailRow:
    base: dict[str, Any] = {
        "invoice_kind": kind,
        "invoice_no": no,
        "invoice_date": date(2026, 11, 3),
        "buyer_tax_id": None,
        "net": net,
        "tax": tax,
        "tax_category": "1",
        "customs": None,
        "voided": False,
        "source_ref": None,
    }
    base.update(kw)
    return VatDetailRow(**base)


def doc(owner: AccUser, no: str, net: int, tax: int, **kw: Any) -> str:
    body = {
        "doc_no": no,
        "seller_tax_id": SELLER,
        "doc_date": "2026-11-10",
        "invoice_format": "e_invoice",
        "net": net,
        "tax": tax,
        **kw,
    }
    return owner.create_doc(INPUT_DOCS, body)


def hand_docs(owner: AccUser) -> str:
    """手算範例的進項：電子發票 600,000／30,000、固定資產 100,000／5,000、退出 10,000／500
    （107 = 34,500）；回傳第一張的 id。"""
    first = doc(owner, "AB00000001", 600_000, 30_000)
    doc(owner, "AB00000002", 100_000, 5_000, deduction_code="2")
    body = {
        "doc_no": "RT-0001",
        "doc_date": "2026-11-20",
        "original_doc_id": first,
        "net": 10_000,
        "tax": 500,
    }
    owner.create_doc(INPUT_DOCS, body)
    return first


def owner_at(app: TestClient, engine: Engine, monkeypatch: pytest.MonkeyPatch) -> AccUser:
    """固定「現在」為 2027-01-10（台北）後才登入，建立公司（開帳日 2026-11-01，沒有期初餘額）。"""
    monkeypatch.setattr(clock, "utcnow", lambda: NOW)
    owner = AccUser(app.app, engine, "owner@example.com")
    company = setup_books(owner)
    drop_module(engine, company, "inventory")
    return owner


def lock_and_prepare(owner: AccUser, carry: int = 3_000) -> None:
    for month in (NOV, DEC):
        assert lock(owner, month).status_code == 200, month
    res = owner.post(f"{VAT}/11512/prepare", {"carry_forward_in": carry})
    assert res.status_code == 200, res.text


def vat(owner: AccUser, period: str = "11512") -> dict[str, Any]:
    return owner.ok(owner.get(f"{VAT}/{period}"))


def step(data: dict[str, Any], key: str) -> dict[str, Any]:
    return next(s for s in data["steps"] if s["key"] == key)
