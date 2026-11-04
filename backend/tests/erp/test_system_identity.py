"""系統身分（子專案 2 §5.18 第 3 項）：`pipeline.run_system` 的權限、收據與稽核。"""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem
from src.platform import pipeline, receipts
from tests.erp.helpers import ErpUser
from tests.erp.system_helpers import DENIED, EMIT, emit_handler, run_emit


def _count(engine: Engine, table: str, company_id: str) -> int:
    column = "workspace_id" if table == "history" else "company_id"
    with engine.connect() as conn:
        return conn.execute(
            text(f"SELECT count(*) FROM {table} WHERE {column} = :c"), {"c": company_id}
        ).scalar_one()


def test_system_command_audited(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    company_id = owner.ready()
    on_behalf = uuid.UUID(str(owner.account_id))
    out = run_emit(prod_engine, prod_settings, company_id, on_behalf_of=on_behalf)
    assert out.replayed is False and out.result is not None
    with prod_engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT account_id, actor_kind, on_behalf_of_account_id, event, ip "
                "FROM audit_log WHERE company_id = :c AND event = 'test_sys.emit'"
            ),
            {"c": company_id},
        ).one()
        seq = conn.execute(text("SELECT seq FROM workspace WHERE id = :c"), {"c": company_id})
    assert row.actor_kind == "system"
    assert row.account_id is None
    assert row.on_behalf_of_account_id == on_behalf
    assert row.ip is None
    assert seq.scalar_one() == 1
    assert _count(prod_engine, "history", company_id) == 1

    items = owner.ok(owner.get("/api/v1/company/audit?event=test_sys.emit"))["items"]
    assert len(items) == 1
    assert items[0]["actor"] is None
    assert items[0]["actor_kind"] == "system"
    assert items[0]["on_behalf_of"] == {"id": str(on_behalf), "display_name": "測試帳號"}
    # 一般命令的紀錄：帳號身分、沒有代表的人
    owner.create_customer()
    customer = owner.ok(owner.get("/api/v1/company/audit?event=customer.create"))["items"][0]
    assert customer["actor_kind"] == "account" and customer["on_behalf_of"] is None


def test_system_requires_allow_system(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    company_id = owner.ready()
    with pytest.raises(Problem) as exc:
        pipeline.run_system(
            prod_engine,
            prod_settings,
            company_id=uuid.UUID(company_id),
            action=DENIED,
            handler=emit_handler,
            payload={"n": 1},
            key="denied-key-1",
        )
    assert (exc.value.status, exc.value.code) == (403, "permission_denied")
    for table in ("evt_business_event", "receipt", "history"):
        assert _count(prod_engine, table, company_id) == 0
    with prod_engine.connect() as conn:
        audited = conn.execute(
            text("SELECT count(*) FROM audit_log WHERE event = :a"), {"a": DENIED}
        ).scalar_one()
    assert audited == 0


def test_system_unknown_company(prod_engine: Engine, prod_settings: Settings):
    with pytest.raises(Problem) as exc:
        run_emit(prod_engine, prod_settings, str(uuid.uuid4()))
    assert exc.value.code == "company_missing"


def test_system_receipt_scope(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    company_id = owner.ready()
    first = run_emit(prod_engine, prod_settings, company_id, key="sys-key-0001")
    again = run_emit(prod_engine, prod_settings, company_id, key="sys-key-0001")
    assert again.replayed is True and again.result == first.result
    assert _count(prod_engine, "evt_business_event", company_id) == 1
    with pytest.raises(Problem) as exc:
        run_emit(prod_engine, prod_settings, company_id, key="sys-key-0001", n=2)
    assert (exc.value.status, exc.value.code) == (409, "idempotency_conflict")

    # 帳號登出（工作階段刪除、帳號收據串聯刪除）不影響系統收據
    with prod_engine.begin() as conn:
        conn.execute(text("DELETE FROM auth_session"))
    assert run_emit(prod_engine, prod_settings, company_id, key="sys-key-0001").replayed is True

    # 25 小時後清除，同一把 key 會重新執行
    with Session(prod_engine) as db:
        assert receipts.purge_production(db, clock.utcnow() + timedelta(hours=23)) == 0
        assert receipts.purge_production(db, clock.utcnow() + timedelta(hours=25)) == 1
        db.commit()
    assert run_emit(prod_engine, prod_settings, company_id, key="sys-key-0001").replayed is False
    assert _count(prod_engine, "evt_business_event", company_id) == 2


def test_receipt_scope_check(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    """系統收據必須有公司，且不能同時有工作階段。"""
    company_id = owner.ready()
    from sqlalchemy.exc import IntegrityError

    bad = (
        "INSERT INTO receipt (key, hash, expected_version, version, action, created_at, "
        "system_scope, company_id) VALUES ('k', 'h', 0, 1, 'a', now(), true, NULL)"
    )
    with pytest.raises(IntegrityError), prod_engine.begin() as conn:
        conn.execute(text(bad))
    ok = bad.replace("NULL)", ":c)")
    with prod_engine.begin() as conn:
        conn.execute(text(ok), {"c": company_id})
    with pytest.raises(IntegrityError), prod_engine.begin() as conn:
        conn.execute(text(ok), {"c": company_id})


def test_system_mails_delivered_after_commit(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings, monkeypatch: pytest.MonkeyPatch
):
    """系統身分排入的信在提交之後寄出；命令失敗時不寄。"""
    company_id = owner.ready()
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        pipeline.auth_service, "deliver", lambda _s, to, subject, _b: sent.append((to, subject))
    )

    def with_mail(ctx, payload):
        ctx.mails.append(("a@example.com", "通知", "內容"))
        if payload.get("fail"):
            raise Problem(422, "test_fail", "失敗")
        return emit_handler(ctx, {"n": 1})

    def run(key: str, **payload) -> None:
        pipeline.run_system(
            prod_engine,
            prod_settings,
            company_id=uuid.UUID(company_id),
            action=EMIT,
            handler=with_mail,
            payload=payload,
            key=key,
        )

    with pytest.raises(Problem):
        run("mail-key-0001", fail=True)
    assert sent == []
    run("mail-key-0002")
    assert sent == [("a@example.com", "通知")]


def test_system_key_too_long(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    """收據的 key 最多 100 字；超過時在執行 handler 之前就 422，不會跑完才寫不進收據。"""
    company_id = owner.ready()
    called: list[bool] = []

    def handler(ctx, payload):
        called.append(True)
        return None

    for key, ok in (("k" * 101, False), ("k" * 100, True)):
        if ok:
            out = pipeline.run_system(
                prod_engine,
                prod_settings,
                company_id=uuid.UUID(company_id),
                action=EMIT,
                handler=handler,
                payload={},
                key=key,
            )
            assert out.replayed is False
            continue
        with pytest.raises(Problem) as exc:
            pipeline.run_system(
                prod_engine,
                prod_settings,
                company_id=uuid.UUID(company_id),
                action=EMIT,
                handler=handler,
                payload={},
                key=key,
            )
        assert (exc.value.status, exc.value.code) == (422, "key_required")
        assert called == []
    assert called == [True]
