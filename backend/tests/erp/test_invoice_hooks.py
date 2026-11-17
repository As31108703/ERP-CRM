"""發票請求與處理器掛鉤（子專案 2 §5.12），以及門市發票登錄掛鉤。"""

import uuid
from collections.abc import Iterator
from datetime import date
from typing import Any, Literal

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlmodel import Session

from src.config.settings import Settings
from src.core.problem import Problem
from src.modules.erp import invoice_hooks, invoice_requests, store_invoice_hooks
from src.modules.erp.invoice_requests import InvoiceRequestRow
from src.platform import pipeline, secretbox
from src.platform.context import CommandContext
from tests.erp.helpers import ErpUser, erp_ctx
from tests.erp.system_helpers import EMIT
from tests.prod_helpers import TAX_IDS, error

CONTENT = {
    "buyer_tax_id": None,
    "buyer_name": "王小明",
    "lines": [
        {
            "item_id": None,
            "description": "茶葉",
            "qty": "2",
            "unit_price_minor": 10000,
            "tax_type": "taxable",
            "amount": 200,
        }
    ],
    "price_includes_tax": True,
    "net": 190,
    "tax": 10,
    "total": 200,
}


class FakeHandler:
    def __init__(self, *, fail: bool = False, withdraw: str = "withdrawn") -> None:
        self.accepted: list[int] = []
        self.withdrawn: list[int] = []
        self.fail = fail
        self.withdraw_result = withdraw

    def accept(self, ctx: CommandContext, request: InvoiceRequestRow) -> invoice_hooks.AcceptResult:
        if self.fail:
            raise RuntimeError("加值中心連線失敗")
        self.accepted.append(request.id)
        return invoice_hooks.AcceptResult(accepted=True)

    def withdraw(
        self, ctx: CommandContext, request: InvoiceRequestRow
    ) -> Literal["withdrawn", "too_late"]:
        self.withdrawn.append(request.id)
        return self.withdraw_result  # type: ignore[return-value]


@pytest.fixture(autouse=True)
def _clear_hooks() -> Iterator[None]:
    invoice_hooks.clear()
    store_invoice_hooks.clear()
    yield
    invoice_hooks.clear()
    store_invoice_hooks.clear()


def _create(ctx: CommandContext, source_id: uuid.UUID, kind: str = "sale") -> InvoiceRequestRow:
    return invoice_requests.create(
        ctx,
        kind=kind,
        source_kind="shipment",
        source_id=source_id,
        source_doc_no="SH-202611-0001",
        content=CONTENT,
    )


def _system(engine: Engine, settings: Settings, company_id: str, fn: Any) -> pipeline.SystemResult:
    return pipeline.run_system(
        engine,
        settings,
        company_id=uuid.UUID(company_id),
        action=EMIT,
        handler=lambda ctx, _p: fn(ctx),
        payload={},
        key=uuid.uuid4().hex,
    )


def test_list_masks_buyer(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    """清單輸出同訂單：不給載具密文，只給遮罩；電子郵件只留第一個字與網域。"""
    company_id = owner.ready()
    enc = secretbox.encrypt_text(prod_settings, secretbox.CARRIER_ID, "/ABC1234")
    content = {**CONTENT, "buyer_email": "wang@example.com", "carrier_type": "3J0002"}
    with erp_ctx(prod_engine, prod_settings, company_id) as ctx:
        invoice_requests.create(
            ctx,
            kind="sale",
            source_kind="shipment",
            source_id=uuid.uuid4(),
            source_doc_no="SH-202611-0001",
            content={**content, "carrier_id_enc": enc},
        )
    [item] = owner.ok(owner.get("/api/v1/erp/invoice-requests"))["items"]
    got = item["content"]
    assert "carrier_id_enc" not in got
    assert got["carrier_id_masked"] == "****1234"
    assert got["buyer_email"] == "w***@example.com"
    assert got["buyer_name"] == "王小明" and got["carrier_type"] == "3J0002"
    assert enc not in owner.get("/api/v1/erp/invoice-requests").text


@pytest.mark.usefixtures("without_einvoice_hooks")
def test_pending_without_handler(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    company_id = owner.ready()
    source = uuid.uuid4()
    with erp_ctx(prod_engine, prod_settings, company_id) as ctx:
        row = _create(ctx, source)
    assert row.status == "pending" and row.seq == 1
    assert row.content["schema"] == 1
    # 沒有給的鍵補上 null（明細與扣抵為空陣列），處理器拿到的形狀固定
    assert row.content["carrier_type"] is None and row.content["deposit_applied"] == []
    with Session(prod_engine) as db:
        pending = invoice_requests.pending(db, uuid.UUID(company_id))
        assert [r.id for r in pending] == [row.id]
        assert invoice_requests.get(db, uuid.UUID(company_id), row.id).source_id == source
    items = owner.ok(owner.get("/api/v1/erp/invoice-requests?status=pending"))["items"]
    assert [i["id"] for i in items] == [row.id]
    assert items[0]["kind"] == "sale" and items[0]["source_doc_no"] == "SH-202611-0001"
    assert owner.ok(owner.get("/api/v1/erp/invoice-requests?status=done"))["items"] == []
    assert error(owner.get("/api/v1/erp/invoice-requests?status=nope")) == (422, "query_invalid")


def test_unknown_content_key_rejected(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    company_id = owner.ready()
    with erp_ctx(prod_engine, prod_settings, company_id, commit=False) as ctx:
        with pytest.raises(ValueError):
            invoice_requests.create(
                ctx,
                kind="sale",
                source_kind="shipment",
                source_id=uuid.uuid4(),
                source_doc_no="SH-1",
                content={"buyer_nmae": "打錯"},
            )


def test_handler_accepts_in_same_transaction(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    company_id = owner.ready()
    handler = FakeHandler()
    invoice_hooks.register(handler)
    assert invoice_hooks.current() is handler
    rows: list[InvoiceRequestRow] = []
    _system(
        prod_engine, prod_settings, company_id, lambda ctx: rows.append(_create(ctx, uuid.uuid4()))
    )
    assert rows[0].status == "accepted"
    assert handler.accepted == [rows[0].id]
    with Session(prod_engine) as db:
        assert invoice_requests.get(db, uuid.UUID(company_id), rows[0].id).status == "accepted"

    # 處理器失敗：整個命令回滾，請求不存在
    invoice_hooks.register(FakeHandler(fail=True))
    source = uuid.uuid4()
    with pytest.raises(RuntimeError):
        _system(prod_engine, prod_settings, company_id, lambda ctx: _create(ctx, source))
    with prod_engine.connect() as conn:
        n = conn.execute(
            text("SELECT count(*) FROM evt_invoice_request WHERE source_id = :s"), {"s": source}
        ).scalar_one()
    assert n == 0


def test_withdraw(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    company_id = owner.ready()
    with erp_ctx(prod_engine, prod_settings, company_id) as ctx:
        original = _create(ctx, uuid.uuid4())
        assert invoice_requests.withdraw(ctx, original) == "withdrawn"
    with Session(prod_engine) as db:
        rows = db.execute(
            text("SELECT kind, status, original_request_id FROM evt_invoice_request ORDER BY id")
        ).all()
    assert [tuple(r) for r in rows] == [
        ("sale", "withdrawn", None),
        ("withdraw", "done", original.id),
    ]


def test_withdraw_too_late(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    company_id = owner.ready()
    handler = FakeHandler(withdraw="too_late")
    invoice_hooks.register(handler)
    with erp_ctx(prod_engine, prod_settings, company_id) as ctx:
        original = _create(ctx, uuid.uuid4())
        assert invoice_requests.withdraw(ctx, original) == "too_late"
    assert len(handler.withdrawn) == 1
    with Session(prod_engine) as db:
        rows = db.execute(text("SELECT kind, status FROM evt_invoice_request ORDER BY id")).all()
    # 來不及撤回：原請求不變，也不留撤回請求
    assert [tuple(r) for r in rows] == [("sale", "accepted")]


def test_unique_per_source_kind_seq(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    company_id = owner.ready()
    source = uuid.uuid4()
    with erp_ctx(prod_engine, prod_settings, company_id) as ctx:
        first = _create(ctx, source, kind="deposit")
        second = invoice_requests.create(
            ctx,
            kind="deposit",
            source_kind="sales_order",
            source_id=source,
            source_doc_no="SO-1",
            content=CONTENT,
        )
        third = _create(ctx, source, kind="deposit")
    assert (first.seq, second.seq, third.seq) == (1, 1, 2)
    dup = (
        "INSERT INTO evt_invoice_request (company_id, kind, source_kind, source_id, "
        "source_doc_no, seq, content, status, created_at) "
        "VALUES (:c, 'deposit', 'shipment', :s, 'X', 2, '{}'::jsonb, 'pending', now())"
    )
    with pytest.raises(IntegrityError), prod_engine.begin() as conn:
        conn.execute(text(dup), {"c": company_id, "s": source})
    # 只能更新狀態、發票號碼與日期
    with pytest.raises(DBAPIError), prod_engine.begin() as conn:
        conn.execute(text("UPDATE evt_invoice_request SET content = '{}'::jsonb"))
    with pytest.raises(DBAPIError), prod_engine.begin() as conn:
        conn.execute(text("DELETE FROM evt_invoice_request"))
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE evt_invoice_request SET status = 'done', invoice_no = 'AB12345678', "
                "invoice_date = :d WHERE id = :id"
            ),
            {"d": date(2026, 11, 4), "id": first.id},
        )


def test_invoice_requests_permission(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE workspace SET modules = array_remove(modules, 'sales') WHERE id = :c"),
            {"c": owner.company_id},
        )
    assert error(owner.get("/api/v1/erp/invoice-requests")) == (403, "module_disabled")


def test_store_invoice_hooks():
    assert store_invoice_hooks.current() is None
    calls: list[Any] = []

    class Handler:
        def register(
            self,
            ctx: CommandContext,
            store_sale_id: uuid.UUID,
            invoices: list[store_invoice_hooks.StoreSaleInvoice],
        ) -> store_invoice_hooks.RegisterResult:
            calls.append(invoices)
            return store_invoice_hooks.RegisterResult(
                registered=[i.invoice_no for i in invoices], skipped=[]
            )

        def withdraw(self, ctx: CommandContext, store_sale_id: uuid.UUID) -> None:
            calls.append(store_sale_id)

    handler = Handler()
    store_invoice_hooks.register(handler)
    assert store_invoice_hooks.current() is handler
    inv = store_invoice_hooks.StoreSaleInvoice(
        invoice_no="AB12345678",
        invoice_date=date(2026, 11, 4),
        tax_type="taxable",
        total=105,
        buyer_tax_id=None,
        voided=False,
    )
    result = handler.register(None, uuid.uuid4(), [inv])  # type: ignore[arg-type]
    assert result.registered == ["AB12345678"] and result.skipped == []
    store_invoice_hooks.clear()
    assert store_invoice_hooks.current() is None


def test_withdraw_other_company_rejected(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    first_company = owner.ready()
    second_company = owner.create_company(TAX_IDS[1], name="乙公司")
    with erp_ctx(prod_engine, prod_settings, first_company) as ctx:
        original = _create(ctx, uuid.uuid4())
    with erp_ctx(prod_engine, prod_settings, second_company, commit=False) as ctx:
        with pytest.raises(Problem) as exc:
            invoice_requests.withdraw(ctx, original)
    assert exc.value.code == "invoice_request_missing"
    with Session(prod_engine) as db:
        assert invoice_requests.get(db, uuid.UUID(first_company), original.id).status == "pending"
