"""保存期滿清除個資（子專案 6 Task 20）：排程只改登記的欄位與 JSON 鍵、`erpcrm.pii_redact`
只放行刪除字樣、這家公司、登記過的位置；停在 committing 的匯入原檔與過期的當事人匯出檔清除。"""

from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from src.core import clock
from src.modules.privacy import retention
from tests.erp.einvoice.conftest import _einvoice_hooks, _simulated_provider  # noqa: F401
from tests.launch.privacy_helpers import EMAIL, World, build_world, exec_sql, new_id
from tests.prod_helpers import TAX_IDS

ERASED = retention.ERASED


@pytest.fixture
def app(make_prod_client: Callable[..., TestClient]) -> TestClient:
    return make_prod_client()


@pytest.fixture
def world(app: TestClient, prod_engine: Engine) -> World:
    return build_world(app, prod_engine)


def _erase(w: World) -> None:
    request_id = w.owner.ok(w.owner.new_request())["result"]
    res = w.owner.subject("erase", request_id)
    assert res.status_code == 200, res.text


def _snapshot(w: World) -> dict[str, Any]:
    return {
        "request": w.owner.rows("SELECT * FROM evt_invoice_request WHERE id = :i", i=w.request_id),
        "invoice": w.owner.rows("SELECT * FROM einvoice WHERE id = :i", i=w.invoice_id),
        "order": w.owner.rows("SELECT * FROM sal_order WHERE id = :i", i=w.order),
        "retention": w.owner.rows("SELECT * FROM pii_retention ORDER BY id"),
    }


def test_clear_after_follows_books_retention() -> None:
    from datetime import date

    assert retention.clear_after(date(2026, 3, 5)) == date(2037, 1, 1)
    assert retention.retained_until(retention.clear_after(date(2026, 12, 31))) == date(2036, 12, 31)


def test_sweeper_redacts_only_registered_fields(world: World) -> None:
    w = world
    _erase(w)
    before = _snapshot(w)
    # 還沒到期：不動
    w.owner.run_scheduled(retention.KIND)
    assert _snapshot(w) == before

    exec_sql(w.owner.engine, "UPDATE pii_retention SET clear_after = current_date - 1")
    w.owner.run_scheduled(retention.KIND)
    [request] = w.owner.rows("SELECT * FROM evt_invoice_request WHERE id = :i", i=w.request_id)
    [old_request] = before["request"]
    assert request["content"]["buyer_email"] == ERASED
    if old_request["content"]["buyer_name"]:
        assert request["content"]["buyer_name"] == ERASED
    assert request["content"]["total"] == old_request["content"]["total"]
    assert request["content"]["lines"] == old_request["content"]["lines"]
    assert request["invoice_no"] == old_request["invoice_no"] is not None
    assert request["status"] == old_request["status"]
    [invoice] = w.owner.rows("SELECT * FROM einvoice WHERE id = :i", i=w.invoice_id)
    [old_invoice] = before["invoice"]
    assert invoice["buyer_email"] == ERASED
    assert invoice["number"] == old_invoice["number"]
    assert invoice["total_amount"] == old_invoice["total_amount"]
    assert invoice["issued_at"] == old_invoice["issued_at"]
    [order] = w.owner.rows("SELECT * FROM sal_order WHERE id = :i", i=w.order)
    assert order["buyer"] == {"name": ERASED, "phone": ERASED, "email": ERASED, "address": ERASED}
    assert order["doc_no"] == before["order"][0]["doc_no"]
    rows = w.owner.rows("SELECT cleared_at FROM pii_retention")
    assert rows and all(r["cleared_at"] is not None for r in rows)
    cleared = w.owner.audit_rows(retention.CLEAR)
    assert {r["actor_kind"] for r in cleared} == {"system"}
    assert all(EMAIL not in str(r["changes"]) for r in cleared)

    # 再執行一次不變
    after = _snapshot(w)
    w.owner.run_scheduled(retention.KIND)
    assert _snapshot(w) == after


def _attempt(engine: Engine, flag: str | None, sql: str, **params: Any) -> bool:
    class _Rollback(Exception):
        pass

    try:
        with engine.begin() as conn:
            if flag is not None:
                conn.execute(text("SELECT set_config('erpcrm.pii_redact', :c, true)"), {"c": flag})
            conn.execute(text(sql), params)
            raise _Rollback
    except _Rollback:
        return True
    except DBAPIError as exc:
        assert getattr(exc.orig, "sqlstate", None) == "42501", exc
        return False


def test_redact_flag_cannot_change_other_columns(erp_app: TestClient, prod_engine: Engine) -> None:
    # 雲端版：兩家公司
    w = build_world(erp_app, prod_engine)
    b = build_world(erp_app, prod_engine, "b-", TAX_IDS[1])
    engine = prod_engine
    name = (
        "UPDATE evt_invoice_request SET content = jsonb_set(content, '{buyer_email}', "
        "to_jsonb(CAST(:v AS text))) WHERE id = :i"
    )
    total = (
        "UPDATE evt_invoice_request SET content = jsonb_set(content, '{total}', '1') WHERE id = :i"
    )
    rid = w.request_id
    # 還沒登記保存期限：旗標也不放行
    assert not _attempt(engine, w.company, name, v=ERASED, i=rid)
    _erase(w)
    assert _attempt(engine, w.company, name, v=ERASED, i=rid)
    assert not _attempt(engine, w.company, name, v="別人@example.com", i=rid)
    assert not _attempt(engine, w.company, total, i=rid)
    assert not _attempt(engine, None, name, v=ERASED, i=rid)
    # 旗標給 B 公司時改 A 公司的列、給 A 公司時改 B 公司的列都被拒絕
    company_b = b.company
    _erase(b)
    assert not _attempt(engine, company_b, name, v=ERASED, i=rid)
    assert not _attempt(engine, w.company, name, v=ERASED, i=b.request_id)
    assert _attempt(engine, company_b, name, v=ERASED, i=b.request_id)
    # 連同其他鍵一起改、刪掉鍵都不行
    both = (
        "UPDATE evt_invoice_request SET status = 'withdrawn', content = jsonb_set(content, "
        "'{buyer_email}', to_jsonb(CAST(:v AS text))) WHERE id = :i"
    )
    assert not _attempt(engine, w.company, both, v=ERASED, i=rid)
    assert not _attempt(
        engine,
        w.company,
        "UPDATE evt_invoice_request SET content = content - 'buyer_email' WHERE id = :i",
        i=rid,
    )

    iid = w.invoice_id
    assert _attempt(
        engine, w.company, "UPDATE einvoice SET buyer_email = :v WHERE id = :i", v=ERASED, i=iid
    )
    assert not _attempt(
        engine, w.company, "UPDATE einvoice SET buyer_email = 'x@example.com' WHERE id = :i", i=iid
    )
    assert not _attempt(
        engine, w.company, "UPDATE einvoice SET total_amount = 1 WHERE id = :i", i=iid
    )
    assert not _attempt(
        engine,
        w.company,
        "UPDATE einvoice SET buyer_email = :v, remark = 'x' WHERE id = :i",
        v=ERASED,
        i=iid,
    )
    assert not _attempt(
        engine, company_b, "UPDATE einvoice SET buyer_email = :v WHERE id = :i", v=ERASED, i=iid
    )
    assert not _attempt(
        engine, None, "UPDATE einvoice SET buyer_email = :v WHERE id = :i", v=ERASED, i=iid
    )


def test_redact_function_in_all_three_guards(prod_engine: Engine) -> None:
    """三個守門函式同時保留停用刪除、金鑰輪換與個資清除三段（preflight R-26）。"""
    with prod_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT proname, prosrc FROM pg_proc WHERE proname IN "
                "('evt_invoice_request_guard', 'einvoice_guard', 'einvoice_void_guard')"
            )
        ).all()
    assert len(rows) == 3
    for row in rows:
        assert "erpcrm_purge_row_allowed" in row.prosrc, row.proname
        assert "erpcrm_rotate_" in row.prosrc, row.proname
        assert "erpcrm_pii_redact_ok" in row.prosrc, row.proname


def test_stale_committing_import_file_and_expired_exports_cleared(world: World) -> None:
    w = world
    now = clock.utcnow()
    stale, fresh = new_id(), new_id()
    for batch, age in ((stale, timedelta(days=31)), (fresh, timedelta(days=1))):
        exec_sql(
            w.owner.engine,
            "INSERT INTO imp_batch (id, company_id, kind, status, file_name, file_sha256, "
            "file_data, encoding, header_row, headers, mapping, enum_values, params, "
            "created_at, updated_at) VALUES (:id, :c, 'customers', 'committing', 'a.csv', "
            ":sha, :data, 'utf-8', 0, '[]', '{}', '{}', '{}', :at, :at)",
            id=batch,
            c=w.company,
            sha="0" * 64,
            data=b"name,phone\n",
            at=now - age,
        )
    request_id = w.owner.ok(w.owner.new_request(kind="access"))["result"]
    assert w.owner.subject("export", request_id).status_code == 200
    exec_sql(w.owner.engine, "UPDATE privacy_export SET expires_at = now() - interval '1 minute'")
    w.owner.run_scheduled(retention.KIND)
    data = {
        str(r["id"]): r["file_data"]
        for r in w.owner.rows(
            "SELECT id, file_data FROM imp_batch WHERE id IN (:a, :b)", a=stale, b=fresh
        )
    }
    assert data[stale] is None and data[fresh] is not None
    assert w.owner.rows("SELECT file_data FROM privacy_export") == [{"file_data": None}]
