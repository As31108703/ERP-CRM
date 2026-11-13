"""401 申報書檔、進銷項媒體檔與人看的檔案（Task 19）。"""

import io
import uuid
from collections.abc import Iterator
from datetime import date

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import Engine
from sqlmodel import Session

from src.modules.erp.accounting.vat import compute as vat_compute
from src.modules.erp.accounting.vat import form401, media, media_layout, output_sources
from src.modules.erp.accounting.vat import form401_layout as layout
from src.modules.erp.accounting.vat.output_sources import Page
from tests.erp.accounting.helpers import AccUser
from tests.erp.accounting.vat_helpers import (
    HAND,
    SELLER,
    VAT,
    FakeSource,
    detail,
    doc,
    hand_docs,
    lock_and_prepare,
    owner_at,
    step,
    summary,
    vat,
)
from tests.erp.helpers import TAX_IDS
from tests.prod_helpers import error

OUR = TAX_IDS[0]
FILER = form401.Filer(tax_id=OUR, cycle="bimonthly")


@pytest.fixture(autouse=True)
def _no_source() -> Iterator[None]:
    output_sources.clear()
    yield
    output_sources.clear()


def _compute(engine: Engine, company: str, **kw: object) -> vat_compute.VatResult:
    with Session(engine) as db:
        return vat_compute.compute(db, uuid.UUID(company), "11512", **kw)  # type: ignore[arg-type]


def _value(fields: list[str], code: str) -> str:
    return fields[layout.field_index(code)].lstrip("0") or "0"


# --- 401 申報書檔 --------------------------------------------------------------------------


def test_401_file_shape_and_values(acc_owner: AccUser, prod_engine: Engine):
    company = acc_owner.books()
    output_sources.register(FakeSource(HAND))
    hand_docs(acc_owner)
    result = _compute(prod_engine, company, carry_forward_in=3_000)
    data = form401.render(FILER, "11512", result)
    assert not data.startswith(b"\xef\xbb\xbf")
    assert data.endswith(b"\r\n") and data.count(b"\n") == 1
    fields = form401.parse(data)
    assert len(fields) == layout.FIELD_COUNT == 112
    assert data.count(b"|") == 111
    assert _value(fields, "101") == "49000"
    assert _value(fields, "107") == "34500"
    assert _value(fields, "108") == "3000"
    assert _value(fields, "111") == "11500"
    assert _value(fields, "112") == "0"
    for spec, value in zip(layout.FIELDS, fields, strict=True):
        if spec.numeric:
            # 數字欄左補 0 到長度
            assert len(value) == spec.width and value.isdigit(), spec
        else:
            # 文字欄移除前後空白（附件六），長度是上限
            assert len(value) <= spec.width and value == value.strip(), spec
    head = {spec.index: fields[spec.index - 1] for spec in layout.FIELDS if spec.code is None}
    assert (head[1], head[2], head[3], head[4], head[5], head[7]) == (
        "1",
        "00000000",
        OUR,
        "11512",
        "1",
        "0",
    )
    assert head[96] == "1"  # 雙月申報
    # 銷項各列：電子發票 1,000,000／50,000、退回 20,000／1,000、零稅率 200,000
    assert (_value(fields, "5"), _value(fields, "6")) == ("1000000", "50000")
    assert (_value(fields, "17"), _value(fields, "18")) == ("20000", "1000")
    assert (_value(fields, "21"), _value(fields, "22")) == ("980000", "49000")
    assert (_value(fields, "7"), _value(fields, "23")) == ("200000", "200000")
    assert _value(fields, "25") == "1180000"
    # 進項：電子發票扣抵聯 600,000／30,000、固定資產 100,000／5,000、退出 10,000／500
    assert (_value(fields, "32"), _value(fields, "33")) == ("600000", "30000")
    assert (_value(fields, "34"), _value(fields, "35")) == ("100000", "5000")
    assert (_value(fields, "40"), _value(fields, "41")) == ("10000", "500")
    assert (_value(fields, "45"), _value(fields, "47")) == ("29500", "5000")
    assert _value(fields, "106") == "49000" and _value(fields, "110") == "37500"
    assert form401.amounts(result)["45"] + form401.amounts(result)["47"] == 34_500


def test_401_duplicate_register_split(acc_owner: AccUser, prod_engine: Engine):
    """二聯式含稅總額在申報書拆成銷售額與稅額（作業要點第十八點（十五）1（1））。"""
    company = acc_owner.books()
    output_sources.register(FakeSource(summary(duplicate_register_inclusive=10_500)))
    result = _compute(prod_engine, company, carry_forward_in=0)
    fields = form401.parse(form401.render(FILER, "11512", result))
    assert (_value(fields, "9"), _value(fields, "10")) == ("10000", "500")
    assert (_value(fields, "21"), _value(fields, "101")) == ("10000", "500")
    rows = {r["key"]: r for r in result.output["rows"]}
    assert (rows["duplicate"]["net"], rows["duplicate"]["tax"]) == (10_000, 500)
    assert rows["sales_total"]["net"] == 10_000


# --- 媒體檔 --------------------------------------------------------------------------------


def test_media_records_81_bytes(acc_owner: AccUser, prod_engine: Engine):
    company = acc_owner.books()
    first = doc(acc_owner, "AB00000011", 1_000, 50, invoice_format="triplicate")
    doc(acc_owner, "CD00000022", 2_000, 100, doc_date="2026-12-02", deduction_code="2")
    allowance = {
        "doc_no": "RT-0001",
        "doc_date": "2026-12-05",
        "original_doc_id": first,
        "net": 200,
        "tax": 10,
    }
    acc_owner.create_doc("/api/v1/accounting/input-docs", allowance)
    outputs = [
        detail("e_invoice", "XY00000001", 3_000, 150, buyer_tax_id=SELLER),
        detail("triplicate", "XY00000002", 4_000, 200, buyer_tax_id=SELLER),
        detail("e_invoice", "XY00000003", 5_000, 250, voided=True),
    ]
    with Session(prod_engine) as db:
        inputs = media.input_rows(db, uuid.UUID(company), "11512")
    data = media.render_media(FILER, "11512", inputs, outputs)
    lines = data.split(b"\r\n")
    assert lines[-1] == b""
    assert all(len(line) == 81 for line in lines[:-1])
    records = media.parse_media(data)
    assert [r["format_code"] for r in records] == ["21", "25", "23", "35", "31", "35"]
    assert [r["serial"] for r in records] == [f"{i:07d}" for i in range(1, 7)]
    by_no = {r["doc_no"]: r for r in records}
    # 進項：買受人是本公司、銷售人是賣方；退出折讓寫原發票號碼、扣抵代號依原發票
    triple = records[0]
    assert (triple["year"], triple["month"]) == ("115", "11")
    assert (triple["buyer"], triple["seller"]) == (OUR, SELLER)
    assert (triple["amount"], triple["tax"]) == ("000000001000", "0000000050")
    assert (triple["tax_category"], triple["deduction_code"]) == ("1", "1")
    assert records[1]["month"] == "12" and records[1]["deduction_code"] == "2"
    returned = records[2]
    assert returned["doc_no"] == "AB00000011"
    assert (returned["amount"], returned["tax"], returned["deduction_code"]) == (
        "000000000200",
        "0000000010",
        "1",
    )
    # 銷項：買受人是買方、銷售人是本公司，扣抵代號空白
    sale = by_no["XY00000001"]
    assert (sale["buyer"], sale["seller"], sale["deduction_code"]) == (SELLER, OUR, " ")
    # 作廢：課稅別 F、金額與稅額 0、買受人空白
    voided = by_no["XY00000003"]
    assert voided["tax_category"] == "F"
    assert voided["amount"] == "0" * 12 and voided["tax"] == "0" * 10
    assert voided["buyer"] == " " * 8 and voided["seller"] == OUR
    # 稅籍編號：系統沒有這項資料，空白
    assert all(r["tax_registration_no"] == " " * 9 for r in records)


def test_media_output_kinds_and_mixed_rows():
    rows = [
        detail("e_invoice", "AA00000001", 1_000, 50),
        detail("triplicate", "AA00000002", 1_000, 50, buyer_tax_id=SELLER),
        detail("computer", "AA00000003", 1_000, 50, buyer_tax_id=SELLER),
        detail("cash_register_triplicate", "AA00000004", 1_000, 50),
        detail("cash_register_duplicate", "AA00000005", 1_000, 50),
        detail("e_invoice_allowance", "AA00000001", 100, 5, invoice_date=date(2026, 12, 1)),
    ]
    records = media.parse_media(media.render_media(FILER, "11512", [], rows))
    assert [r["format_code"] for r in records] == ["35", "31", "31", "35", "32", "33"]
    # 折讓的號碼欄是原發票號碼；所屬年月是折讓開立的月份
    assert (records[5]["doc_no"], records[5]["month"]) == ("AA00000001", "12")
    # 二聯式收銀機發票：銷售額含稅、稅額 0
    assert (records[4]["amount"], records[4]["tax"]) == ("000000001050", "0" * 10)

    mixed = [
        detail("e_invoice", "BB00000009", 1_000, 50),
        detail("e_invoice", "BB00000009", 300, 0, tax_category="3"),
        detail("e_invoice", "BB00000010", 2_000, 0, tax_category="2", customs="2"),
    ]
    records = media.parse_media(media.render_media(FILER, "11512", [], mixed))
    assert len(records) == 3
    assert records[0]["doc_no"] == records[1]["doc_no"] == "BB00000009"
    assert [r["tax_category"] for r in records] == ["1", "3", "2"]
    assert [(int(r["amount"]), int(r["tax"])) for r in records] == [
        (1_000, 50),
        (300, 0),
        (2_000, 0),
    ]
    assert [r["customs_mark"] for r in records] == [" ", " ", "2"]

    with pytest.raises(ValueError):
        media.render_media(FILER, "11512", [], [detail("paper", "AA00000001", 1, 0)])  # type: ignore[arg-type]
    assert media_layout.OUTPUT_FORMAT_CODE == {
        "e_invoice": "35",
        "triplicate": "31",
        "computer": "31",
        "cash_register_triplicate": "35",
        "cash_register_duplicate": "32",
        "e_invoice_allowance": "33",
    }
    # 號碼不是發票字軌號碼時，給白話的錯誤
    with pytest.raises(media.MediaError, match="不是發票字軌號碼"):
        media.render_media(FILER, "11512", [], [detail("e_invoice", "12345", 1, 0)])


def test_media_pages_with_db(
    erp_app: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    owner = owner_at(erp_app, prod_engine, monkeypatch)
    pages = [
        Page([detail("e_invoice", "AA00000001", 1_000, 50)], "1"),
        Page([detail("e_invoice", "AA00000002", 2_000, 100)], "2"),
        Page([detail("e_invoice", "AA00000003", 3_000, 150)], None),
    ]
    source = FakeSource(summary(einvoice_taxable_net=6_000, einvoice_taxable_tax=300), pages)
    output_sources.register(source)
    lock_and_prepare(owner, carry=0)
    before = len(source.calls)
    res = owner.get(f"{VAT}/11512/files/media")
    assert res.status_code == 200, res.text
    calls = [c for c in source.calls[before:] if c[0] == "details"]
    assert [c[4] for c in calls] == [None, "1", "2"]
    assert len({id(c[1]) for c in calls}) == 1  # 每次的第一個參數是同一個 db
    records = media.parse_media(res.content)
    assert [r["doc_no"] for r in records] == ["AA00000001", "AA00000002", "AA00000003"]


# --- 下載 ----------------------------------------------------------------------------------


def test_human_files(erp_app: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch):
    owner = owner_at(erp_app, prod_engine, monkeypatch)
    output_sources.register(
        FakeSource(HAND, [Page([detail("e_invoice", "XY00000001", 1_000, 50)], None)])
    )
    hand_docs(owner)
    # 還沒準備完成：沒有下載檔，下載 409
    data = vat(owner)
    assert data["files"] == []
    assert error(owner.get(f"{VAT}/11512/files/401")) == (409, "vat_not_ready")
    lock_and_prepare(owner)
    data = vat(owner)
    base = f"{VAT}/11512/files"
    assert data["files"] == [
        {
            "key": "form401",
            "label": "下載 401 申報書檔",
            "url": f"{base}/401",
            "file_name": f"{OUR}.TET",
        },
        {
            "key": "media",
            "label": "下載進銷項媒體檔",
            "url": f"{base}/media",
            "file_name": f"{OUR}.TXT",
        },
        {
            "key": "worksheet",
            "label": "下載 401 試算表（PDF）",
            "url": f"{base}/worksheet.pdf",
            "file_name": "401試算表_11512.pdf",
        },
        {
            "key": "details",
            "label": "下載進銷項明細（Excel）",
            "url": f"{base}/details.xlsx",
            "file_name": "進銷項明細_11512.xlsx",
        },
    ]
    assert step(data, "files")["status"] == "done"
    assert any(n["step"] == "files" and "稅籍編號" in n["text"] for n in data["notices"])

    res = owner.get(f"{base}/401")
    assert res.status_code == 200, res.text
    assert f'filename="{OUR}.TET"' in res.headers["content-disposition"]
    assert _value(form401.parse(res.content), "111") == "11500"
    res = owner.get(f"{base}/media")
    assert res.status_code == 200
    assert [r["format_code"] for r in media.parse_media(res.content)] == ["25", "25", "23", "35"]
    res = owner.get(f"{base}/worksheet.pdf")
    assert res.status_code == 200 and res.content.startswith(b"%PDF")
    assert res.headers["content-type"] == "application/pdf"
    res = owner.get(f"{base}/details.xlsx")
    assert res.status_code == 200
    book = load_workbook(io.BytesIO(res.content))
    assert book.sheetnames == ["進項", "銷項"]
    assert book["銷項"].max_row == 7  # 表頭 6 列＋1 張發票
    assert error(owner.get(f"{base}/other.txt")) == (404, "record_missing")
    assert error(owner.get(f"{VAT}/11511/files/401")) == (404, "record_missing")

    # 準備之後又有變動：先重新準備才能下載
    doc(owner, "AB80000001", 2_000, 100, doc_date="2026-12-28")
    assert error(owner.get(f"{base}/401")) == (409, "vat_not_ready")

    # 另一家公司看不到這家公司的檔案（同一個期別在那家公司還沒準備）
    other = AccUser(erp_app.app, prod_engine, "other@example.com")
    other.ready_books(tax_id=TAX_IDS[1])
    other.set_opening("2026-11-01")
    assert error(other.get(f"{base}/401")) == (409, "vat_not_ready")
    assert other.ok(other.get(f"{VAT}/11512"))["files"] == []
