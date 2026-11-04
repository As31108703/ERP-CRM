"""零售會員（子專案 2 §5.12）：手機只留數字比對、會員編號、封存還原、購買紀錄與個資稽核。"""

import csv
import io
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.modules.erp.retail import members
from src.modules.erp.sales import api as sales_api
from src.modules.erp.sales.api import ChannelOrder, ChannelOrderLine
from src.platform.events import TAIPEI
from tests.erp.helpers import MEMBERS, ErpUser, erp_ctx
from tests.prod_helpers import error

TEA = "4710000000017"


def _rows(engine: Engine, sql: str, **params: object) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def _csv(rows: list[list[str]]) -> bytes:
    buf = io.StringIO()
    header = ["日期", "條碼", "數量", "含稅金額", "發票號碼", "member"]
    csv.writer(buf, lineterminator="\r\n").writerows([header, *rows])
    return buf.getvalue().encode("utf-8")


def _today() -> str:
    return datetime.now(TAIPEI).date().isoformat()


def test_member_phone_unique_and_history(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    company = owner.ready()
    amy = owner.create_doc(MEMBERS, {"name": "王小美", "phone": "0912-345-678", "email": "a@x.tw"})
    member = next(m for m in owner.ok(owner.get(MEMBERS))["items"] if m["id"] == amy)
    assert (member["member_no"], member["phone"], member["joined_on"]) == (
        "M000001",
        "0912-345-678",
        _today(),
    )
    assert error(owner.post(MEMBERS, {"name": "別人", "phone": "0912345678"})) == (
        409,
        "phone_taken",
    )
    assert error(owner.post(MEMBERS, {"name": "別人", "member_no": " m000001 "})) == (
        409,
        "code_taken",
    )
    bob = owner.create_doc(MEMBERS, {"name": "陳大文", "member_no": "VIP-1"})
    # 搜尋（姓名、手機數字、會員編號）、封存與還原
    assert [m["id"] for m in owner.ok(owner.get(f"{MEMBERS}?q=0912345678"))["items"]] == [amy]
    assert [m["id"] for m in owner.ok(owner.get(f"{MEMBERS}?q=vip"))["items"]] == [bob]
    assert owner.post(f"{MEMBERS}/{bob}/archive", {}, record_version=1).status_code == 200
    assert [m["id"] for m in owner.ok(owner.get(MEMBERS))["items"]] == [amy]
    listed = owner.ok(owner.get(f"{MEMBERS}?include_archived=true"))
    assert {m["id"] for m in listed["items"]} == {amy, bob} and listed["next_cursor"] is None
    assert owner.post(f"{MEMBERS}/{bob}/restore", {}, record_version=2).status_code == 200
    # 修改：手機改成別人的 409；個資欄位的稽核只記「已變更」
    assert error(owner.patch(f"{MEMBERS}/{bob}", {"phone": "0912 345 678"}, record_version=3)) == (
        409,
        "phone_taken",
    )
    res = owner.patch(f"{MEMBERS}/{amy}", {"name": "王美美", "notes": "常客"}, record_version=1)
    assert res.status_code == 200, res.text
    [log] = _rows(
        prod_engine, "SELECT changes FROM audit_log WHERE event = 'member.update' ORDER BY id"
    )
    assert log["changes"]["name"] == {"changed": True}
    assert log["changes"]["notes"] == {"from": None, "to": "常客"}
    [created] = _rows(
        prod_engine, "SELECT changes FROM audit_log WHERE event = 'member.create' LIMIT 1"
    )
    assert "0912" not in str(created["changes"])

    # 購買紀錄：門市銷售帶會員手機的明細
    store = owner.warehouse("中山店", kind="store")
    tea = owner.item("茉莉綠茶", code="TEA-1", barcode=TEA, sale_price_minor=5000)
    owner.stock(tea, store, "10")
    batch = owner.upload_import(
        "store_sale",
        _csv([[_today(), TEA, "2", "100", "AB-00000001", "0912345678"]]),
        {"warehouse_id": store, "key_type": "barcode"},
    )
    assert owner.import_batch(batch)["summary"]["ok"] == 1
    assert owner.import_verb(batch, "confirm").status_code == 200
    [sale_id] = owner.import_batch(batch)["result"]["store_sale_ids"]

    # 買方手機相同的通路訂單
    channel = owner.channel()
    order = ChannelOrder(
        channel_account_id=uuid.UUID(channel),
        channel_order_no="W-001",
        placed_at=datetime.now(TAIPEI),
        lines=[ChannelOrderLine(qty=Decimal(1), unit_price_minor=5000, item_code="TEA-1")],
        order_total=50,
        buyer={"name": "王小美", "phone": "0912-345-678", "email": None},
    )
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        result = sales_api.create_channel_order(ctx, order)
    assert result.order_id is not None

    history = owner.ok(owner.get(f"{MEMBERS}/{amy}/history"))["items"]
    kinds = {(h["kind"], h["doc_id"]) for h in history}
    assert kinds == {("rtl_store_sale", sale_id), ("sal_order", str(result.order_id))}
    sale = next(h for h in history if h["kind"] == "rtl_store_sale")
    assert (sale["kind_label"], sale["item_name"], sale["qty"], sale["doc_date"]) == (
        "門市銷售",
        "茉莉綠茶",
        "2",
        _today(),
    )
    assert sale["doc_no"].startswith("RS-")
    assert owner.ok(owner.get(f"{MEMBERS}/{bob}/history"))["items"] == []


def test_member_service_functions(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    """SP6 搬遷直接呼叫的服務函式，與 HTTP 走同一套規則。"""
    company = owner.ready()
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        member_id = members.create_member(ctx, {"name": "林小華", "phone": "0922000111"})
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        members.update_member(ctx, {"email": "h@x.tw"}, member_id, 1)
    [row] = owner.ok(owner.get(MEMBERS))["items"]
    assert (row["id"], row["email"], row["row_version"]) == (member_id, "h@x.tw", 2)
    assert error(owner.post(MEMBERS, {"name": "x", "phone": "0922-000-111"})) == (
        409,
        "phone_taken",
    )
