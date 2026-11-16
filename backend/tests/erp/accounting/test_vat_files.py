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
from tests.erp.accounting.helpers import ACC_SETTINGS, INPUT_DOCS, AccUser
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
    # B2C（沒有買方統編）的電子發票：銷售額含稅、稅額 0；有統編的照未稅與稅額
    assert (records[0]["amount"], records[0]["tax"]) == ("000000001050", "0" * 10)
    assert (records[1]["amount"], records[1]["tax"]) == ("000000001000", "0000000050")
    # 折讓照未稅與稅額寫（第十八點（十五）1（4））
    assert (records[5]["amount"], records[5]["tax"]) == ("000000000100", "0000000005")

    mixed = [
        detail("e_invoice", "BB00000009", 1_000, 50),
        detail("e_invoice", "BB00000009", 300, 0, tax_category="3"),
        detail("e_invoice", "BB00000010", 2_000, 0, tax_category="2", customs="2"),
    ]
    records = media.parse_media(media.render_media(FILER, "11512", [], mixed))
    assert len(records) == 3
    assert records[0]["doc_no"] == records[1]["doc_no"] == "BB00000009"
    assert [r["tax_category"] for r in records] == ["1", "3", "2"]
    # 買受人不是營業人（沒有統編）的應稅發票銷售額含稅、稅額 0（第十八點（十五）1（1）、（十七））
    assert [(int(r["amount"]), int(r["tax"])) for r in records] == [
        (1_050, 0),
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


def test_media_tax_included_format_22(acc_owner: AccUser, prod_engine: Engine):
    """Ruling T19-m4（法規待查證）：格式 22 勾了「金額含稅」的寫含稅金額、稅額 0；沒勾的（例如水電
    帳單）照未稅與稅額寫。改成其他格式時註記清掉；其他格式勾了 422。"""
    company = acc_owner.books()
    ticket = doc(
        acc_owner,
        "THSR-0001",
        1_419,
        71,
        invoice_format="other_with_tax",
        amount_includes_tax=True,
    )
    doc(acc_owner, "WATER-0001", 1_000, 50, invoice_format="other_with_tax")
    bad = {
        "doc_no": "AB00000099",
        "seller_tax_id": SELLER,
        "doc_date": "2026-11-10",
        "invoice_format": "e_invoice",
        "net": 100,
        "tax": 5,
        "amount_includes_tax": True,
    }
    assert error(acc_owner.post(INPUT_DOCS, bad)) == (422, "payload_invalid")
    with Session(prod_engine) as db:
        inputs = media.input_rows(db, uuid.UUID(company), "11512")
    records = {
        r["doc_no"].strip(): r
        for r in media.parse_media(media.render_media(FILER, "11512", inputs, []))
    }
    assert (records["THSR-0001"]["amount"], records["THSR-0001"]["tax"]) == (
        "000000001490",
        "0000000000",
    )
    assert (records["WATER-0001"]["amount"], records["WATER-0001"]["tax"]) == (
        "000000001000",
        "0000000050",
    )
    # 改成電子發票：註記清掉
    row = next(i for i in acc_owner.input_docs("11512")["items"] if i["id"] == ticket)
    assert row["amount_includes_tax"] is True and row["tax_included_label"]
    res = acc_owner.patch(
        f"{INPUT_DOCS}/{ticket}",
        {"invoice_format": "e_invoice", "doc_no": "AB00000098"},
        record_version=row["row_version"],
    )
    assert res.status_code == 200, res.text
    row = next(i for i in acc_owner.input_docs("11512")["items"] if i["id"] == ticket)
    assert row["amount_includes_tax"] is False and row["tax_included_label"] is None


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
    [missing] = [n["text"] for n in data["notices"] if n["step"] == "files"]
    assert missing == (
        "申報檔還缺少稅籍編號、縣市別、自行或委任申報、申報人身分證統一編號、申報人姓名、"
        "申報人電話，請到會計設定補上（沒有補上時檔案裡這幾欄是空白）"
    )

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

    # 填了申報人資料：提醒消失，401 表頭與媒體檔的稅籍編號照填
    filer = {
        "vat_tax_registration_no": "123456789",
        "vat_county_code": "F",
        "vat_filer_mode": "2",
        "vat_filer_id": "a123456789",
        "vat_filer_name": "王小明",
        "vat_filer_phone_area": "02",
        "vat_filer_phone": "23456789",
        "vat_agent_registration_no": "(99)台財稅登字第 1 號",
    }
    version = owner.acc_settings()["row_version"]
    res = owner.patch(ACC_SETTINGS, filer, record_version=version)
    assert res.status_code == 200, res.text
    assert not [n for n in vat(owner)["notices"] if n["step"] == "files"]
    fields = form401.parse(owner.get(f"{base}/401").content)
    assert [fields[i - 1] for i in (6, 97, 98, 99, 100, 101, 102, 103, 104)] == [
        "123456789",
        "F",
        "2",
        "A123456789",
        "王小明",
        "02",
        "23456789",
        "",
        "(99)台財稅登字第 1 號",
    ]
    records = media.parse_media(owner.get(f"{base}/media").content)
    assert {r["tax_registration_no"] for r in records} == {"123456789"}

    # 準備之後又有變動：先重新準備才能下載
    doc(owner, "AB80000001", 2_000, 100, doc_date="2026-12-28")
    assert error(owner.get(f"{base}/401")) == (409, "vat_not_ready")

    # 另一家公司看不到這家公司的檔案（同一個期別在那家公司還沒準備）
    other = AccUser(erp_app.app, prod_engine, "other@example.com")
    other.ready_books(tax_id=TAX_IDS[1])
    other.set_opening("2026-11-01")
    assert error(other.get(f"{base}/401")) == (409, "vat_not_ready")
    assert other.ok(other.get(f"{VAT}/11512"))["files"] == []


# --- 申報人資料、兼營、負數欄位（修正波次 1） ------------------------------------------------


def test_filer_settings_validation(acc_owner: AccUser):
    acc_owner.books()
    options = acc_owner.ok(acc_owner.get("/api/v1/erp/options"))
    assert {"value": "A", "label": "臺北市"} in options["vat_counties"]
    assert [o["value"] for o in options["vat_filer_modes"]] == ["1", "2"]
    data = acc_owner.acc_settings()
    assert data["vat_tax_registration_no"] is None and data["vat_county_label"] is None
    bad = [
        ({"vat_tax_registration_no": "12345678"}, "稅籍編號要是 9 位數字"),
        ({"vat_tax_registration_no": "12345678X"}, "稅籍編號要是 9 位數字"),
        ({"vat_county_code": "L"}, "縣市別請從清單選擇"),
        ({"vat_filer_mode": "3"}, "申報方式只能選"),
        ({"vat_filer_id": "A12345"}, "身分證統一編號要是 10 位英數字"),
        ({"vat_filer_name": "王" * 13}, "姓名請填 12 個字以內"),
        ({"vat_filer_phone": "02-2345"}, "電話要是 11 位以內的數字"),
        ({"vat_filer_phone_area": 2}, "格式不正確"),
        # 換行、定位字元與「|」不能寫進申報書檔（Task 19 複審 1 的 N2）
        ({"vat_filer_name": "王\t小明"}, "不能有換行、定位字元"),
        ({"vat_filer_name": "王\n小明"}, "不能有換行、定位字元"),
        ({"vat_agent_registration_no": "AB\r12"}, "不能有換行、定位字元"),
        ({"vat_agent_registration_no": "AB|12"}, "不能有換行、定位字元"),
    ]
    for body, message in bad:
        version = acc_owner.acc_settings()["row_version"]
        res = acc_owner.patch(ACC_SETTINGS, body, record_version=version)
        assert error(res) == (422, "payload_invalid"), body
        text = res.json()["error"]["message"]
        assert message in text
        # 訊息不帶輸入值
        assert str(next(iter(body.values()))) not in text
    version = acc_owner.acc_settings()["row_version"]
    body = {"vat_county_code": "A", "vat_filer_mode": "1", "vat_filer_name": " 王小明 "}
    assert acc_owner.patch(ACC_SETTINGS, body, record_version=version).status_code == 200
    data = acc_owner.acc_settings()
    assert (data["vat_county_label"], data["vat_filer_mode_label"], data["vat_filer_name"]) == (
        "臺北市",
        "自行申報（公司或關係企業的職員）",
        "王小明",
    )
    # 空字串清掉
    version = data["row_version"]
    res = acc_owner.patch(ACC_SETTINGS, {"vat_filer_name": ""}, record_version=version)
    assert res.status_code == 200
    assert acc_owner.acc_settings()["vat_filer_name"] is None


def test_mixed_exempt_has_no_401_file(
    erp_app: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    owner = owner_at(erp_app, prod_engine, monkeypatch)
    output_sources.register(FakeSource(summary(exempt=100_000)))
    doc(owner, "AB00000001", 10_000, 500)
    lock_and_prepare(owner)
    data = vat(owner)
    assert [f["key"] for f in data["files"]] == ["media", "worksheet", "details"]
    texts = [n["text"] for n in data["notices"] if n["step"] == "files"]
    assert "兼營免稅銷售要用 403 申報，申報書請記帳士在申報系統填寫" in texts
    res = owner.get(f"{VAT}/11512/files/401")
    assert error(res) == (409, "vat_file_invalid")


def test_negative_401_field_notice(
    erp_app: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    owner = owner_at(erp_app, prod_engine, monkeypatch)
    # 只有退回、沒有銷售：代號 21 是負數
    returns = {"taxable": {"net": 1_000, "tax": 50}}
    output_sources.register(FakeSource(summary(returns=returns)))
    lock_and_prepare(owner, carry=0)
    texts = [n["text"] for n in vat(owner)["notices"] if n["step"] == "files"]
    assert "申報書有負數欄位，上傳前請在申報系統確認" in texts
    fields = form401.parse(owner.get(f"{VAT}/11512/files/401").content)
    assert fields[layout.field_index("21")] == "-00000001000"


def test_refund_limit_fixed_assets(acc_owner: AccUser, prod_engine: Engine):
    """113 ＝ 零稅率銷售額 × 5%（四捨五入）＋ 固定資產進項稅額（扣掉退出）；
    114 ＝ min(112, 113)。"""
    company = acc_owner.books()
    output_sources.register(FakeSource(summary(zero_rated_customs=10_010)))
    machine = doc(acc_owner, "AB00000001", 100_000, 5_000, deduction_code="2")
    doc(acc_owner, "AB00000002", 40_000, 2_000)
    returned = {
        "doc_no": "RT-0001",
        "doc_date": "2026-11-20",
        "original_doc_id": machine,
        "net": 10_000,
        "tax": 500,
    }
    acc_owner.create_doc("/api/v1/accounting/input-docs", returned)
    result = _compute(prod_engine, company, carry_forward_in=1_000)
    # 112 = 5,000 + 2,000 − 500 + 1,000 = 7,500；113 = round(500.5) + 4,500 = 501 + 4,500
    assert result.refundable == 7_500
    assert (result.refund_limit, result.refund, result.carry_forward_out) == (5_001, 5_001, 2_499)
    codes = form401.amounts(result)
    assert (codes["23"], codes["47"], codes["113"], codes["114"]) == (10_010, 4_500, 5_001, 5_001)
