"""全系統金鑰輪換與加密欄位盤點（子專案 6 Task 19，`python -m src.cli rotate-secret`）。

資料以舊金鑰 K1（測試設定的 `APP__SECRET_KEY`）透過正式的流程建立：帳號與營運人員的 TOTP、
受邀營運人員的 TOTP、加值中心金鑰（憑證保管庫）、webhook 密鑰（含輪換後的前一把）、有載具的
訂單與它的發票請求、已開立的發票，以及註銷重開的更正內容。之後以 K2 為目前的金鑰、K1 放進
`APP__SECRET_KEYS_PREVIOUS` 執行輪換，再拿掉 K1。
"""

import ast
import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlmodel import Session, select

from src import bootstrap, cli
from src.config.settings import AppConfig, Settings
from src.core import clock
from src.core.problem import Problem
from src.modules.auth import totp
from src.modules.developer import webhooks
from src.modules.developer.entity import WebhookEndpointRow
from src.modules.einvoice import jobs as einvoice_jobs
from src.modules.einvoice import voiding
from src.modules.ops import rotate
from src.modules.platform_admin import auth as platform_auth
from src.modules.platform_admin import operators as platform_operators
from src.modules.platform_admin.entity import InviteRow
from src.platform import credentials, redact, secretbox
from tests.conftest import TEST_SECRET_KEY
from tests.erp.developer.conftest import _public_dns  # noqa: F401
from tests.erp.developer.helpers import DevUser
from tests.erp.einvoice.conftest import _einvoice_hooks, _simulated_provider  # noqa: F401
from tests.erp.einvoice.helpers import EinvUser

K1 = TEST_SECRET_KEY
K2 = "rotated-secret-key-for-production-2"
K3 = "unrelated-secret-key-for-production-3"
CARRIER = "/ABC1234"
CORRECTED = "/XYZ5678"
HASH_KEY = "HK_TEST_9876543210ab"
HASH_IV = "IV_TEST_1234567890cd"
SRC = Path(__file__).resolve().parents[2] / "src"
# Fernet 權杖的開頭（版本位元組 0x80 的 base64）：任何地方出現的密文都認得出來
FERNET_PREFIX = "gAAAAA"


class RotUser(EinvUser, DevUser):
    """電子發票與開發者頁的操作都要用到。"""


@dataclass
class World:
    user: RotUser
    company: str
    totp_secret: str
    backup_codes: list[str]
    operator_id: uuid.UUID
    operator_secret: str
    invite_id: uuid.UUID
    invite_secret: str
    credential: tuple[str, str]
    endpoint_id: str
    hook_new: str
    hook_old: str
    request_id: int
    invoice_id: str
    void_id: str


def keyed(base: Settings, current: str, previous: tuple[str, ...] = ()) -> Settings:
    app = AppConfig.model_validate(
        base.app.model_dump()
        | {
            "secret_key": SecretStr(current),
            "secret_keys_previous": [SecretStr(p) for p in previous],
        }
    )
    return base.model_copy(update={"app": app})


def _rows(engine: Engine, sql: str, **params: Any) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def _exec(engine: Engine, sql: str, **params: Any) -> None:
    with engine.begin() as conn:
        conn.execute(text(sql), params)


@pytest.fixture
def base(erp_app: TestClient) -> Settings:
    return erp_app.app.state.settings  # type: ignore[attr-defined, no-any-return]


@pytest.fixture
def world(erp_app: TestClient, prod_engine: Engine, base: Settings) -> World:
    assert base.app.secret_key is not None and base.app.secret_key.get_secret_value() == K1
    u = RotUser(erp_app.app, prod_engine, "owner@example.com")
    company = u.ready_einvoice()

    # 帳號的 TOTP 與備用碼（以 K1 加密、計算）
    secret = totp.new_secret()
    codes = totp.new_backup_codes()
    _exec(
        prod_engine,
        "UPDATE account SET totp_secret_enc = :e, totp_enabled = true, "
        "backup_code_hashes = :h WHERE id = :a",
        e=totp.encrypt_secret(base, secret),
        h=[totp.hash_backup_code(base, c) for c in codes],
        a=str(u.account_id),
    )

    # 營運人員（命令列建立第一位 admin）與尚未接受、已接受的邀請
    with Session(prod_engine, expire_on_commit=False) as db:
        operator, _uri = platform_operators.create_first_admin(
            db, base, email="op@example.com", name="營運", password="correct horse battery 1"
        )
        invite_secret = totp.new_secret()
        invite = InviteRow(
            email="new@example.com",
            role=operator.role,
            token_hash="a" * 64,
            totp_secret_enc=platform_auth.encrypt_totp(base, invite_secret),
            expires_at=clock.utcnow() + timedelta(hours=72),
            invited_by=operator.id,
        )
        accepted = InviteRow(
            email="done@example.com",
            role=operator.role,
            token_hash="b" * 64,
            totp_secret_enc="",
            expires_at=clock.utcnow() + timedelta(hours=72),
            accepted_at=clock.utcnow(),
            invited_by=operator.id,
        )
        db.add(invite)
        db.add(accepted)
        db.commit()
    operator_secret = platform_auth.decrypt_totp(base, operator.totp_secret_enc)

    # 加值中心金鑰
    res = u.put_keys("test", "MERCHANT1", HASH_KEY, HASH_IV)
    assert res.status_code == 200, res.text
    [cred] = _rows(prod_engine, "SELECT kind, ref FROM integration_credential")

    # webhook：輪換一次，前一把密鑰也在
    endpoint_id, old = u.hook()
    res = u.hook_verb(endpoint_id, "rotate-secret")
    assert res.status_code == 200, res.text
    new = res.json()["reveal"]["secret"]

    # 有載具的訂單 → 發票請求 → 已開立的發票 → 註銷重開（更正載具）
    _shipment, request_id = u.sell(carrier_type="3J0002", carrier_id=CARRIER)
    u.run_jobs()
    invoice = u.invoice_of(request_id)
    assert invoice["status"] == "issued" and invoice["carrier_id_enc"]
    res = u.cancel_reissue(
        invoice["id"],
        {"reason": "載具打錯", "corrections": {"carrier_type": "3J0002", "carrier_id": CORRECTED}},
    )
    assert res.status_code == 200, res.text
    [void] = u.voids_of(invoice["id"])
    assert void["corrections"]["carrier_id_enc"]
    return World(
        user=u,
        company=company,
        totp_secret=secret,
        backup_codes=codes,
        operator_id=operator.id,
        operator_secret=operator_secret,
        invite_id=invite.id,
        invite_secret=invite_secret,
        credential=(cred["kind"], cred["ref"]),
        endpoint_id=endpoint_id,
        hook_new=new,
        hook_old=old,
        request_id=request_id,
        invoice_id=str(invoice["id"]),
        void_id=str(void["id"]),
    )


def _endpoint(db: Session, endpoint_id: str) -> WebhookEndpointRow:
    return db.exec(
        select(WebhookEndpointRow).where(WebhookEndpointRow.id == uuid.UUID(endpoint_id))
    ).one()


def read_all(engine: Engine, s: Settings, w: World) -> dict[str, Any]:
    """以各模組自己的讀取函式解開所有加密資料（解不開時拋錯）。"""
    [account] = _rows(engine, "SELECT * FROM account WHERE id = :a", a=str(w.user.account_id))
    [operator] = _rows(engine, "SELECT * FROM platform_operator WHERE id = :i", i=w.operator_id)
    [invite] = _rows(engine, "SELECT * FROM platform_invite WHERE id = :i", i=w.invite_id)
    [order] = _rows(engine, "SELECT carrier_id_enc FROM sal_order WHERE carrier_id_enc IS NOT NULL")
    [request] = _rows(
        engine, "SELECT content FROM evt_invoice_request WHERE id = :i", i=w.request_id
    )
    [invoice] = _rows(engine, "SELECT carrier_id_enc FROM einvoice WHERE id = :i", i=w.invoice_id)
    [void] = _rows(engine, "SELECT corrections FROM einvoice_void WHERE id = :i", i=w.void_id)
    with Session(engine) as db:
        kind, ref = w.credential
        cred = credentials.load(db, s, w.company, kind, ref=ref)
        endpoint = _endpoint(db, w.endpoint_id)
        hooks = webhooks.secrets_for(s, endpoint, clock.utcnow())
    carrier = secretbox.CARRIER_ID
    return {
        "account": totp.decrypt_secret(s, account["totp_secret_enc"]),
        "backup": totp.take_backup_code(s, account["backup_code_hashes"], w.backup_codes[0])
        is not None,
        "operator": platform_auth.decrypt_totp(s, operator["totp_secret_enc"]),
        "invite": platform_auth.decrypt_totp(s, invite["totp_secret_enc"]),
        "credential": {k: v.get_secret_value() for k, v in cred.items()},
        "webhook": hooks,
        "order": secretbox.decrypt_text(s, carrier, order["carrier_id_enc"]),
        "request": secretbox.decrypt_text(s, carrier, request["content"]["carrier_id_enc"]),
        "invoice": secretbox.decrypt_text(s, carrier, invoice["carrier_id_enc"]),
        "void": secretbox.decrypt_text(s, carrier, void["corrections"]["carrier_id_enc"]),
    }


def expected(w: World, *, backup: bool = True) -> dict[str, Any]:
    """`backup`：K1 算的備用碼能不能用（備用碼是 HMAC、不能重新加密；拿掉 K1 之後就不能用，
    所以 `rotate-secret` 會統計這些帳號）。"""
    return {
        "account": w.totp_secret,
        "backup": backup,
        "operator": w.operator_secret,
        "invite": w.invite_secret,
        "credential": {"hash_key": HASH_KEY, "hash_iv": HASH_IV},
        "webhook": [w.hook_new, w.hook_old],
        "order": CARRIER,
        "request": CARRIER,
        "invoice": CARRIER,
        "void": CORRECTED,
    }


def run_cli(s: Settings, capsys: pytest.CaptureFixture[str], *extra: str) -> tuple[int, str]:
    capsys.readouterr()
    code = cli.main(["rotate-secret", *extra], settings=s)
    out = capsys.readouterr()
    return code, out.out + out.err


def counts(out: str) -> dict[str, tuple[int, int, int]]:
    """命令輸出 → {欄位: (重新加密, 已是目前的金鑰, 無法解開)}。"""
    pattern = re.compile(
        r"^(\S+)：(?:需要)?重新加密 (\d+) 筆、已是目前的金鑰 (\d+) 筆、無法解開 (\d+) 筆$", re.M
    )
    return {m[1]: (int(m[2]), int(m[3]), int(m[4])) for m in pattern.finditer(out)}


def _snapshot(engine: Engine) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    for col in secretbox.registered_columns():
        out[col.label] = [
            r["v"]
            for r in _rows(
                engine,
                f'SELECT "{col.column}" AS v FROM "{col.table}" ORDER BY id',
            )
        ]
    return out


# --- 盤點 -------------------------------------------------------------------------------


def _string_constants() -> set[str]:
    found: set[str] = set()
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                found.add(node.value)
    return found


def test_all_encrypted_columns_registered(prod_engine: Engine) -> None:
    """資料庫中名稱以 `_enc` 結尾或名為 `ciphertext` 的欄位都已登記；bytea 欄位不是已登記
    就是有 `[secret]`／`[not secret]` 標記；程式裡出現的 `*_enc` 名稱都是登記的欄位或 JSON 鍵；
    沒有身分證字號類的欄位。"""
    bootstrap.load()
    registered = secretbox.registered_columns()
    plain = {(c.table, c.column) for c in registered if c.json_key is None}
    catalog = _rows(
        prod_engine,
        "SELECT c.table_name, c.column_name, c.data_type, "
        "col_description(CAST(quote_ident(c.table_name) AS regclass), c.ordinal_position) "
        "AS comment FROM information_schema.columns c JOIN information_schema.tables t "
        "ON t.table_schema = c.table_schema AND t.table_name = c.table_name "
        "WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE'",
    )
    encrypted = {
        (r["table_name"], r["column_name"])
        for r in catalog
        if r["column_name"].endswith("_enc") or r["column_name"] == "ciphertext"
    }
    assert encrypted, "找不到任何加密欄位，查詢條件可能錯了"
    assert sorted(encrypted - plain) == []
    unclassified = sorted(
        f"{r['table_name']}.{r['column_name']}"
        for r in catalog
        if r["data_type"] == "bytea"
        and (r["table_name"], r["column_name"]) not in plain
        and not (r["comment"] or "").startswith(("[secret]", "[not secret]"))
    )
    assert unclassified == []
    national = sorted(
        f"{r['table_name']}.{r['column_name']}"
        for r in catalog
        if r["column_name"] in ("national_id", "id_number", "id_no")
    )
    assert national == []
    # 每個登記都對得上資料庫（表、欄位、主鍵、JSONB、版本欄位）
    with prod_engine.connect() as conn:
        for col in registered:
            rotate._check_registered(conn, col)
    # 程式裡的 `*_enc` 名稱（欄位或 JSON 鍵）都已登記
    names = {c.column for c in registered} | {c.json_key for c in registered if c.json_key}
    enc_names = {s for s in _string_constants() if re.fullmatch(r"[a-z][a-z0-9_]*_enc", s)}
    assert sorted(enc_names - names) == []


def _ciphertext_locations(engine: Engine) -> set[tuple[str, str, str | None]]:
    """所有 text 與 JSONB 欄位裡實際出現 Fernet 密文的位置（表, 欄位, JSON 的第一層鍵）。"""
    columns = _rows(
        engine,
        "SELECT c.table_name, c.column_name, c.data_type FROM information_schema.columns c "
        "JOIN information_schema.tables t ON t.table_schema = c.table_schema "
        "AND t.table_name = c.table_name WHERE c.table_schema = 'public' "
        "AND t.table_type = 'BASE TABLE' AND c.data_type IN ('text', 'character varying', 'jsonb')",
    )
    found: set[tuple[str, str, str | None]] = set()

    def walk(value: Any) -> bool:
        if isinstance(value, str):
            return value.startswith(FERNET_PREFIX)
        if isinstance(value, dict):
            return any(walk(v) for v in value.values())
        if isinstance(value, list):
            return any(walk(v) for v in value)
        return False

    for c in columns:
        table, column = c["table_name"], c["column_name"]
        if c["data_type"] != "jsonb":
            hit = _rows(
                engine,
                f'SELECT 1 FROM "{table}" WHERE "{column}" LIKE :p LIMIT 1',
                p=FERNET_PREFIX + "%",
            )
            if hit:
                found.add((table, column, None))
            continue
        for r in _rows(
            engine, f'SELECT "{column}" AS v FROM "{table}" WHERE "{column}" IS NOT NULL'
        ):
            value = r["v"]
            if isinstance(value, dict):
                for key, inner in value.items():
                    if walk(inner):
                        found.add((table, column, key))
            elif walk(value):
                found.add((table, column, None))
    return found


# --- 端對端 ------------------------------------------------------------------------------


def test_rotate_end_to_end(
    world: World, prod_engine: Engine, base: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    w = world
    want = expected(w)
    assert read_all(prod_engine, base, w) == want

    # 資料庫裡實際出現的每一個密文都在登記的位置（含 JSONB 的鍵）
    registered = {(c.table, c.column, c.json_key) for c in secretbox.registered_columns()}
    locations = _ciphertext_locations(prod_engine)
    assert ("evt_invoice_request", "content", "carrier_id_enc") in locations
    assert ("einvoice_void", "corrections", "carrier_id_enc") in locations
    assert sorted(locations - registered, key=str) == []

    both = keyed(base, K2, (K1,))
    only_new = keyed(base, K2)
    # 換上 K2、K1 放進舊金鑰：所有讀取照常；只有 K2 時解不開
    assert read_all(prod_engine, both, w) == want
    with pytest.raises((RuntimeError, Problem)):
        read_all(prod_engine, only_new, w)

    code, out = run_cli(both, capsys)
    assert code == 0, out
    got = counts(out)
    assert "可以移除舊金鑰" in out
    assert got["account.totp_secret_enc"] == (1, 1, 0)
    assert got["platform_operator.totp_secret_enc"] == (1, 1, 0)
    assert got["platform_invite.totp_secret_enc"] == (1, 1, 0)  # 已接受的空字串略過
    assert got["integration_credential.ciphertext"] == (1, 1, 0)
    assert got["webhook_endpoint.secret_enc"] == (1, 1, 0)
    assert got["webhook_endpoint.previous_secret_enc"] == (1, 1, 0)
    assert got["sal_order.carrier_id_enc"] == (1, 1, 0)
    assert got["evt_invoice_request.content->carrier_id_enc"][0] >= 1
    assert got["einvoice.carrier_id_enc"][0] >= 1
    assert got["einvoice_void.corrections->carrier_id_enc"] == (1, 1, 0)

    # 移除 K1 之後所有讀取照常（備用碼除外，見 `expected`）
    assert read_all(prod_engine, only_new, w) == expected(w, backup=False)

    # 可重複執行：第二次全部已是目前的金鑰
    code, out = run_cli(only_new, capsys)
    assert code == 0, out
    assert all(r == 0 and u == 0 for r, _c, u in counts(out).values())

    # 子專案 5 的綁定檢查照常：把密文搬到另一個端點就解不開
    other_id, _ = w.user.hook("https://hooks.example.com/other")
    _exec(
        prod_engine,
        "UPDATE webhook_endpoint SET secret_enc = (SELECT secret_enc FROM webhook_endpoint "
        "WHERE id = :src) WHERE id = :dst",
        src=w.endpoint_id,
        dst=other_id,
    )
    with Session(prod_engine) as db:
        other = _endpoint(db, other_id)
        with pytest.raises(secretbox.BindingMismatch):
            webhooks.secrets_for(only_new, other, clock.utcnow())
    # 搬過去的密文不動、計入無法解開，結束碼 1
    code, out = run_cli(only_new, capsys)
    assert code == 1
    assert counts(out)["webhook_endpoint.secret_enc"] == (0, 1, 1)


def test_rotate_resumes_after_interruption(
    world: World,
    prod_engine: Engine,
    base: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """中途中斷（第 3 列重新加密時失敗）：已提交的列是新金鑰、其餘仍是舊金鑰，新舊金鑰都設定
    時全部照常讀取；再執行一次完成，拿掉舊金鑰後也照常。"""
    w = world
    both = keyed(base, K2, (K1,))
    real = secretbox.rotate_text
    calls = {"n": 0}

    def flaky(s: Settings, purpose: bytes, token: str) -> str:
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("模擬中斷")
        return real(s, purpose, token)

    monkeypatch.setattr(secretbox, "rotate_text", flaky)
    with pytest.raises(RuntimeError, match="模擬中斷"):
        rotate.run(prod_engine, both, batch=1)
    monkeypatch.setattr(secretbox, "rotate_text", real)
    assert read_all(prod_engine, both, w) == expected(w)
    result = rotate.run(prod_engine, both, batch=1)
    assert result.unreadable == 0
    assert sum(c.current for c in result.columns) >= 2
    assert read_all(prod_engine, keyed(base, K2), w) == expected(w, backup=False)


def test_rotate_bypass_only_carrier_key(world: World, prod_engine: Engine) -> None:
    """`erpcrm.rotate_secret` 只放行載具密文那一個值；沒有旗標時連載具密文也不能改。"""
    w = world
    new_value = "gAAAAA-replaced"

    def attempt(sql: str, flag: bool, **params: Any) -> bool:
        try:
            with prod_engine.begin() as conn:
                if flag:
                    conn.execute(text(rotate.ROTATE_FLAG))
                conn.execute(text(sql), params)
                raise _Rollback
        except _Rollback:
            return True
        except DBAPIError as exc:
            # trigger 以 insufficient_privilege 拒絕
            assert getattr(exc.orig, "sqlstate", None) == "42501", exc
            return False

    request_carrier = (
        "UPDATE evt_invoice_request SET content = jsonb_set(content, '{carrier_id_enc}', "
        "to_jsonb(CAST(:v AS text))) WHERE id = :i"
    )
    request_name = (
        "UPDATE evt_invoice_request SET content = jsonb_set(content, '{buyer_name}', "
        "to_jsonb(CAST(:v AS text))) WHERE id = :i"
    )
    request_both = (
        "UPDATE evt_invoice_request SET status = 'withdrawn', content = jsonb_set(content, "
        "'{carrier_id_enc}', to_jsonb(CAST(:v AS text))) WHERE id = :i"
    )
    rid = w.request_id
    assert attempt(request_carrier, True, v=new_value, i=rid)
    # 只接受 Fernet 密文，不接受任意字串
    assert not attempt(request_carrier, True, v="plain-carrier", i=rid)
    assert not attempt(request_name, True, v="別人", i=rid)
    assert not attempt(request_both, True, v=new_value, i=rid)
    assert not attempt(request_carrier, False, v=new_value, i=rid)
    # 不能把載具清掉
    assert not attempt(
        "UPDATE evt_invoice_request SET content = content - 'carrier_id_enc' WHERE id = :i",
        True,
        i=rid,
    )

    iid = w.invoice_id
    invoice_carrier = "UPDATE einvoice SET carrier_id_enc = :v WHERE id = :i"
    assert attempt(invoice_carrier, True, v=new_value, i=iid)
    assert not attempt(invoice_carrier, True, v="plain-carrier", i=iid)
    assert not attempt(invoice_carrier, False, v=new_value, i=iid)
    assert not attempt("UPDATE einvoice SET buyer_name = :v WHERE id = :i", True, v="別人", i=iid)
    assert not attempt(
        "UPDATE einvoice SET carrier_id_enc = :v, buyer_email = 'x@example.com' WHERE id = :i",
        True,
        v=new_value,
        i=iid,
    )
    assert not attempt("UPDATE einvoice SET carrier_id_enc = NULL WHERE id = :i", True, i=iid)

    vid = w.void_id
    void_carrier = (
        "UPDATE einvoice_void SET corrections = jsonb_set(corrections, '{carrier_id_enc}', "
        "to_jsonb(CAST(:v AS text))) WHERE id = :i"
    )
    assert attempt(void_carrier, True, v=new_value, i=vid)
    assert not attempt(void_carrier, True, v="plain-carrier", i=vid)
    assert not attempt(void_carrier, False, v=new_value, i=vid)
    assert not attempt(
        "UPDATE einvoice_void SET corrections = jsonb_set(corrections, '{carrier_type}', "
        "to_jsonb(CAST('3J0001' AS text))) WHERE id = :i",
        True,
        i=vid,
    )
    assert not attempt("UPDATE einvoice_void SET reason = '別的原因' WHERE id = :i", True, i=vid)


class _Rollback(Exception):
    pass


def test_backup_codes_report(
    world: World, prod_engine: Engine, base: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    """K1 計算的備用碼在 K2＋舊金鑰 K1 下可用；輸出統計仍以舊金鑰驗證的帳號，且不含任何金鑰或
    明文。"""
    w = world
    both = keyed(base, K2, (K1,))
    [account] = _rows(
        prod_engine,
        "SELECT backup_code_hashes FROM account WHERE id = :a",
        a=str(w.user.account_id),
    )
    hashes = account["backup_code_hashes"]
    assert totp.take_backup_code(both, hashes, w.backup_codes[1]) is not None
    assert totp.take_backup_code(keyed(base, K2), hashes, w.backup_codes[1]) is None
    # 新產生的備用碼以目前的金鑰計算
    assert totp.hash_backup_code(both, "abcde-fghjk") != totp.hash_backup_code(base, "abcde-fghjk")

    code, out = run_cli(both, capsys)
    assert code == 0, out
    assert (
        "1 個帳號的備用碼仍以舊金鑰驗證；移除 APP__SECRET_KEYS_PREVIOUS 之前，"
        "請通知他們重新產生備用碼"
    ) in out
    secrets = [
        K1,
        K2,
        w.totp_secret,
        w.operator_secret,
        w.invite_secret,
        w.hook_new,
        w.hook_old,
        HASH_KEY,
        HASH_IV,
        CARRIER,
        CORRECTED,
        *w.backup_codes,
        *hashes,
    ]
    assert [s for s in secrets if s in out] == []
    assert FERNET_PREFIX not in out

    # 以目前的金鑰重新產生（記下目前金鑰的指紋）之後不再計入；指紋不是金鑰本身
    fingerprint = secretbox.key_id(both)
    assert fingerprint != secretbox.key_id(base) and K2 not in fingerprint
    _exec(
        prod_engine,
        "UPDATE account SET backup_codes_key_id = :k WHERE id = :a",
        k=fingerprint,
        a=str(w.user.account_id),
    )
    code, out = run_cli(both, capsys)
    assert "0 個帳號的備用碼仍以舊金鑰驗證" in out


def test_dry_run_changes_nothing(
    world: World, prod_engine: Engine, base: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    both = keyed(base, K2, (K1,))
    before = _snapshot(prod_engine)
    code, out = run_cli(both, capsys, "--dry-run")
    assert code == 0, out
    assert "試算" in out
    assert counts(out)["account.totp_secret_enc"] == (1, 0, 0)
    assert _snapshot(prod_engine) == before
    assert "試算：還有" in out
    # 試算之後只有 K2 仍然解不開
    with pytest.raises((RuntimeError, Problem)):
        read_all(prod_engine, keyed(base, K2), world)


def test_unknown_key_rows_untouched(
    world: World, prod_engine: Engine, base: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    """以不在設定裡的金鑰加密的列：不動、計入無法解開、結束碼 1。"""
    foreign = totp.encrypt_secret(keyed(base, K3), totp.new_secret())
    _exec(
        prod_engine,
        "UPDATE account SET totp_secret_enc = :e WHERE id = :a",
        e=foreign,
        a=str(world.user.account_id),
    )
    code, out = run_cli(keyed(base, K2, (K1,)), capsys)
    assert code == 1
    assert counts(out)["account.totp_secret_enc"] == (0, 0, 1)
    assert "無法解開" in out and "不要移除 APP__SECRET_KEYS_PREVIOUS" in out
    [row] = _rows(
        prod_engine,
        "SELECT totp_secret_enc FROM account WHERE id = :a",
        a=str(world.user.account_id),
    )
    assert row["totp_secret_enc"] == foreign


def test_superseded_einvoice_job_skips_provider(
    world: World, prod_engine: Engine, base: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """舊世代的電子發票工作先比對世代、不取得加值中心：金鑰有問題時也不會一直重試（SP4 轉交
    事項）。"""

    def broken(*_args: Any) -> Any:
        raise AssertionError("不應取得加值中心")

    monkeypatch.setattr(einvoice_jobs, "_provider", broken)
    invoice = world.user.invoice(world.invoice_id)
    [void] = world.user.voids_of(world.invoice_id)

    def jctx(payload: dict[str, Any], kind: str = "einvoice.issue") -> Any:
        return SimpleNamespace(
            engine=prod_engine,
            settings=base,
            job=SimpleNamespace(
                payload={"company_id": world.company, **payload}, attempts=1, kind=kind
            ),
        )

    stale = int(invoice["send_generation"]) + 7
    einvoice_jobs.issue_job(jctx({"invoice_id": world.invoice_id, "generation": stale}))
    stale_void = int(void["send_generation"]) + 7
    einvoice_jobs.void_job(
        jctx({"void_id": str(void["id"]), "generation": stale_void}, voiding.CANCEL_KIND)
    )


# --- 設定 --------------------------------------------------------------------------------


def test_previous_keys_settings_rules(prod_settings: Settings) -> None:
    """舊金鑰的設定錯誤不印出任何值；遮蔽日誌時舊金鑰也遮。"""
    short = "short-previous-key"
    base = prod_settings.app.model_dump()
    with pytest.raises(ValidationError) as exc:
        AppConfig.model_validate(base | {"secret_keys_previous": [SecretStr(short)]})
    assert "第 1 把長度不足" in str(exc.value) and short not in str(exc.value)
    with pytest.raises(ValidationError) as exc:
        AppConfig.model_validate(base | {"secret_keys_previous": [SecretStr(K1)]})
    assert "相同" in str(exc.value) and K1 not in str(exc.value)

    s = keyed(prod_settings, K2, (K1,))
    assert secretbox.keys(s) == [K2.encode(), K1.encode()]
    assert redact.redact(f"boom {K1} {K2}", redact.settings_secrets(s)) == "boom *** ***"


def test_rotate_command_is_cli_only(erp_app: TestClient) -> None:
    """沒有任何 HTTP 路由呼叫輪換。"""
    names = {
        getattr(getattr(route, "endpoint", None), "__module__", "")
        for route in erp_app.app.routes  # type: ignore[attr-defined]
    }
    assert not any(name.startswith("src.modules.ops.rotate") for name in names)
    assert "rotate" not in {n.split(".")[-1] for n in names if n.startswith("src.modules.ops")}


# --- 修正回合 1 -----------------------------------------------------------------------


def _inject_old(engine: Engine, base: Settings, account_id: Any) -> None:
    """模擬輪換期間應用程式寫入舊金鑰的密文（例如把還沒輪換的載具複製到已經做完的表）。"""
    _exec(
        engine,
        "UPDATE account SET totp_secret_enc = :e WHERE id = :a",
        e=totp.encrypt_secret(base, totp.new_secret()),
        a=str(account_id),
    )


def _inject_during(
    monkeypatch: pytest.MonkeyPatch, engine: Engine, base: Settings, account_id: Any, times: int
) -> dict[str, int]:
    """處理 webhook 欄位（在 account 之後）的寫入輪時，往已經做完的 account 寫入舊密文。"""
    real = rotate._scan_column
    done = {"n": 0}

    def scan(eng: Engine, s: Settings, col: Any, pk: Any, *, write: bool, batch: int) -> Any:
        if write and col.label == "webhook_endpoint.secret_enc" and done["n"] < times:
            done["n"] += 1
            _inject_old(engine, base, account_id)
        return real(eng, s, col, pk, write=write, batch=batch)

    monkeypatch.setattr(rotate, "_scan_column", scan)
    return done


def test_copy_during_run_rotated_by_next_pass(
    world: World,
    prod_engine: Engine,
    base: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """輪換期間寫進已做完的表的舊密文：檢查時發現、再做一輪，最後可以移除舊金鑰（I-1）。"""
    done = _inject_during(monkeypatch, prod_engine, base, world.user.account_id, times=1)
    code, out = run_cli(keyed(base, K2, (K1,)), capsys)
    assert done["n"] == 1
    assert code == 0, out
    assert counts(out)["account.totp_secret_enc"] == (2, 1, 0)
    assert out.strip().splitlines()[-1].startswith("可以移除舊金鑰")
    [row] = _rows(
        prod_engine,
        "SELECT totp_secret_enc FROM account WHERE id = :a",
        a=str(world.user.account_id),
    )
    totp.decrypt_secret(keyed(base, K2), row["totp_secret_enc"])


def test_residue_after_max_passes_exit_2(
    world: World,
    prod_engine: Engine,
    base: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """每一輪都有新寫入的舊密文：做滿 `MAX_PASSES` 輪仍有剩，最後一行請再執行一次，結束碼 2。"""
    done = _inject_during(monkeypatch, prod_engine, base, world.user.account_id, times=99)
    code, out = run_cli(keyed(base, K2, (K1,)), capsys)
    assert done["n"] == rotate.MAX_PASSES
    assert code == 2, out
    assert out.strip().splitlines()[-1] == "還有 1 筆用舊金鑰，請再執行一次"
    assert "可以移除舊金鑰" not in out


class _Deadlock(Exception):
    sqlstate = "40P01"


def test_batch_retried_on_deadlock(
    world: World, prod_engine: Engine, base: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """死結（或序列化失敗）時重做那一批，不中斷整個輪換；其他資料庫錯誤照常拋出（m-3）。"""
    real = rotate._batch
    calls = {"n": 0}

    def flaky(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise OperationalError("SELECT", {}, _Deadlock())
        return real(*args, **kwargs)

    monkeypatch.setattr(rotate, "_batch", flaky)
    result = rotate.run(prod_engine, keyed(base, K2, (K1,)))
    assert calls["n"] > 1
    assert result.remaining == 0 and result.unreadable == 0
    assert result.columns[0].rotated >= 1

    def always(*_args: Any, **_kwargs: Any) -> Any:
        raise OperationalError("SELECT", {}, _Deadlock())

    monkeypatch.setattr(rotate, "_batch", always)
    with pytest.raises(OperationalError):
        rotate.run(prod_engine, keyed(base, K2, (K1,)))


def test_rotate_flag_ends_with_transaction(
    world: World, prod_engine: Engine, base: Settings
) -> None:
    """旗標以 `SET LOCAL` 設定，隨交易結束：輪換之後同一個連線池的連線不帶旗標，改載具密文照樣被
    拒絕（m-6）。"""
    rotate.run(prod_engine, keyed(base, K2, (K1,)))
    new_value = totp.encrypt_secret(base, "x")  # 任何 Fernet 密文
    for _ in range(prod_engine.pool.size() + 1):
        with prod_engine.connect() as conn:
            flag = conn.execute(
                text("SELECT current_setting('erpcrm.rotate_secret', true)")
            ).scalar()
            assert flag in (None, "")
            with pytest.raises(DBAPIError) as exc:
                conn.execute(
                    text(
                        "UPDATE evt_invoice_request SET content = jsonb_set(content, "
                        "'{carrier_id_enc}', to_jsonb(CAST(:v AS text))) WHERE id = :i"
                    ),
                    {"v": new_value, "i": world.request_id},
                )
            assert getattr(exc.value.orig, "sqlstate", None) == "42501"
            conn.rollback()


def test_run_refuses_unregistered_column(
    world: World, prod_engine: Engine, base: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """執行時自己確認登記完整：資料庫裡有加密欄位沒有登記就拒絕執行，訊息只有表與欄位（m-2）。"""
    trimmed = {k: v for k, v in secretbox._COLUMNS.items() if k[0] != "account"}
    monkeypatch.setattr(secretbox, "_COLUMNS", trimmed)
    with pytest.raises(rotate.RotateError, match="account.totp_secret_enc"):
        rotate.run(prod_engine, keyed(base, K2, (K1,)))


def test_backup_fingerprint_stamped_without_previous_keys(
    world: World, prod_engine: Engine, base: Settings
) -> None:
    """指紋是 NULL 的備用碼（指紋欄位加入前產生）：沒有設定舊金鑰時只可能以目前的金鑰驗證，
    `rotate-secret` 補上目前的指紋；之後換金鑰就算得出來。"""
    account = str(world.user.account_id)
    assert rotate.stale_backup_accounts(prod_engine, base) == 1
    result = rotate.run(prod_engine, base)
    assert result.stale_backup_accounts == 0 and result.rotated == 0
    [row] = _rows(prod_engine, "SELECT backup_codes_key_id FROM account WHERE id = :a", a=account)
    assert row["backup_codes_key_id"] == secretbox.key_id(base)
    assert rotate.stale_backup_accounts(prod_engine, keyed(base, K2, (K1,))) == 1


def _calls(tree: ast.AST, names: set[str]) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in names
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "secretbox"
        for node in ast.walk(tree)
    )


def test_encrypting_packages_register_columns() -> None:
    """呼叫 `secretbox.encrypt_text`／`encrypt_bound` 的模組，所在的套件（同一個目錄）一定有
    `secretbox.register_column`：新的加密寫入不會漏登記輪換（m-4）。"""
    encrypting: set[Path] = set()
    registering: set[Path] = set()
    for path in SRC.rglob("*.py"):
        if path.name == "secretbox.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if _calls(tree, {"encrypt_text", "encrypt_bound"}):
            encrypting.add(path)
        if _calls(tree, {"register_column"}):
            registering.add(path)
    assert encrypting, "找不到任何加密的呼叫，檢查條件可能錯了"
    packages = {p.parent for p in registering}
    missing = sorted(str(p.relative_to(SRC)) for p in encrypting if p.parent not in packages)
    assert missing == []


@pytest.fixture(autouse=True)
def _loaded() -> Iterator[None]:
    bootstrap.load()
    yield
