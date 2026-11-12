"""撥款資料契約（Task 16，藍圖 #43）：`ingest_payout_statement` 的版本與
`payout_status` 的唯讀預檢。"""

import uuid
from dataclasses import replace
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.core.problem import Problem
from src.modules.erp.accounting.recon import payouts
from src.modules.erp.accounting.recon.api import (
    FeeIn,
    InvoiceSplitIn,
    PayoutLineIn,
    PayoutStatementIn,
    ingest_payout_statement,
    payout_status,
)
from tests.erp.accounting.closing_helpers import pin_clock, setup_books
from tests.erp.accounting.helpers import PAYOUTS, AccUser
from tests.erp.helpers import CHANNELS, erp_ctx
from tests.prod_helpers import TAX_IDS, error


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_clock(monkeypatch)


def _stmt(channel: str, key: str = "SP-20261115-01", **over: object) -> PayoutStatementIn:
    lines = [
        PayoutLineIn(
            1,
            "order",
            1200,
            [FeeIn("commission", 60), FeeIn("payment_fee", 24)],
            1116,
            channel_order_no="2611150001",
        ),
        # gross − fees ≠ net（平台四捨五入差）：仍寫入，列號放進 mismatched_lines
        PayoutLineIn(
            2,
            "order",
            800,
            [FeeIn("commission", 40)],
            759,
            channel_order_no="2611150002",
            detail={"買家": "王小明"},
        ),
    ]
    base = PayoutStatementIn(
        channel_account_id=uuid.UUID(channel),
        kind="payout",
        statement_key=key,
        period_from=date(2026, 11, 1),
        period_to=date(2026, 11, 14),
        net_amount=1875,
        lines=lines,
        payout_date=date(2026, 11, 15),
        invoice_split=[InvoiceSplitIn("代收金額", 2000, "system")],
        source="api",
        source_ref="batch-1",
    )
    return replace(base, **over)  # type: ignore[arg-type]


def _counts(engine: Engine) -> tuple[int, int]:
    with engine.connect() as conn:
        statements = conn.execute(text("SELECT count(*) FROM acc_payout_statement")).scalar_one()
        lines = conn.execute(text("SELECT count(*) FROM acc_payout_line")).scalar_one()
    return int(statements), int(lines)


def _ingest(engine: Engine, settings: Settings, company: str, stmt: PayoutStatementIn):
    with erp_ctx(engine, settings, company) as ctx:
        return ingest_payout_statement(ctx, stmt)


def _status(engine: Engine, company: str, stmt: PayoutStatementIn) -> str:
    with Session(engine) as db:
        return payout_status(db, uuid.UUID(company), stmt)


def _shopee(owner: AccUser, name: str = "蝦皮好客店") -> str:
    body = {"kind": "shopee", "display_name": name, "external_shop_id": name}
    return owner.create_doc(CHANNELS, body)


def test_unchanged_and_new_version(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    owner = acc_owner
    company = setup_books(owner)
    channel = _shopee(owner)
    first = _ingest(prod_engine, prod_settings, company, _stmt(channel))
    assert first.status == "created" and first.mismatched_lines == [2]
    assert _counts(prod_engine) == (1, 2)
    # 同鍵同內容：unchanged，不寫入
    again = _ingest(prod_engine, prod_settings, company, _stmt(channel))
    assert (again.status, again.statement_id) == ("unchanged", first.statement_id)
    assert again.mismatched_lines == [2]
    assert _counts(prod_engine) == (1, 2)
    # 改一列的 net：新版本，supersedes_id 指向舊版；舊版不變
    changed = _stmt(channel)
    changed.lines[1] = replace(changed.lines[1], net=760)
    newer = _ingest(prod_engine, prod_settings, company, changed)
    assert newer.status == "new_version" and newer.mismatched_lines == []
    assert _counts(prod_engine) == (2, 4)
    with prod_engine.connect() as conn:
        row = conn.execute(
            text("SELECT version, supersedes_id FROM acc_payout_statement WHERE id = :i"),
            {"i": newer.statement_id},
        ).one()
    assert (row.version, row.supersedes_id) == (2, first.statement_id)
    # 撥款資料只能新增
    with pytest.raises(Exception, match="撥款資料只能新增"), prod_engine.begin() as conn:
        conn.execute(text("UPDATE acc_payout_line SET net = 0"))
    with pytest.raises(Exception, match="撥款資料只能新增"), prod_engine.begin() as conn:
        conn.execute(text("DELETE FROM acc_payout_statement"))
    # 清單：舊版「已有新版本」、新版「還沒入帳」
    items = owner.ok(owner.get(PAYOUTS))["items"]
    by_id = {i["id"]: i for i in items}
    assert by_id[str(first.statement_id)]["status"] == "superseded"
    assert by_id[str(newer.statement_id)]["status_label"] == "還沒入帳"
    detail = owner.payout(str(first.statement_id))
    assert detail["superseded_by"] == {"id": str(newer.statement_id)}
    assert detail["next_action"] is None
    labels = [w["label"] for w in detail["warnings"]]
    assert "第 2 列的訂單金額減扣款不等於撥款淨額，請確認平台報表" in labels
    # 狀態篩選的選項來自 /erp/options
    options = owner.ok(owner.get("/api/v1/erp/options"))["payout_statuses"]
    assert [o["value"] for o in options] == list(payouts.STATUS_LABELS)


def test_payout_status_readonly_and_consistent(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    owner = acc_owner
    company = setup_books(owner)
    channel = _shopee(owner)
    stmt = _stmt(channel)
    assert _status(prod_engine, company, stmt) == "new"
    assert _counts(prod_engine) == (0, 0)
    result = _ingest(prod_engine, prod_settings, company, stmt)
    assert result.status == "created"
    with prod_engine.connect() as conn:
        stored = conn.execute(
            text("SELECT content_hash FROM acc_payout_statement WHERE id = :i"),
            {"i": result.statement_id},
        ).scalar_one()
    assert stored == payouts.content_hash(stmt)
    before = _counts(prod_engine)
    assert _status(prod_engine, company, stmt) == "unchanged"
    # 只改 source_ref／source：不在雜湊內，仍是 unchanged
    moved = replace(stmt, source_ref="batch-2", source="file")
    assert payouts.content_hash(moved) == payouts.content_hash(stmt)
    assert _status(prod_engine, company, moved) == "unchanged"
    assert _ingest(prod_engine, prod_settings, company, moved).status == "unchanged"
    assert _counts(prod_engine) == before
    # invoice_split 在雜湊內
    split = replace(stmt, invoice_split=[InvoiceSplitIn("代收金額", 2001, "system")])
    assert payouts.content_hash(split) != payouts.content_hash(stmt)
    changed = _stmt(channel)
    changed.lines[0] = replace(changed.lines[0], net=1117)
    assert _status(prod_engine, company, changed) == "new_version"
    assert _counts(prod_engine) == before
    assert _ingest(prod_engine, prod_settings, company, changed).status == "new_version"
    assert _status(prod_engine, company, changed) == "unchanged"


def test_payout_status_cross_company_hidden(
    acc_owner: AccUser, erp_app: TestClient, prod_engine: Engine
):
    owner = acc_owner
    company = setup_books(owner)
    other = AccUser(erp_app.app, prod_engine, "other@example.com")
    other.ready_books(tax_id=TAX_IDS[1])
    theirs = _shopee(other, "別人家的蝦皮店")
    with pytest.raises(Problem) as caught:
        _status(prod_engine, company, _stmt(theirs))
    assert (caught.value.status, caught.value.code) == (404, "record_missing")
    assert "別人家的蝦皮店" not in caught.value.message


def test_cross_company_channel_hidden(
    acc_owner: AccUser, erp_app: TestClient, prod_engine: Engine, prod_settings: Settings
):
    owner = acc_owner
    company = setup_books(owner)
    other = AccUser(erp_app.app, prod_engine, "other@example.com")
    other.ready_books(tax_id=TAX_IDS[1])
    theirs = _shopee(other, "別人家的蝦皮店")
    with pytest.raises(Problem) as caught:
        _ingest(prod_engine, prod_settings, company, _stmt(theirs))
    assert (caught.value.status, caught.value.code) == (404, "record_missing")
    assert "別人家的蝦皮店" not in caught.value.message
    assert _counts(prod_engine) == (0, 0)
    # HTTP 也一樣
    body = {
        "channel_account_id": theirs,
        "kind": "payout",
        "statement_key": "SP-1",
        "period_from": "2026-11-01",
        "period_to": "2026-11-14",
        "net_amount": 0,
        "lines": [],
    }
    res = owner.post(f"{PAYOUTS}/statements", body)
    assert error(res) == (404, "record_missing")
    assert "別人家的蝦皮店" not in res.text
