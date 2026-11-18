"""憑證保管庫（子專案 4 §5.3）：密文綁定公司、憑證與識別，搬到別列解不開；驗證錯誤與稽核
不帶金鑰值；同一種類以 `ref` 區分多筆；只在正式模式提供。"""

import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem
from src.platform import commands, credentials, pipeline
from src.platform.commands import Command
from src.platform.context import CommandContext, WorkspaceRow

KIND = "test_kind"
HK = "HK_TEST_1234567"
IV = "IV_TEST_7654321"
PUT_ACTION = "test_cred.put"

OTHER_KIND = "test_kind_other"
for _kind in (KIND, OTHER_KIND):
    credentials.register_kind(
        _kind, ("hash_key", "hash_iv"), "hash_key", {"hash_key": "HashKey", "hash_iv": "HashIV"}
    )
# 只在測試中宣告的命令：以系統身分寫入憑證（經過命令管線，才有稽核與收據）
commands.register_production(
    "test_cred",
    Command(PUT_ACTION, "company:manage", "update", allow_system=True, label="測試：寫入憑證"),
)


def _put_handler(ctx: CommandContext, payload: dict[str, Any]) -> str | None:
    return str(credentials.put(ctx, KIND, payload["values"], ref=payload.get("ref", "default")))


def _company(engine: Engine, tax_id: str) -> str:
    with Session(engine) as db:
        row = WorkspaceRow(
            generation_id="test",
            industry="retail",
            company_name=f"測試公司{tax_id}",
            modules=[],
            template_version=1,
            tax_id=tax_id,
        )
        db.add(row)
        db.commit()
        return str(row.id)


@pytest.fixture
def companies(prod_engine: Engine) -> tuple[str, str]:
    return _company(prod_engine, "12345675"), _company(prod_engine, "04595257")


@contextmanager
def _ctx(engine: Engine, settings: Settings, company_id: str) -> Iterator[CommandContext]:
    with Session(engine, expire_on_commit=False) as db:
        company = db.get(WorkspaceRow, uuid.UUID(company_id))
        assert company is not None
        yield CommandContext(
            db=db,
            session_row=None,
            workspace=company,
            now=clock.utcnow(),
            settings=settings,
            mode=settings.app.mode,
        )
        db.commit()


def _put(
    engine: Engine,
    settings: Settings,
    company_id: str,
    values: dict[str, str],
    *,
    kind: str = KIND,
    **kw: Any,
) -> uuid.UUID:
    with _ctx(engine, settings, company_id) as ctx:
        return credentials.put(ctx, kind, values, **kw)


def _load(
    engine: Engine, settings: Settings, company_id: str, *, kind: str = KIND, **kw: Any
) -> dict[str, str]:
    with Session(engine) as db:
        out = credentials.load(db, settings, company_id, kind, **kw)
    return {k: v.get_secret_value() for k, v in out.items()}


def _status(engine: Engine, company_id: str, **kw: Any) -> credentials.CredentialStatus:
    with Session(engine) as db:
        return credentials.status(db, company_id, KIND, **kw)


def _copy_ciphertext(engine: Engine, src_id: uuid.UUID, dst_id: uuid.UUID) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE integration_credential SET ciphertext = "
                "(SELECT ciphertext FROM integration_credential WHERE id = :s) WHERE id = :d"
            ),
            {"s": src_id, "d": dst_id},
        )


def _problem(exc: pytest.ExceptionInfo[Problem]) -> tuple[int, str]:
    return exc.value.status, exc.value.code


def test_bound_ciphertext_cannot_move(
    prod_engine: Engine, prod_settings: Settings, companies: tuple[str, str]
):
    a, b = companies
    a_id = _put(prod_engine, prod_settings, a, {"hash_key": HK, "hash_iv": IV})
    with prod_engine.connect() as conn:
        cipher = conn.execute(
            text("SELECT ciphertext FROM integration_credential WHERE id = :i"), {"i": a_id}
        ).scalar_one()
    assert HK not in cipher and IV not in cipher
    status = _status(prod_engine, a)
    assert status.configured is True and status.last4 == "4567"
    assert status.updated_at is not None
    assert _load(prod_engine, prod_settings, a) == {"hash_key": HK, "hash_iv": IV}

    b_id = _put(prod_engine, prod_settings, b, {"hash_key": "HK_B_00000000", "hash_iv": "IV_B_0"})
    _copy_ciphertext(prod_engine, a_id, b_id)
    with pytest.raises(Problem) as exc:
        _load(prod_engine, prod_settings, b)
    assert _problem(exc) == (409, "credential_unreadable")
    assert exc.value.message == "金鑰無法解開，請重新輸入"
    assert HK not in str(exc.value)
    # 例外鏈不留下帶著解密內容的原始例外
    assert exc.value.__context__ is None and exc.value.__cause__ is None

    # 換了 APP__SECRET_KEY 也解不開（同一個錯誤）
    other = prod_settings.model_copy(
        update={
            "app": prod_settings.app.model_copy(
                update={"secret_key": type(prod_settings.app.secret_key)("x" * 40)}
            )
        }
    )
    with pytest.raises(Problem) as exc:
        _load(prod_engine, other, a)
    assert _problem(exc) == (409, "credential_unreadable")


def test_put_validation_and_audit(
    prod_engine: Engine, prod_settings: Settings, companies: tuple[str, str]
):
    a, _ = companies
    with pytest.raises(Problem) as exc:
        _put(prod_engine, prod_settings, a, {"hash_key": HK})
    assert _problem(exc) == (422, "credential_invalid")
    assert "缺少" in exc.value.message and "HashIV" in exc.value.message
    assert HK not in exc.value.message
    with pytest.raises(Problem) as exc:
        _put(prod_engine, prod_settings, a, {"hash_key": HK, "hash_iv": "   "})
    assert _problem(exc) == (422, "credential_invalid") and HK not in exc.value.message
    with pytest.raises(Problem) as exc:
        _put(prod_engine, prod_settings, a, {"hash_key": HK, "hash_iv": IV, "extra": IV})
    assert _problem(exc) == (422, "credential_invalid") and IV not in exc.value.message

    # 經過命令管線寫入：稽核只記「已變更」，稽核紀錄與收據都找不到金鑰原文
    for values in ({"hash_key": HK, "hash_iv": IV}, {"hash_key": HK + "9", "hash_iv": IV + "9"}):
        out = pipeline.run_system(
            prod_engine,
            prod_settings,
            company_id=uuid.UUID(a),
            action=PUT_ACTION,
            handler=_put_handler,
            payload={"values": values},
            key=uuid.uuid4().hex,
        )
        assert out.result is not None
    with prod_engine.connect() as conn:
        changes = (
            conn.execute(
                text("SELECT changes FROM audit_log WHERE company_id = :c AND event = :e"),
                {"c": a, "e": PUT_ACTION},
            )
            .scalars()
            .all()
        )
        assert changes == [{"changed": True}, {"changed": True}]
        for table in ("audit_log", "receipt", "history"):
            hits = conn.execute(
                text(f"SELECT count(*) FROM {table} t WHERE t::text LIKE :hk OR t::text LIKE :iv"),
                {"hk": f"%{HK}%", "iv": f"%{IV}%"},
            ).scalar_one()
            assert hits == 0, table
    assert _load(prod_engine, prod_settings, a)["hash_key"] == HK + "9"


def test_ref_separates_rows_and_binds(
    prod_engine: Engine, prod_settings: Settings, companies: tuple[str, str]
):
    a, _ = companies
    shop_a = {"hash_key": "KEY_SHOP_A_1111", "hash_iv": "IV_SHOP_A"}
    shop_b = {"hash_key": "KEY_SHOP_B_2222", "hash_iv": "IV_SHOP_B"}
    id_a = _put(prod_engine, prod_settings, a, shop_a, ref="shop-a")
    id_b = _put(prod_engine, prod_settings, a, shop_b, ref="shop-b")
    assert id_a != id_b
    with prod_engine.connect() as conn:
        refs = (
            conn.execute(
                text("SELECT ref FROM integration_credential WHERE company_id = :c ORDER BY ref"),
                {"c": a},
            )
            .scalars()
            .all()
        )
    assert refs == ["shop-a", "shop-b"]
    assert _load(prod_engine, prod_settings, a, ref="shop-a") == shop_a
    assert _load(prod_engine, prod_settings, a, ref="shop-b") == shop_b
    assert _status(prod_engine, a, ref="shop-a").last4 == "1111"
    assert _status(prod_engine, a, ref="shop-b").last4 == "2222"

    again = {"hash_key": "KEY_SHOP_A_3333", "hash_iv": "IV_SHOP_A2"}
    assert _put(prod_engine, prod_settings, a, again, ref="shop-a") == id_a
    assert _load(prod_engine, prod_settings, a, ref="shop-a") == again

    _copy_ciphertext(prod_engine, id_a, id_b)
    with pytest.raises(Problem) as exc:
        _load(prod_engine, prod_settings, a, ref="shop-b")
    assert _problem(exc) == (409, "credential_unreadable")

    with pytest.raises(Problem) as exc:
        _load(prod_engine, prod_settings, a, ref="shop-c")
    assert _problem(exc) == (409, "credential_missing")
    assert _status(prod_engine, a, ref="shop-c").configured is False

    with pytest.raises(IntegrityError), prod_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO integration_credential "
                "(id, company_id, kind, ref, ciphertext, last4, updated_at) "
                "VALUES (:i, :c, :k, 'shop-a', 'x', NULL, now())"
            ),
            {"i": uuid.uuid4(), "c": a, "k": KIND},
        )

    # 資料列不能刪除
    with pytest.raises(Exception) as exc_del, prod_engine.begin() as conn:
        conn.execute(text("DELETE FROM integration_credential WHERE id = :i"), {"i": id_a})
    assert "不能刪除" in str(exc_del.value)


def test_default_ref(prod_engine: Engine, prod_settings: Settings, companies: tuple[str, str]):
    a, b = companies
    values = {"hash_key": HK, "hash_iv": IV}
    cid = _put(prod_engine, prod_settings, a, values)
    with prod_engine.connect() as conn:
        ref = conn.execute(
            text("SELECT ref FROM integration_credential WHERE id = :i"), {"i": cid}
        ).scalar_one()
    assert ref == "default" == credentials.DEFAULT_REF
    assert _put(prod_engine, prod_settings, a, values, ref="default") == cid
    assert _load(prod_engine, prod_settings, a) == _load(
        prod_engine, prod_settings, a, ref="default"
    )
    assert _status(prod_engine, a) == _status(prod_engine, a, ref="default")

    for bad in ("", "x" * 65, "shop\na", "shop​a"):
        with pytest.raises(Problem) as exc:
            _put(prod_engine, prod_settings, a, values, ref=bad)
        assert _problem(exc) == (422, "credential_invalid")
        assert exc.value.message == "憑證識別不正確"
        assert HK not in exc.value.message and IV not in exc.value.message
    assert _put(prod_engine, prod_settings, a, values, ref="x" * 64) != cid

    # 同一個 ref 在兩家公司互不影響
    assert _status(prod_engine, b).configured is False
    other = {"hash_key": "HK_OTHER_9999", "hash_iv": "IV_OTHER"}
    b_id = _put(prod_engine, prod_settings, b, other)
    assert b_id != cid
    assert _load(prod_engine, prod_settings, a) == values
    assert _load(prod_engine, prod_settings, b) == other


def test_simulation_refuses_put(test_settings: Settings, db_engine: Engine):
    with Session(db_engine) as db:
        ctx = CommandContext(
            db=db, session_row=None, workspace=None, now=clock.utcnow(), settings=test_settings
        )
        with pytest.raises(RuntimeError):
            credentials.put(ctx, KIND, {"hash_key": HK, "hash_iv": IV})


def test_register_kind_rules():
    with pytest.raises(ValueError):
        credentials.register_kind("bad_kind", ("a",), "b", {"a": "A"})
    with pytest.raises(ValueError):
        credentials.register_kind("bad_kind", ("a", "b"), "a", {"a": "A"})


def test_ciphertext_cannot_move_across_kinds(
    prod_engine: Engine, prod_settings: Settings, companies: tuple[str, str]
):
    a, _ = companies
    first = _put(prod_engine, prod_settings, a, {"hash_key": HK, "hash_iv": IV})
    second = _put(
        prod_engine,
        prod_settings,
        a,
        {"hash_key": "HK_OTHER_KIND_1", "hash_iv": "IV_O"},
        kind=OTHER_KIND,
    )
    _copy_ciphertext(prod_engine, first, second)
    with pytest.raises(Problem) as exc:
        _load(prod_engine, prod_settings, a, kind=OTHER_KIND)
    assert _problem(exc) == (409, "credential_unreadable")
    assert exc.value.__context__ is None and exc.value.__cause__ is None
    assert _load(prod_engine, prod_settings, a) == {"hash_key": HK, "hash_iv": IV}


def test_values_trimmed_and_short_last4_hidden(
    prod_engine: Engine, prod_settings: Settings, companies: tuple[str, str]
):
    a, _ = companies
    _put(prod_engine, prod_settings, a, {"hash_key": f"  {HK}\n", "hash_iv": f"\t{IV} "})
    assert _load(prod_engine, prod_settings, a) == {"hash_key": HK, "hash_iv": IV}
    assert _status(prod_engine, a).last4 == "4567"

    # 少於 8 字的值不留末四碼（最多露出一半），但仍是「已設定」
    for value, last4 in (("ABCD", None), ("ABCDEFG", None), ("ABCDEFGH", "EFGH")):
        _put(prod_engine, prod_settings, a, {"hash_key": f" {value} ", "hash_iv": IV}, ref="s")
        status = _status(prod_engine, a, ref="s")
        assert status.configured is True and status.last4 == last4
    with prod_engine.connect() as conn:
        assert (
            conn.execute(
                text("SELECT count(*) FROM integration_credential WHERE last4 = 'ABCD'")
            ).scalar_one()
            == 0
        )


def test_concurrent_first_put_same_row(
    prod_engine: Engine, prod_settings: Settings, companies: tuple[str, str]
):
    """兩個第一次寫入同時進行：後到的等先到的提交，沿用同一列，不會撞唯一鍵。"""
    a, _ = companies
    results: dict[str, Any] = {}
    with _ctx(prod_engine, prod_settings, a) as ctx_a:
        results["a"] = credentials.put(ctx_a, KIND, {"hash_key": HK, "hash_iv": IV}, ref="race")

        def second() -> None:
            try:
                results["b"] = _put(
                    prod_engine,
                    prod_settings,
                    a,
                    {"hash_key": "HK_RACE_B_99999", "hash_iv": "IV_RACE_B"},
                    ref="race",
                )
            except Exception as exc:  # 交給主執行緒判斷
                results["error"] = exc

        thread = threading.Thread(target=second)
        thread.start()
        time.sleep(0.3)
        # 第二個寫入正在等第一個交易（唯一鍵的佔位）
        assert thread.is_alive()
    thread.join(timeout=30)
    assert "error" not in results, results.get("error")
    assert results["a"] == results["b"]
    with prod_engine.connect() as conn:
        assert (
            conn.execute(
                text("SELECT count(*) FROM integration_credential WHERE ref = 'race'")
            ).scalar_one()
            == 1
        )
    assert _load(prod_engine, prod_settings, a, ref="race")["hash_key"] == "HK_RACE_B_99999"
