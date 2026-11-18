"""發票期別、存證與作廢期限（臺灣時區、遇假日不順延），以及發票不能改、不能刪的 trigger。"""

import uuid
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from src.modules.einvoice.periods import (
    TAIPEI,
    invoice_period,
    period_range,
    store_deadline,
    taipei_date,
    void_deadline,
)
from tests.erp.einvoice.helpers import EinvUser

TW = timezone(timedelta(hours=8))


def test_invoice_period():
    assert invoice_period(date(2026, 11, 5)) == "11512"
    assert invoice_period(date(2026, 1, 31)) == "11502"
    assert invoice_period(date(2026, 12, 31)) == "11512"
    assert invoice_period(date(2026, 2, 1)) == "11502"
    assert period_range("11512") == (date(2026, 11, 1), date(2026, 12, 31))
    assert period_range("11502") == (date(2026, 1, 1), date(2026, 2, 28))
    with pytest.raises(ValueError):
        period_range("11511")
    # 臺灣日期：UTC 11/4 16:30 已經是臺灣的 11/5
    assert taipei_date(datetime(2026, 11, 4, 16, 30, tzinfo=UTC)) == date(2026, 11, 5)


def test_store_deadline_no_holiday_extension():
    base = datetime(2026, 11, 5, 10, 0, tzinfo=TW)
    assert store_deadline(base, "b2c") == datetime(2026, 11, 7, 23, 59, 59, tzinfo=TW)
    assert store_deadline(base, "b2b") == datetime(2026, 11, 12, 23, 59, 59, tzinfo=TW)
    late = datetime(2026, 11, 5, 23, 30, tzinfo=TW)
    assert late.astimezone(UTC).hour == 15
    assert store_deadline(late.astimezone(UTC), "b2c") == datetime(
        2026, 11, 7, 23, 59, 59, tzinfo=TW
    )
    # 期限落在週六（2026-11-07）也不順延
    assert date(2026, 11, 7).weekday() == 5
    assert store_deadline(base, "b2c").date() == date(2026, 11, 7)
    assert store_deadline(base, "b2c").tzinfo == TAIPEI
    assert void_deadline("11512") == datetime(2026, 12, 31, 23, 59, 59, tzinfo=TW)


def _insert_invoice(engine: Engine, company_id: str, status: str, **fields: Any) -> uuid.UUID:
    invoice_id = uuid.uuid4()
    row = {
        "id": invoice_id,
        "company_id": company_id,
        "origin": "system",
        "provider": "simulated",
        "kind": "b2c",
        "tax_type": "1",
        "sales_amount": 1050,
        "total_amount": 1050,
        "status": status,
        **fields,
    }
    cols = ", ".join(row)
    vals = ", ".join(f":{k}" for k in row)
    with engine.begin() as conn:
        conn.execute(text(f"INSERT INTO einvoice ({cols}) VALUES ({vals})"), row)
    return invoice_id


def _add_line(engine: Engine, invoice_id: uuid.UUID, seq: int) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO einvoice_line (invoice_id, seq, description, qty, unit_price_minor, "
                "amount, tax_type) VALUES (:i, :s, '茶葉', 1, 105000, 1050, '1')"
            ),
            {"i": invoice_id, "s": seq},
        )


def _exec(engine: Engine, sql: str, **params: Any) -> None:
    with engine.begin() as conn:
        conn.execute(text(sql), params)


def _rejected(engine: Engine, sql: str, **params: Any) -> None:
    with pytest.raises(DBAPIError) as exc:
        _exec(engine, sql, **params)
    assert "InsufficientPrivilege" in type(exc.value.orig).__name__


def test_immutability_triggers(einv_owner: EinvUser, prod_engine: Engine):
    company_id = einv_owner.ready_einvoice()
    issued = _insert_invoice(
        prod_engine,
        company_id,
        "queued",
        number=None,
    )
    _add_line(prod_engine, issued, 1)
    _exec(
        prod_engine,
        "UPDATE einvoice SET status = 'issued', number = 'ZZ00000000', random_number = '1234', "
        "issued_at = now(), period = '11512' WHERE id = :i",
        i=issued,
    )
    _rejected(prod_engine, "UPDATE einvoice SET total_amount = 1 WHERE id = :i", i=issued)
    _rejected(prod_engine, "UPDATE einvoice SET buyer_tax_id = '22099131' WHERE id = :i", i=issued)
    _rejected(prod_engine, "UPDATE einvoice SET number = 'ZZ00000001' WHERE id = :i", i=issued)
    _rejected(prod_engine, "DELETE FROM einvoice WHERE id = :i", i=issued)
    # 只改狀態允許
    _exec(prod_engine, "UPDATE einvoice SET status = 'stored' WHERE id = :i", i=issued)
    assert einv_owner.invoice(issued)["status"] == "stored"
    # 已送出的發票不能新增、修改或刪除明細
    with pytest.raises(DBAPIError):
        _add_line(prod_engine, issued, 2)
    _rejected(prod_engine, "UPDATE einvoice_line SET amount = 1 WHERE invoice_id = :i", i=issued)
    _rejected(prod_engine, "DELETE FROM einvoice_line WHERE invoice_id = :i", i=issued)

    # queued 發票的明細可刪可加，金額也可以改
    queued = _insert_invoice(prod_engine, company_id, "queued")
    _add_line(prod_engine, queued, 1)
    _exec(prod_engine, "DELETE FROM einvoice_line WHERE invoice_id = :i", i=queued)
    _add_line(prod_engine, queued, 1)
    _add_line(prod_engine, queued, 2)
    _exec(prod_engine, "UPDATE einvoice SET total_amount = 2100 WHERE id = :i", i=queued)
    with prod_engine.connect() as conn:
        lines = conn.execute(
            text("SELECT count(*) FROM einvoice_line WHERE invoice_id = :i"), {"i": queued}
        ).scalar_one()
    assert lines == 2
    # 發票本身仍然不能刪
    _rejected(prod_engine, "DELETE FROM einvoice WHERE id = :i", i=queued)
    # 其他表也拒絕刪除；通路發票模式只能新增
    _rejected(prod_engine, "DELETE FROM einvoice_setting WHERE company_id = :c", c=company_id)
    _exec(
        prod_engine,
        "INSERT INTO einvoice_channel_mode (id, company_id, channel_account_id, invoice_mode, "
        "effective_from) VALUES (:i, :c, :a, 'system', now())",
        i=uuid.uuid4(),
        c=company_id,
        a=uuid.uuid4(),
    )
    _rejected(prod_engine, "UPDATE einvoice_channel_mode SET invoice_mode = 'platform'")
    _rejected(prod_engine, "DELETE FROM einvoice_channel_mode")


def test_sent_invoice_cannot_roll_back(einv_owner: EinvUser, prod_engine: Engine):
    """審查 I-1：已開立的發票先退回 queued 再改金額、明細，最後改成 stored —— 第一步就被拒絕。"""
    company_id = einv_owner.ready_einvoice()
    issued = _insert_invoice(prod_engine, company_id, "queued")
    _add_line(prod_engine, issued, 1)
    _exec(prod_engine, "UPDATE einvoice SET status = 'issuing' WHERE id = :i", i=issued)
    _exec(
        prod_engine,
        "UPDATE einvoice SET status = 'issued', number = 'ZZ00000000', random_number = '1234', "
        "issued_at = now(), period = '11512' WHERE id = :i",
        i=issued,
    )
    for status in ("queued", "rejected", "draft"):
        _rejected(prod_engine, "UPDATE einvoice SET status = :s WHERE id = :i", s=status, i=issued)
    # 整段繞道在同一個交易裡也一樣被拒絕
    with pytest.raises(DBAPIError), prod_engine.begin() as conn:
        conn.execute(text("UPDATE einvoice SET status = 'queued' WHERE id = :i"), {"i": issued})
        conn.execute(text("UPDATE einvoice SET total_amount = 1 WHERE id = :i"), {"i": issued})
        conn.execute(text("UPDATE einvoice SET status = 'stored' WHERE id = :i"), {"i": issued})
    got = einv_owner.invoice(issued)
    assert (got["status"], got["total_amount"]) == ("issued", 1050)

    # 來源與身分欄位、期別在送出後也不能改（審查 M-4）
    for assignment in (
        "source_id = gen_random_uuid()",
        "source_seq = 1",
        "source_kind = 'manual'",
        "request_kind = 'deposit'",
        "origin = 'external'",
        "purpose = 'reissue'",
        "kind = 'b2b'",
        "period = '11602'",
    ):
        _rejected(prod_engine, f"UPDATE einvoice SET {assignment} WHERE id = :i", i=issued)

    # 還沒拿到號碼的 issuing 可以退回 queued 或 rejected（送出失敗重排、被退件），但不能退回 draft
    pending = _insert_invoice(prod_engine, company_id, "issuing")
    _rejected(prod_engine, "UPDATE einvoice SET status = 'draft' WHERE id = :i", i=pending)
    _exec(prod_engine, "UPDATE einvoice SET status = 'rejected' WHERE id = :i", i=pending)
    _exec(prod_engine, "UPDATE einvoice SET total_amount = 2100 WHERE id = :i", i=pending)
    _add_line(prod_engine, pending, 1)
    _exec(prod_engine, "UPDATE einvoice SET status = 'queued' WHERE id = :i", i=pending)
    _exec(prod_engine, "UPDATE einvoice SET status = 'issuing' WHERE id = :i", i=pending)
    _exec(prod_engine, "UPDATE einvoice SET status = 'queued' WHERE id = :i", i=pending)

    # 有號碼的發票即使狀態是 queued 也算已送出：不能改金額、不能動明細
    numbered = _insert_invoice(
        prod_engine, company_id, "queued", number="ZZ00000005", period="11512"
    )
    _rejected(prod_engine, "UPDATE einvoice SET total_amount = 1 WHERE id = :i", i=numbered)
    with pytest.raises(DBAPIError):
        _add_line(prod_engine, numbered, 1)
