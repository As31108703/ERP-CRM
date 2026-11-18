"""401 銷項資料來源（Task 12）：期別彙總、逐張明細與分頁、按月申報、與子專案 3 的串接。

資料直接寫進 `einvoice`／`einvoice_allowance`（只測讀取，不經開立流程）。手算範例
（Review Focus 3，11512 期）：
- 系統：A B2C 應稅 1,050（1,000／50）、B B2B 應稅 20,000／1,000、C B2B 零稅率經海關 5,000、
  D B2C 免稅 300、E B2C 應稅 525 已作廢、F B2C 應稅 2,100 已註銷並重開為 G B2C 應稅 2,100
  （2,000／100）；
- 外部：H 門市 `e_invoice` 525、I `triplicate` 2,100（2,000／100）、
  J `cash_register_duplicate` 1,050、K 門市 999 已撤回；
- 折讓：L（A 的，2026-12-10）105（100／5）、M（B 的，2027-01-03）210；
- 不計入：一張試開發票、一張排隊中還沒開立的發票、一張被退件（沒有開出）的折讓。
"""

import uuid
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.modules.einvoice import vat_source
from src.modules.einvoice.periods import TAIPEI, invoice_period
from src.modules.einvoice.vat_source import EInvoiceVatSource
from src.modules.erp.accounting.vat import compute as vat_compute
from src.modules.erp.accounting.vat import output_sources
from tests.erp.einvoice.helpers import EinvUser
from tests.erp.helpers import TAX_IDS

BUYER = "12345675"
NO_SOURCE = "電子發票模組未啟用，銷項發票資料請由記帳士在申報系統填列"
DETAIL_MISMATCH = "銷項發票明細的稅額合計"


@dataclass
class Fixture:
    company: str
    no: dict[str, str]  # 代號 → 發票號碼


def _at(d: date) -> datetime:
    return datetime.combine(d, time(10, 0), tzinfo=TAIPEI)


def _invoice(conn: Any, company: str, d: date | None, status: str, **kw: Any) -> str:
    """寫入一張發票（不經開立流程），回傳 id。"""
    row: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "company_id": company,
        "origin": "system",
        "provider": "ecpay",
        "purpose": "sale",
        "number": None,
        "random_number": None,
        "issued_at": _at(d) if d is not None else None,
        "period": invoice_period(d) if d is not None else None,
        "kind": "b2c",
        "buyer_tax_id": None,
        "tax_type": "1",
        "zero_tax_reason": None,
        "customs_clearance_mark": None,
        "sales_amount": 0,
        "zero_tax_sales_amount": 0,
        "free_tax_sales_amount": 0,
        "tax_amount": 0,
        "total_amount": 0,
        "taxable_net": 0,
        "taxable_tax": 0,
        "external_kind": None,
        "status": status,
        "source_kind": None,
        "source_doc_no": None,
        "reissued_from_id": None,
    }
    row.update(kw)
    if row["number"] is not None and row["random_number"] is None:
        row["random_number"] = "1234"
    cols = ", ".join(row)
    vals = ", ".join(f":{k}" for k in row)
    conn.execute(text(f"INSERT INTO einvoice ({cols}) VALUES ({vals})"), row)
    return row["id"]


def _taxable(net: int, tax: int, *, b2b: bool = False) -> dict[str, Any]:
    """應稅發票的金額欄（B2C 的 sales_amount 是含稅額、tax_amount 0）。"""
    return {
        "taxable_net": net,
        "taxable_tax": tax,
        "sales_amount": net if b2b else net + tax,
        "tax_amount": tax if b2b else 0,
        "total_amount": net + tax,
    }


def _external(kind: str, net: int, tax: int, **kw: Any) -> dict[str, Any]:
    return {
        "origin": "external",
        "provider": "external",
        "external_kind": kind,
        "source_kind": "external_csv",
        "source_doc_no": "IMP-0001",
        **_taxable(net, tax, b2b=True),
        **kw,
    }


def _allowance(
    conn: Any,
    company: str,
    invoice_id: str,
    number: str,
    d: date | None,
    net: int,
    tax: int,
    *,
    status: str = "issued",
    tax_type: str = "1",
    lines: list[tuple[str, int, int]] | None = None,
) -> str:
    aid = str(uuid.uuid4())
    conn.execute(
        text(
            "INSERT INTO einvoice_allowance (id, company_id, invoice_id, allowance_number, "
            "source_kind, tax_type, amount, tax_amount, total, issued_at, period, status) "
            "VALUES (:id, :c, :inv, :no, 'manual', :tt, :net, :tax, :total, :at, :p, :st)"
        ),
        {
            "id": aid,
            "c": company,
            "inv": invoice_id,
            "no": number,
            "tt": tax_type,
            "net": net,
            "tax": tax,
            "total": net + tax,
            "at": _at(d) if d is not None else None,
            "p": invoice_period(d) if d is not None else None,
            "st": status,
        },
    )
    for seq, (tt, amount, line_tax) in enumerate(lines or [(tax_type, net, tax)], start=1):
        conn.execute(
            text(
                "INSERT INTO einvoice_allowance_line (allowance_id, seq, description, qty, "
                "unit_price_minor, amount, tax, tax_type) "
                "VALUES (:a, :s, '折讓', 1, :u, :amt, :tax, :tt)"
            ),
            {"a": aid, "s": seq, "u": amount * 100, "amt": amount, "tax": line_tax, "tt": tt},
        )
    return aid


def _hand(owner: EinvUser) -> Fixture:
    company = owner.ready_einvoice()
    nov, dec = date(2026, 11, 5), date(2026, 12, 8)
    no = {
        "A": "AB00000001",
        "B": "AB00000002",
        "C": "AB00000003",
        "D": "AB00000004",
        "E": "AB00000005",
        "F": "AB00000006",
        "G": "AB00000007",
        "H": "XY00000001",
        "I": "XY00000002",
        "J": "XY00000003",
        "K": "XY00000004",
    }
    with owner.engine.begin() as conn:
        a = _invoice(
            conn,
            company,
            nov,
            "stored",
            number=no["A"],
            source_kind="shipment",
            source_doc_no="SH-0001",
            **_taxable(1000, 50),
        )
        b = _invoice(
            conn,
            company,
            nov,
            "issued",
            number=no["B"],
            kind="b2b",
            buyer_tax_id=BUYER,
            **_taxable(20000, 1000, b2b=True),
        )
        _invoice(
            conn,
            company,
            dec,
            "stored",
            number=no["C"],
            kind="b2b",
            buyer_tax_id=BUYER,
            tax_type="2",
            zero_tax_reason="71",
            customs_clearance_mark="2",
            zero_tax_sales_amount=5000,
            total_amount=5000,
        )
        _invoice(
            conn,
            company,
            dec,
            "issued",
            number=no["D"],
            tax_type="3",
            free_tax_sales_amount=300,
            total_amount=300,
        )
        _invoice(conn, company, nov, "voided", number=no["E"], **_taxable(500, 25))
        f = _invoice(conn, company, dec, "cancelled", number=no["F"], **_taxable(2000, 100))
        _invoice(
            conn,
            company,
            dec,
            "issued",
            number=no["G"],
            purpose="reissue",
            reissued_from_id=f,
            **_taxable(2000, 100),
        )
        _invoice(
            conn,
            company,
            nov,
            "registered",
            number=no["H"],
            **_external("e_invoice", 500, 25, buyer_tax_id=None, source_kind="store_sale"),
        )
        _invoice(
            conn,
            company,
            dec,
            "registered",
            number=no["I"],
            **_external("triplicate", 2000, 100, buyer_tax_id=BUYER),
        )
        _invoice(
            conn,
            company,
            dec,
            "registered",
            number=no["J"],
            **_external("cash_register_duplicate", 1000, 50),
        )
        _invoice(
            conn,
            company,
            dec,
            "withdrawn",
            number=no["K"],
            **_external("e_invoice", 951, 48, source_kind="store_sale"),
        )
        # 不計入：排隊中、還沒有號碼的發票
        _invoice(conn, company, None, "queued", **_taxable(800, 40))
        _allowance(conn, company, a, "AL-202612-0001", date(2026, 12, 10), 100, 5)
        _allowance(conn, company, b, "AL-202701-0001", date(2027, 1, 3), 200, 10)
        # 不計入：被退件、沒有開出的折讓
        _allowance(conn, company, a, "AL-202612-0002", None, 50, 2, status="rejected")
        # 不計入：試開發票
        conn.execute(
            text(
                "INSERT INTO einvoice_trial (id, company_id, kind, number, random_number, "
                "issued_at, status) VALUES (:id, :c, 'b2c', 'ZZ00000001', '0000', :at, 'issued')"
            ),
            {"id": str(uuid.uuid4()), "c": company, "at": _at(dec)},
        )
    return Fixture(company, no)


def _summary(engine: Engine, company: str, period: str) -> output_sources.VatPeriodSummary:
    with Session(engine) as db:
        return EInvoiceVatSource().period_summary(db, uuid.UUID(company), period)


def _details(engine: Engine, company: str, period: str) -> list[output_sources.VatDetailRow]:
    with Session(engine) as db:
        return output_sources.all_details(EInvoiceVatSource(), db, uuid.UUID(company), period)


def test_period_summary_hand_computed(einv_owner: EinvUser):
    fx = _hand(einv_owner)
    s = _summary(einv_owner.engine, fx.company, "11512")
    assert s.invoices_used == 10
    assert s.voided_count == 2
    assert s.voided_invoice_nos == [fx.no["E"], fx.no["F"]]
    assert s.einvoice_taxable_net == 23500
    assert s.einvoice_taxable_tax == 1175
    assert s.b2c_inclusive_total == 3675
    assert s.triplicate_net == 2000
    assert s.triplicate_tax == 100
    assert s.duplicate_register_inclusive == 1050
    assert s.zero_rated_customs == 5000
    assert s.zero_rated_non_customs == 0
    assert s.exempt == 300
    assert s.returns == {"taxable": {"net": 100, "tax": 5}}
    assert s.external_by_kind["cash_register_duplicate"] == {
        "count": 1,
        "net": 1000,
        "tax": 50,
        "total": 1050,
    }
    assert s.external_by_kind == {
        "e_invoice": {"count": 1, "net": 500, "tax": 25, "total": 525},
        "triplicate": {"count": 1, "net": 2000, "tax": 100, "total": 2100},
        "cash_register_duplicate": {"count": 1, "net": 1000, "tax": 50, "total": 1050},
    }


def test_details_rows_and_paging(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    fx = _hand(einv_owner)
    rows = _details(einv_owner.engine, fx.company, "11512")
    assert len(rows) == 11
    by_no = {(r.invoice_kind, r.invoice_no): r for r in rows}
    e = by_no[("e_invoice", fx.no["E"])]
    assert (e.tax_category, e.net, e.tax, e.voided) == ("F", 0, 0, True)
    f = by_no[("e_invoice", fx.no["F"])]
    assert (f.tax_category, f.net, f.tax, f.voided) == ("F", 0, 0, True)
    allowance = by_no[("e_invoice_allowance", fx.no["A"])]
    assert (allowance.net, allowance.tax, allowance.tax_category) == (100, 5, "1")
    assert allowance.invoice_date == date(2026, 12, 10)
    assert allowance.voided is False
    a = by_no[("e_invoice", fx.no["A"])]
    assert (a.net, a.tax, a.tax_category, a.buyer_tax_id) == (1000, 50, "1", None)
    assert a.invoice_date == date(2026, 11, 5)
    assert a.source_ref == "shipment:SH-0001"
    c = by_no[("e_invoice", fx.no["C"])]
    assert (c.net, c.tax, c.tax_category, c.customs, c.buyer_tax_id) == (5000, 0, "2", "2", BUYER)
    d = by_no[("e_invoice", fx.no["D"])]
    assert (d.net, d.tax_category, d.customs) == (300, "3", None)
    assert by_no[("triplicate", fx.no["I"])].net == 2000
    assert by_no[("cash_register_duplicate", fx.no["J"])].tax == 50
    assert ("e_invoice", fx.no["H"]) in by_no
    assert all(r.invoice_no != fx.no["K"] for r in rows)
    keys = [(r.invoice_date, r.invoice_no) for r in rows]
    assert keys == sorted(keys)

    monkeypatch.setattr(vat_source, "PAGE_SIZE", 4)
    pages = []
    cursor = None
    with Session(einv_owner.engine) as db:
        while True:
            page = EInvoiceVatSource().period_details(db, uuid.UUID(fx.company), "11512", cursor)
            pages.append(page)
            cursor = page.next_cursor
            if cursor is None:
                break
            assert len(pages) < 10
    assert [len(p.items) for p in pages] == [4, 4, 3]
    assert pages[-1].next_cursor is None
    assert [r for p in pages for r in p.items] == rows


def test_monthly_cycle(einv_owner: EinvUser):
    fx = _hand(einv_owner)
    with einv_owner.engine.begin() as conn:
        conn.execute(
            text("UPDATE acc_company_setting SET vat_cycle = 'monthly' WHERE company_id = :c"),
            {"c": fx.company},
        )
    s = _summary(einv_owner.engine, fx.company, "11511")
    # 11 月：A、B、E（已作廢）、H
    assert s.invoices_used == 4
    assert s.voided_invoice_nos == [fx.no["E"]]
    assert s.einvoice_taxable_net == 1000 + 20000 + 500
    assert s.returns == {}
    rows = _details(einv_owner.engine, fx.company, "11511")
    assert {r.invoice_no for r in rows} == {fx.no[k] for k in "ABEH"}
    dec = _summary(einv_owner.engine, fx.company, "11512")
    assert dec.invoices_used == 6
    assert dec.returns == {"taxable": {"net": 100, "tax": 5}}


def _pages(engine: Engine, company: str, period: str) -> list[output_sources.Page]:
    pages: list[output_sources.Page] = []
    cursor = None
    with Session(engine) as db:
        while True:
            page = EInvoiceVatSource().period_details(db, uuid.UUID(company), period, cursor)
            pages.append(page)
            cursor = page.next_cursor
            if cursor is None:
                return pages
            assert len(pages) < 20


def test_mixed_tax_split(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    """混合稅別（課稅別 9）的發票依稅別拆成多列；混合稅別的折讓依明細的稅別（裁定 R-17）。"""
    company = einv_owner.ready_einvoice()
    d = date(2026, 11, 20)
    with einv_owner.engine.begin() as conn:
        inv = _invoice(
            conn,
            company,
            d,
            "registered",
            number="MX00000001",
            **_external("e_invoice", 1000, 50, buyer_tax_id=None),
            tax_type="9",
            free_tax_sales_amount=200,
            zero_tax_sales_amount=0,
        )
        _allowance(
            conn,
            company,
            inv,
            "AL-202611-0009",
            date(2026, 11, 25),
            150,
            5,
            tax_type="9",
            lines=[("1", 100, 5), ("3", 50, 0)],
        )
    s = _summary(einv_owner.engine, company, "11512")
    assert (s.einvoice_taxable_net, s.einvoice_taxable_tax, s.exempt) == (1000, 50, 200)
    assert s.b2c_inclusive_total == 1050
    assert s.external_by_kind["e_invoice"] == {"count": 1, "net": 1200, "tax": 50, "total": 1250}
    assert s.returns == {"taxable": {"net": 100, "tax": 5}, "exempt": {"net": 50, "tax": 0}}
    rows = _details(einv_owner.engine, company, "11512")
    assert [(r.invoice_kind, r.invoice_no, r.tax_category, r.net, r.tax) for r in rows] == [
        ("e_invoice", "MX00000001", "1", 1000, 50),
        ("e_invoice", "MX00000001", "3", 200, 0),
        ("e_invoice_allowance", "MX00000001", "1", 100, 5),
        ("e_invoice_allowance", "MX00000001", "3", 50, 0),
    ]
    # 分頁界線落在同號碼拆開的列之間：不漏列、不重複
    for size in (1, 3):
        monkeypatch.setattr(vat_source, "PAGE_SIZE", size)
        pages = _pages(einv_owner.engine, company, "11512")
        assert [len(p.items) for p in pages] == ([1, 1, 1, 1] if size == 1 else [3, 1])
        assert [r for p in pages for r in p.items] == rows


def test_registered_and_used_by_sp3(einv_owner: EinvUser):
    assert isinstance(output_sources.current(), EInvoiceVatSource)
    fx = _hand(einv_owner)
    with Session(einv_owner.engine) as db:
        result = vat_compute.compute(db, uuid.UUID(fx.company), "11512")
    assert result.source_registered is True
    assert NO_SOURCE not in result.notices
    assert not [n for n in result.notices if n.startswith(DETAIL_MISMATCH)]
    assert result.invoices_used == 10
    assert result.voided_count == 2
    # 101 = 三聯式 100 ＋ 電子發票 1,175 ＋ 二聯式 50 − 折讓 5
    assert result.output["total_tax"] == 1320


def test_accounting_only_company_has_no_source(einv_owner: EinvUser, erp_app: TestClient):
    """沒有啟用電子發票的公司：來源仍註冊在程式裡，但子專案 3 視同沒有來源（裁定 T12-I1）。"""
    fx = _hand(einv_owner)
    other = EinvUser(erp_app.app, einv_owner.engine, "acc-only@example.com")
    company = other.ready_books(tax_id=TAX_IDS[1])
    with einv_owner.engine.begin() as conn:
        conn.execute(
            text("UPDATE workspace SET modules = array_remove(modules, 'einvoice') WHERE id = :c"),
            {"c": company},
        )
    assert isinstance(output_sources.current(), EInvoiceVatSource)
    with Session(einv_owner.engine) as db:
        assert EInvoiceVatSource().enabled(db, uuid.UUID(company)) is False
        assert EInvoiceVatSource().enabled(db, uuid.UUID(fx.company)) is True
        assert output_sources.for_company(db, uuid.UUID(company)) is None
        assert vat_compute.live_output_tax(db, uuid.UUID(company), "11512") is None
        result = vat_compute.compute(db, uuid.UUID(company), "11512")
        mine = vat_compute.compute(db, uuid.UUID(fx.company), "11512")
    assert result.source_registered is False
    assert NO_SOURCE in result.notices
    assert result.output["total_tax"] == 0
    assert mine.source_registered is True
    assert NO_SOURCE not in mine.notices
    assert mine.output["total_tax"] == 1320
