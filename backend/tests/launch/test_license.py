"""自架版授權檔（子專案 6 Task 15）：簽發與驗證、頁尾、統一編號綁定、試用、到期時間軸、
時鐘倒退、唯讀時的電子發票工作、測試公鑰只在開發用映像、授權的限制。

金鑰都是測試當下產生的臨時金鑰對（不是任何真實的私鑰）；公鑰以開發用映像的環境變數
`LICENSE_TEST_PUBLIC_KEYS` 注入（標記檔換成暫存目錄裡的檔案）。
"""

import base64
import json
import os
import runpy
import stat
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.core import clock
from src.modules.billing import plans
from src.modules.einvoice import jobs as einvoice_jobs
from src.modules.license import keys, state
from src.modules.license.payload import LicenseError, b64encode, parse, verify
from src.platform import commands, limits, permissions, pipeline, registry
from src.platform.context import CommandContext
from tests.erp.helpers import BOMS, ITEMS, add_member
from tests.launch.helpers import LaunchUser, seed_plans
from tests.prod_helpers import CLOUD_MAIL, COMPANY, SITE, TAX_IDS, error

REPO = Path(__file__).resolve().parents[3]
ISSUE = runpy.run_path(str(REPO / "scripts" / "license" / "issue_license.py"))
GEN = runpy.run_path(str(REPO / "scripts" / "license" / "gen_keypair.py"))

LICENSE = "/api/v1/license"
UPLOAD = f"{LICENSE}/upload"
LIMITS = "/api/v1/limits"
KEY_ID = "test-k1"
TAX_ID = "12345675"
EXPIRES = date(2027, 12, 31)
# 台北中午：日期不會因時區落到前後一天
NOON = (4, 0)
EXPIRED_MESSAGE = limits.READ_ONLY_MESSAGES["license_expired"]


def at(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, *NOON, tzinfo=UTC)


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now


@dataclass
class Env:
    key: Ed25519PrivateKey
    fake: FakeClock
    make_app: Callable[[], TestClient]
    engine: Engine

    def license(self, **overrides: Any) -> str:
        fields: dict[str, Any] = {
            "key_id": KEY_ID,
            "licensee_name": "好客商行",
            "tax_id": TAX_ID,
            "plan": "標準方案",
            "seats": 5,
            "modules": sorted(registry.PRODUCTION_MODULES),
            "expires": EXPIRES,
        } | overrides
        return ISSUE["issue"](self.key, **fields)

    def owner(self, app: TestClient) -> LaunchUser:
        user = LaunchUser(app.app, self.engine, "owner@example.com")
        user.ready(tax_id=TAX_ID)
        return user

    def move(self, user: LaunchUser, now: datetime) -> None:
        """把時鐘撥到 `now`，重新登入（工作階段可能已過期）。"""
        self.fake.now = now
        user.login()

    def row(self) -> dict[str, Any]:
        with self.engine.connect() as conn:
            found = (
                conn.execute(text("SELECT * FROM license_state WHERE id = 1")).mappings().first()
            )
        return dict(found) if found is not None else {}


def _public_b64(key: Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode("ascii")


@pytest.fixture
def lic(
    make_prod_client: Callable[..., TestClient],
    prod_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Iterator[Env]:
    """自架版：臨時金鑰對（開發用映像的測試公鑰）、可撥動的時鐘、真正的授權來源與說明。"""
    key = Ed25519PrivateKey.generate()
    marker = tmp_path / ".dev-image"
    marker.touch()
    empty = tmp_path / "public_keys"
    empty.mkdir()
    monkeypatch.setattr(keys, "DEV_IMAGE_MARKER", marker)
    monkeypatch.setattr(keys, "PUBLIC_KEYS_DIR", empty)
    monkeypatch.setenv(keys.TEST_KEYS_ENV, f"{KEY_ID}:{_public_b64(key)}")
    fake = FakeClock(at(date(2027, 6, 1)))
    monkeypatch.setattr(clock, "utcnow", lambda: fake.now)
    # 上市測試的 conftest 換成了測試來源；這裡換回授權的來源與說明（測試後由 conftest 還原）
    limits.register_source("self_hosted", state.limits_for)
    limits.register_describer("self_hosted", state.describe)
    yield Env(key, fake, make_prod_client, prod_engine)


def _items(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("SELECT count(*) FROM inv_item")).scalar_one())


def _status(user: LaunchUser) -> dict[str, Any]:
    res = user.get(LICENSE)
    assert res.status_code == 200, res.text
    return res.json()


# --- 簽發與驗證 ------------------------------------------------------------------------


def test_issue_and_verify_roundtrip(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # 金鑰對工具：私鑰檔權限 600，印出公鑰與提醒，不印私鑰
    assert GEN["main"](["--key-id", KEY_ID, "--out-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    private_path, public_path = tmp_path / f"{KEY_ID}.key", tmp_path / f"{KEY_ID}.pub"
    assert stat.S_IMODE(os.stat(private_path).st_mode) == 0o600
    public_b64 = public_path.read_text(encoding="ascii").strip()
    assert public_b64 in out and "私鑰只放在離線環境" in out
    assert "PRIVATE KEY" not in out
    # 已有同名檔案時不覆寫
    assert GEN["main"](["--key-id", KEY_ID, "--out-dir", str(tmp_path)]) == 1

    key = ISSUE["load_private_key"](private_path)
    text_ = ISSUE["issue"](
        key,
        key_id=KEY_ID,
        licensee_name="好客商行",
        tax_id=TAX_ID,
        plan="標準方案",
        seats=3,
        modules=["inventory", "sales"],
        expires=EXPIRES,
        record_limit=1000,
    )
    # 公鑰檔目錄（映像內嵌的公鑰）驗證
    original = keys.PUBLIC_KEYS_DIR
    keys.PUBLIC_KEYS_DIR = tmp_path
    try:
        found = keys.load_keys(None)  # type: ignore[arg-type]
    finally:
        keys.PUBLIC_KEYS_DIR = original
    assert set(found) == {KEY_ID}
    payload = verify(text_, found)
    assert payload == parse(text_)[0]
    assert (payload.licensee_name, payload.licensee_tax_id, payload.plan) == (
        "好客商行",
        TAX_ID,
        "標準方案",
    )
    assert (payload.seats, payload.record_limit, payload.api_keys) == (3, 1000, None)
    assert payload.modules == ("inventory", "sales")
    assert payload.expires_at == payload.updates_until == EXPIRES
    assert payload.key_id == KEY_ID

    # 簽章改一個位元 → signature
    body, signature = text_.split(".")
    raw_sig = bytearray(base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4)))
    raw_sig[0] ^= 1
    with pytest.raises(LicenseError) as exc:
        verify(f"{body}.{b64encode(bytes(raw_sig))}", found)
    assert exc.value.code == "signature"
    # 內容改一個位元（人數 3 → 2，JSON 仍合法）→ signature
    raw_body = bytearray(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    at_seats = raw_body.index(b'"seats": 3') + len(b'"seats": ')
    raw_body[at_seats] ^= 1
    assert json.loads(bytes(raw_body))["seats"] == 2
    with pytest.raises(LicenseError) as exc:
        verify(f"{b64encode(bytes(raw_body))}.{signature}", found)
    assert exc.value.code == "signature"
    # 不認得的金鑰代號 → key_unknown
    with pytest.raises(LicenseError) as exc:
        verify(text_, {"other": found[KEY_ID]})
    assert exc.value.code == "key_unknown"
    # 格式錯 → format
    for bad in ("", "abc", "a.b.c", f"{body}.", "!!.??", "x" * 20_000):
        with pytest.raises(LicenseError) as exc:
            verify(bad, found)
        assert exc.value.code == "format"

    # 命令列：私鑰路徑由環境變數提供，授權文字輸出到標準輸出
    os.environ[ISSUE["PRIVATE_KEY_ENV"]] = str(private_path)
    try:
        code = ISSUE["main"](
            [
                "--key-id",
                KEY_ID,
                "--licensee-name",
                "好客商行",
                "--tax-id",
                TAX_ID,
                "--plan",
                "標準方案",
                "--seats",
                "5",
                "--modules",
                "inventory,sales",
                "--expires",
                "2027-12-31",
            ]
        )
    finally:
        del os.environ[ISSUE["PRIVATE_KEY_ENV"]]
    assert code == 0
    printed = capsys.readouterr().out.strip()
    assert verify(printed, found).updates_until == EXPIRES


# --- 上傳與頁尾 ------------------------------------------------------------------------


def test_license_footer(lic: Env) -> None:
    app = lic.make_app()
    owner = lic.owner(app)
    text_ = lic.license()
    res = owner.post(UPLOAD, {"text": text_})
    assert res.status_code == 200, res.text
    body = _status(owner)
    assert body["footer"] == "授權給：好客商行（統一編號 12345675），標準方案，有效至 2027-12-31"
    assert body["state"] == "valid"
    assert (body["licensee_name"], body["licensee_tax_id"], body["plan"]) == (
        "好客商行",
        TAX_ID,
        "標準方案",
    )
    assert (body["expires_at"], body["updates_until"]) == ("2027-12-31", "2027-12-31")
    assert body["clock_skew"] is False
    # 任何成員都能看
    member = LaunchUser(app.app, lic.engine, "sales@example.com")
    add_member(lic.engine, member, owner.company_id or "", "sales")
    assert _status(member)["footer"] == body["footer"]
    # 只有老闆能上傳
    assert error(member.post(UPLOAD, {"text": text_})) == (403, "permission_denied")

    # 稽核只記授權編號與到期日，不記授權內容
    license_id = parse(text_)[0].license_id
    with lic.engine.connect() as conn:
        rows = conn.execute(
            text("SELECT target_kind, target_id, changes FROM audit_log WHERE event = :e"),
            {"e": state.UPLOAD},
        ).all()
    assert len(rows) == 1
    assert (rows[0].target_kind, rows[0].target_id) == ("license", license_id)
    assert rows[0].changes == {
        "license_id": {"from": None, "to": license_id},
        "expires_at": {"from": None, "to": "2027-12-31"},
    }
    assert text_ not in json.dumps(rows[0].changes)

    # /api/v1/limits 的說明來自授權（R-42）
    described = owner.get(LIMITS).json()
    assert described["plan_name"] == "標準方案"
    assert described["write_allowed"] is True


def test_license_permission_and_command() -> None:
    owners = {r for r, perms in permissions.ROLE_PERMISSIONS.items() if "license:manage" in perms}
    assert owners == {"owner"}
    assert "系統授權與診斷包" in permissions.ROLE_HINTS["owner"]
    assert all("系統授權" not in h for r, h in permissions.ROLE_HINTS.items() if r != "owner")
    upload = commands.get(state.UPLOAD)
    assert upload.allowed_when_read_only and upload.label == "上傳授權"
    assert (upload.permission, upload.kind) == ("license:manage", "update")
    assert limits.required_read_only(state.UPLOAD)


def test_license_route_only_self_hosted(make_prod_client: Callable[..., TestClient]) -> None:
    cloud = make_prod_client(deployment="cloud", mail=CLOUD_MAIL, public_url=SITE)
    assert cloud.get(LICENSE).status_code == 404


def test_tax_id_mismatch_rejected(lic: Env) -> None:
    owner = lic.owner(lic.make_app())
    res = owner.post(UPLOAD, {"text": lic.license(tax_id=TAX_IDS[1])})
    assert error(res) == (422, "license_tax_id_mismatch")
    assert res.json()["error"]["message"] == (
        f"這份授權是給統一編號 {TAX_IDS[1]} 的公司，與本系統的公司不同"
    )
    # 驗證失敗：detail.code 說明原因
    res = owner.post(UPLOAD, {"text": "not-a-license"})
    assert error(res) == (422, "license_invalid")
    assert res.json()["error"]["detail"] == {"code": "format"}
    other = Ed25519PrivateKey.generate()
    forged = ISSUE["issue"](
        other,
        key_id=KEY_ID,
        licensee_name="好客商行",
        tax_id=TAX_ID,
        plan="標準方案",
        seats=5,
        modules=["inventory"],
        expires=EXPIRES,
    )
    res = owner.post(UPLOAD, {"text": forged})
    assert error(res) == (422, "license_invalid")
    assert res.json()["error"]["detail"] == {"code": "signature"}
    assert lic.row().get("license_text") is None
    # 資料庫裡的授權後來和公司的統一編號不符（例如直接改了資料）→ invalid、唯讀
    with lic.engine.begin() as conn:
        conn.execute(
            text("UPDATE license_state SET license_text = :t WHERE id = 1"),
            {"t": lic.license(tax_id=TAX_IDS[1])},
        )
    body = _status(owner)
    assert (body["state"], body["footer"]) == ("invalid", None)
    assert error(owner.post(ITEMS, {"name": "商品"})) == (403, "read_only")


# --- 試用與到期 ------------------------------------------------------------------------


def test_trial_then_missing_read_only(lic: Env) -> None:
    t0 = lic.fake.now
    app = lic.make_app()
    # 啟動時記下試用起點與看過的最晚時間
    row = lic.row()
    assert row["first_started_at"] == t0 and row["max_seen_at"] == t0
    owner = lic.owner(app)
    company = uuid.UUID(owner.company_id or "")

    lic.move(owner, t0 + timedelta(days=13))
    body = _status(owner)
    assert (body["state"], body["days_left"], body["footer"]) == ("trial", 1, None)
    # 試用中來源回 None：地基的行為不變（R-8）
    with Session(lic.engine) as db:
        settings = app.app.state.settings
        assert state.limits_for(db, settings, company, lic.fake.now) is None
    res = owner.post(ITEMS, {"name": "試用中的商品"})
    assert res.status_code == 200, res.text
    assert owner.get(LIMITS).json()["days_left"] == 1

    lic.move(owner, t0 + timedelta(days=15))
    assert _status(owner)["state"] == "missing"
    res = owner.post(ITEMS, {"name": "試用後的商品"})
    assert error(res) == (403, "read_only")
    assert res.json()["error"]["message"] == EXPIRED_MESSAGE
    assert res.json()["error"]["detail"] == {"reason": "license_expired"}
    assert owner.get(ITEMS).status_code == 200
    described = owner.get(LIMITS).json()
    assert (described["write_allowed"], described["message"]) == (False, EXPIRED_MESSAGE)

    # 唯讀時仍可上傳授權，立刻恢復
    res = owner.post(UPLOAD, {"text": lic.license(expires=date(2028, 12, 31))})
    assert res.status_code == 200, res.text
    assert _status(owner)["state"] == "valid"
    res = owner.post(ITEMS, {"name": "恢復後的商品"})
    assert res.status_code == 200, res.text


def test_no_state_row_counts_as_trial(lic: Env) -> None:
    owner = lic.owner(lic.make_app())
    with lic.engine.begin() as conn:
        conn.execute(text("DELETE FROM license_state"))
    lic.move(owner, lic.fake.now + timedelta(days=100))
    assert _status(owner)["state"] == "trial"
    assert owner.post(ITEMS, {"name": "商品"}).status_code == 200


def test_expiry_timeline(lic: Env) -> None:
    owner = lic.owner(lic.make_app())
    assert owner.post(UPLOAD, {"text": lic.license()}).status_code == 200
    owner.post(ITEMS, {"name": "到期前的商品"})

    lic.move(owner, at(EXPIRES - timedelta(days=20)))
    body = _status(owner)
    assert (body["state"], body["days_left"]) == ("warning", 20)
    assert "20 天" in body["message"]

    lic.move(owner, at(EXPIRES + timedelta(days=10)))
    body = _status(owner)
    assert body["state"] == "grace"
    assert body["message"] == "授權已過期，5 天後轉為唯讀"
    res = owner.post(ITEMS, {"name": "寬限期的商品"})
    assert res.status_code == 200, res.text
    assert owner.get(LIMITS).json()["message"] == "授權已過期，5 天後轉為唯讀"

    lic.move(owner, at(EXPIRES + timedelta(days=15)))
    count = _items(lic.engine)
    assert _status(owner)["state"] == "expired"
    res = owner.post(ITEMS, {"name": "到期後的商品"})
    assert error(res) == (403, "read_only")
    assert res.json()["error"]["message"] == EXPIRED_MESSAGE
    assert owner.get(ITEMS).status_code == 200
    assert _items(lic.engine) == count


def test_clock_rollback(lic: Env) -> None:
    app = lic.make_app()
    owner = lic.owner(app)
    assert owner.post(UPLOAD, {"text": lic.license()}).status_code == 200
    owner.post(ITEMS, {"name": "商品"})
    count = _items(lic.engine)
    seen = at(EXPIRES + timedelta(days=20))
    # 每日排程在到期後 20 天跑過，之後時間被調回到期前
    state.run_daily(lic.engine, app.app.state.settings, seen)
    lic.move(owner, at(EXPIRES - timedelta(days=5)))
    body = _status(owner)
    assert (body["state"], body["clock_skew"]) == ("expired", True)
    assert "伺服器時間異常" in body["message"]
    assert error(owner.post(ITEMS, {"name": "倒退後的商品"})) == (403, "read_only")
    assert owner.get(ITEMS).status_code == 200
    assert _items(lic.engine) == count
    # 時間倒退時的每日排程不會把最晚時間往回改
    state.run_daily(lic.engine, app.app.state.settings, lic.fake.now)
    assert lic.row()["max_seen_at"] == seen

    # 小幅倒退（WSL 常見約 1 秒，甚至 47 小時）在容許範圍內，照目前時間判斷
    with lic.engine.begin() as conn:
        conn.execute(
            text("UPDATE license_state SET max_seen_at = :t WHERE id = 1"),
            {"t": lic.fake.now + timedelta(seconds=1)},
        )
    body = _status(owner)
    assert (body["state"], body["clock_skew"]) == ("warning", False)
    row = state.StateRow(max_seen_at=lic.fake.now + timedelta(hours=47))
    assert state.effective_now(row, lic.fake.now) == (lic.fake.now, False)
    row = state.StateRow(max_seen_at=lic.fake.now + timedelta(hours=49))
    assert state.effective_now(row, lic.fake.now) == (row.max_seen_at, True)


def test_read_only_keeps_einvoice_jobs(lic: Env) -> None:
    app = lic.make_app()
    owner = lic.owner(app)
    company = uuid.UUID(owner.company_id or "")
    with lic.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE workspace SET modules = array_append(modules, 'einvoice') "
                "WHERE id = :c AND NOT ('einvoice' = ANY(modules))"
            ),
            {"c": company},
        )
    assert owner.post(UPLOAD, {"text": lic.license()}).status_code == 200
    lic.move(owner, at(EXPIRES + timedelta(days=30)))
    assert error(owner.post(ITEMS, {"name": "商品"})) == (403, "read_only")

    ran: list[str] = []

    def handler(ctx: CommandContext, _payload: dict[str, Any]) -> str:
        ran.append(ctx.actor_kind)
        return "ok"

    result = pipeline.run_system(
        lic.engine,
        app.app.state.settings,
        company_id=company,
        action=einvoice_jobs.ACTION_ISSUE,
        handler=handler,
        payload={},
        key="t15-einvoice-issue",
    )
    assert result.result == "ok" and ran == ["system"]


def test_test_keys_only_in_dev_image(lic: Env, tmp_path: Path) -> None:
    owner = lic.owner(lic.make_app())
    # 沒有開發用映像的標記檔：LICENSE_TEST_PUBLIC_KEYS 被忽略
    keys.DEV_IMAGE_MARKER = tmp_path / "missing" / ".dev-image"
    assert keys.load_keys(None) == {}  # type: ignore[arg-type]
    res = owner.post(UPLOAD, {"text": lic.license()})
    assert error(res) == (422, "license_invalid")
    assert res.json()["error"]["detail"] == {"code": "key_unknown"}
    # 正式發行的映像：標記檔只在 DEV_IMAGE=1 時建立，主機上的標記檔不會被複製進映像（R-34）
    backend = REPO / "backend"
    assert ".dev-image" in (backend / ".dockerignore").read_text(encoding="utf-8").split()
    dockerfile = (backend / "Dockerfile").read_text(encoding="utf-8")
    assert "ARG DEV_IMAGE=0" in dockerfile
    assert '"${DEV_IMAGE}" = "1" ]; then touch /workdir/.dev-image' in dockerfile
    assert keys.DEV_IMAGE_MARKER.name == ".dev-image"
    # repo 裡沒有任何私鑰
    assert not list((REPO / "backend" / "src" / "modules" / "license").rglob("*.key"))


# --- 授權的限制 ------------------------------------------------------------------------


def test_limits_from_license(lic: Env, outbox: list[dict[str, str]]) -> None:
    app = lic.make_app()
    owner = LaunchUser(app.app, lic.engine, "owner@example.com")
    company = owner.ready("manufacturing", tax_id=TAX_ID)
    modules = sorted(set(registry.PRODUCTION_MODULES) - {"manufacturing"})
    assert owner.post(UPLOAD, {"text": lic.license(seats=3, modules=modules)}).status_code == 200
    for email, role in (("a@example.com", "accountant"), ("b@example.com", "sales")):
        add_member(lic.engine, LaunchUser(app.app, lic.engine, email), company, role)
    res = owner.post(f"{COMPANY}/members/invite", {"email": "d@example.com", "roles": ["sales"]})
    assert error(res) == (403, "plan_seats")
    assert res.json()["error"]["message"] == (
        "成員已達授權上限 3 人（記帳士不佔名額），請老闆聯絡我們增加授權人數"
    )

    # 雲端的方案查詢與種子方案都在：自架版的訊息仍不提雲端的方案（Carry T15）
    seed_plans(lic.engine)
    limits.register_plan_lookup(plans.plan_for_module, "cloud")
    res = owner.post(BOMS, {"item_id": str(uuid.uuid4()), "base_qty": "1", "lines": []})
    assert error(res) == (403, "plan_module")
    assert res.json()["error"]["message"] == limits.PLAN_MODULE_SELF_HOSTED
    assert "方案" not in res.json()["error"]["message"]
    assert owner.get(BOMS).status_code == 200

    described = owner.get(LIMITS).json()
    assert described["seats"] == {"used": 3, "limit": 3}
    assert described["plan_name"] == "標準方案"
