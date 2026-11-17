"""原始憑證附件（Task 10）：去重、類型與大小限制、跨公司、連結與讀取權限。"""

import hashlib
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from tests.erp.accounting.helpers import (
    ATTACHMENTS,
    BAD_DEBTS,
    EXPENSES,
    RECEIPTS,
    SETTLEMENTS,
    AccUser,
)
from tests.erp.helpers import add_member
from tests.prod_helpers import CLOUD_MAIL, SITE, TAX_IDS, error

JPG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"\x01" * 64
PNG = b"\x89PNG\r\n\x1a\n" + b"\x02" * 64
PDF = b"%PDF-1.7\n" + b"\x03" * 64


@pytest.fixture
def erp_app(make_prod_client: Callable[..., TestClient], tmp_path: Path) -> TestClient:
    return make_prod_client(
        deployment="cloud", mail=CLOUD_MAIL, public_url=SITE, storage_dir=str(tmp_path)
    )


def test_upload_dedup_and_limits(
    acc_owner: AccUser, erp_app: TestClient, prod_engine: Engine, tmp_path: Path
):
    company = acc_owner.books()
    first = acc_owner.ok(acc_owner.upload(JPG))["result"]
    again = acc_owner.ok(acc_owner.upload(JPG, "另一個名字.jpg"))["result"]
    assert again == first
    digest = hashlib.sha256(JPG).hexdigest()
    stored = tmp_path / "attachments" / company / digest[:2] / digest
    assert stored.read_bytes() == JPG
    png = acc_owner.ok(acc_owner.upload(PNG, "收據.png"))["result"]
    pdf = acc_owner.ok(acc_owner.upload(PDF, "C:\\掃描\\帳單.pdf"))["result"]
    assert len({first, png, pdf}) == 3
    res = acc_owner.get(f"{ATTACHMENTS}/{pdf}")
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/pdf"
    assert res.content == PDF
    assert "%E5%B8%B3%E5%96%AE.pdf" in res.headers["content-disposition"]
    # 11 MB：413；副檔名是 .jpg 但內容是文字：422
    big = b"\xff\xd8\xff" + b"\x00" * (11 * 1024 * 1024)
    assert error(acc_owner.upload(big)) == (413, "file_too_large")
    res = acc_owner.upload("這不是照片".encode(), "假的.jpg")
    assert error(res) == (422, "payload_invalid")
    assert "PDF、JPG 或 PNG" in res.json()["error"]["message"]
    assert error(acc_owner.post(ATTACHMENTS, {"file_name": "a.jpg", "content_base64": "@@"})) == (
        422,
        "payload_invalid",
    )
    # 另一家公司：同一個 id 404
    other = AccUser(erp_app.app, prod_engine, "other@example.com")
    other.ready_books(tax_id=TAX_IDS[1])
    assert error(other.get(f"{ATTACHMENTS}/{first}")) == (404, "record_missing")
    expense = other.expense_body("6113", 100, attachment_ids=[first])
    assert error(other.post(EXPENSES, expense)) == (404, "record_missing")
    link = {"owner_kind": "expense", "owner_id": first, "attachment_id": first}
    assert error(other.post(f"{ATTACHMENTS}/link", link)) == (404, "record_missing")


def test_link_and_read_permissions(acc_owner: AccUser, erp_app: TestClient, prod_engine: Engine):
    company = acc_owner.books()
    keeper = AccUser(erp_app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, company, "warehouse")
    photo = keeper.ok(keeper.upload(JPG))["result"]
    # 還沒掛上單據：上傳的權限就能看
    assert keeper.get(f"{ATTACHMENTS}/{photo}").status_code == 200
    # 倉管讀不到科目表：body 由 owner 組好
    expense = keeper.create_doc(
        EXPENSES, acc_owner.expense_body("6115", 630, attachment_ids=[photo])
    )
    assert keeper.verb(EXPENSES, expense, "post").status_code == 200
    assert keeper.doc(EXPENSES, expense)["attachments"] == [
        {"id": photo, "file_name": "發票.jpg", "mime": "image/jpeg"}
    ]
    voucher = acc_owner.doc(EXPENSES, expense)["vouchers"][0]["id"]
    # 倉管看不到傳票，不能附加（與找不到一樣 404），owner 可以
    to_voucher = {"owner_kind": "voucher", "owner_id": voucher, "attachment_id": photo}
    assert error(keeper.post(f"{ATTACHMENTS}/link", to_voucher)) == (404, "record_missing")
    assert acc_owner.ok(acc_owner.post(f"{ATTACHMENTS}/link", to_voucher))["result"] == photo
    assert acc_owner.ok(acc_owner.post(f"{ATTACHMENTS}/link", to_voucher))["result"] == photo
    assert [a["id"] for a in acc_owner.voucher(voucher)["attachments"]] == [photo]
    # 只掛在傳票上的附件：倉管看不到傳票，也就讀不到（與找不到一樣 404）
    receipt_photo = acc_owner.ok(acc_owner.upload(PNG, "收據.png"))["result"]
    only_voucher = {**to_voucher, "attachment_id": receipt_photo}
    assert acc_owner.post(f"{ATTACHMENTS}/link", only_voucher).status_code == 200
    assert error(keeper.get(f"{ATTACHMENTS}/{receipt_photo}")) == (404, "record_missing")
    # 知道 id 也不能掛到自己的費用單再讀出來
    stolen = acc_owner.expense_body("6115", 100, attachment_ids=[receipt_photo])
    assert error(keeper.post(EXPENSES, stolen)) == (404, "record_missing")
    to_expense = {"owner_kind": "expense", "owner_id": expense, "attachment_id": receipt_photo}
    assert error(keeper.post(f"{ATTACHMENTS}/link", to_expense)) == (404, "record_missing")
    assert keeper.get(f"{ATTACHMENTS}/{photo}").status_code == 200
    # 收款單：明細帶出附件
    customer = acc_owner.create_customer("好客商行")
    item = acc_owner.receivable(customer, 1000)
    receipt = acc_owner.create_doc(
        RECEIPTS,
        {
            "party_kind": "customer",
            "party_id": customer,
            "doc_date": "2026-11-12",
            "method": "cash",
            "amount": 1000,
            "fee": 0,
            "allocations": [{"open_item_id": item, "amount": 1000}],
        },
    )
    to_receipt = {"owner_kind": "receipt", "owner_id": receipt, "attachment_id": receipt_photo}
    assert error(keeper.post(f"{ATTACHMENTS}/link", to_receipt)) == (404, "record_missing")
    assert acc_owner.post(f"{ATTACHMENTS}/link", to_receipt).status_code == 200
    assert [a["id"] for a in acc_owner.doc(RECEIPTS, receipt)["attachments"]] == [receipt_photo]
    bad = {"owner_kind": "invoice", "owner_id": receipt, "attachment_id": photo}
    assert error(acc_owner.post(f"{ATTACHMENTS}/link", bad)) == (422, "payload_invalid")


def test_bad_debt_attachments_linked(acc_owner: AccUser):
    acc_owner.books()
    customer = acc_owner.create_customer("倒閉商行")
    item = acc_owner.receivable(customer, 5000)
    court = acc_owner.ok(acc_owner.upload(PDF, "法院文件.pdf"))["result"]
    missing = "8b0f7a3e-1c55-4d5e-9b6f-2c1d0e9f8a7b"
    body = {
        "open_item_ids": [item],
        "doc_date": "2026-11-20",
        "reason": "對方已倒閉",
        "attachment_ids": [missing],
    }
    assert error(acc_owner.post(BAD_DEBTS, body)) == (404, "record_missing")
    settlement = acc_owner.ok(acc_owner.post(BAD_DEBTS, {**body, "attachment_ids": [court]}))[
        "result"
    ]
    out = acc_owner.doc(SETTLEMENTS, settlement)
    assert out["attachments"] == [{"id": court, "file_name": "法院文件.pdf", "mime": PDF_MIME}]


PDF_MIME = "application/pdf"


def test_reupload_of_unreadable_attachment_is_usable(
    acc_owner: AccUser, erp_app: TestClient, prod_engine: Engine
):
    """重複上傳拿到的既有 id，上傳的人一定讀得到、掛得上自己的費用單（final review M-5）；
    沒有上傳過的人照樣讀不到。"""
    company = acc_owner.books()
    voucher = acc_owner.post_voucher("2026-11-05", [("6115", 300, 0), ("cash", 0, 300)])
    photo = acc_owner.ok(acc_owner.upload(PNG, "運費收據.png"))["result"]
    link = {"owner_kind": "voucher", "owner_id": voucher, "attachment_id": photo}
    assert acc_owner.post(f"{ATTACHMENTS}/link", link).status_code == 200
    seller = AccUser(erp_app.app, prod_engine, "seller@example.com")
    add_member(prod_engine, seller, company, "sales")
    other = AccUser(erp_app.app, prod_engine, "other-seller@example.com")
    add_member(prod_engine, other, company, "sales")
    assert error(seller.get(f"{ATTACHMENTS}/{photo}")) == (404, "record_missing")
    again = seller.ok(seller.upload(PNG, "我拍的.png"))["result"]
    assert again == photo
    assert seller.get(f"{ATTACHMENTS}/{photo}").content == PNG
    expense = seller.create_doc(
        EXPENSES, acc_owner.expense_body("6115", 300, attachment_ids=[photo])
    )
    assert [a["id"] for a in seller.doc(EXPENSES, expense)["attachments"]] == [photo]
    # 另一位業務沒有上傳過、也看不到這兩張單據
    assert error(other.get(f"{ATTACHMENTS}/{photo}")) == (404, "record_missing")
