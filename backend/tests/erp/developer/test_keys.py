"""開發者：API 金鑰的建立、撤銷與清單（子專案 5 Task 5）。"""

from sqlalchemy import Engine, text

from src.platform.integrations import apikeys
from src.platform.integrations.apikeys import ApiKeyLimits
from tests.erp.developer.helpers import DEV, DevUser, rows
from tests.erp.helpers import add_member
from tests.helpers import ApiClient
from tests.prod_helpers import TAX_IDS, error


def _contains(engine: Engine, table: str, needle: str) -> bool:
    with engine.connect() as conn:
        return bool(
            conn.execute(
                text(f"SELECT count(*) FROM {table} t WHERE t::text LIKE :n"),  # noqa: S608
                {"n": f"%{needle}%"},
            ).scalar_one()
        )


def test_create_shows_secret_once(dev: DevUser, prod_engine: Engine) -> None:
    account = dev.website()
    res = dev.create_key({"scopes": ["orders:write", "orders:read"]}, key="create-key-0001")
    assert res.status_code == 200, res.text
    body = res.json()
    token = body["reveal"]["key"]
    assert token.startswith("erp_live_")
    assert body["replayed"] is False
    key_id = body["result"]

    items = dev.dev_get("/keys")["items"]
    assert len(items) == 1
    item = items[0]
    assert item["id"] == key_id
    assert set(item) >= {"prefix", "last4", "scopes", "channel_account_id", "revoked_at"}
    assert "key" not in item and "secret_hash" not in item
    assert token.startswith(item["prefix"] + "_") and token.endswith(item["last4"])
    assert item["channel_account_id"] == account
    assert item["scopes"] == ["orders:write", "orders:read"]

    replay = dev.create_key({"scopes": ["orders:write", "orders:read"]}, key="create-key-0001")
    assert replay.status_code == 200, replay.text
    assert replay.json()["replayed"] is True
    assert replay.json()["result"] == key_id
    assert replay.json().get("reveal") is None
    assert len(dev.dev_get("/keys")["items"]) == 1

    secret = token.rsplit("_", 1)[1]
    for table in ("receipt", "audit_log", "api_key", "history"):
        assert not _contains(prod_engine, table, secret), table
        assert not _contains(prod_engine, table, token), table
    audit = rows(
        prod_engine, "SELECT event, target_id FROM audit_log WHERE event = 'api_key.create'"
    )
    assert audit == [{"event": "api_key.create", "target_id": key_id}]


def test_channel_account_rules(dev: DevUser) -> None:
    res = dev.create_key()
    assert error(res) == (409, "channel_account_required")

    shop = dev.shop()
    res = dev.create_key({"channel_account_id": shop})
    assert error(res) == (409, "channel_account_required")

    site = dev.website()
    res = dev.create_key()
    assert res.status_code == 200, res.text
    assert dev.dev_get("/keys")["items"][0]["channel_account_id"] == site
    assert dev.dev_get("/options")["channel_accounts"] == [{"id": site, "display_name": "官網"}]

    # 兩個官網時要指定；指定其中一個可以
    second = dev.website("第二官網")
    assert error(dev.create_key()) == (409, "channel_account_required")
    assert dev.create_key({"channel_account_id": second}).status_code == 200

    apikeys.register_limits(lambda _db, _ws: ApiKeyLimits(max_keys=2))
    res = dev.create_key({"channel_account_id": site})
    assert error(res) == (409, "api_key_limit")
    # 撤銷之後就能再建立
    first = dev.dev_get("/keys")["items"][-1]["id"]
    assert dev.post(f"{DEV}/keys/{first}/revoke").status_code == 200
    assert dev.create_key({"channel_account_id": site}).status_code == 200


def test_only_owner(dev: DevUser, erp_app, prod_engine: Engine) -> None:  # type: ignore[no-untyped-def]
    dev.website()
    assert dev.company_id is not None
    for index, role in enumerate(("accountant", "sales")):
        member = DevUser(erp_app.app, prod_engine, f"{role}{index}@example.com")
        add_member(prod_engine, member, dev.company_id, role)
        assert error(member.create_key()) == (403, "permission_denied")
        assert member.get(f"{DEV}/keys").status_code == 403
        assert member.get(f"{DEV}/webhooks").status_code == 403


def test_revoke_and_other_company(dev: DevUser, erp_app, prod_engine: Engine) -> None:  # type: ignore[no-untyped-def]
    dev.website()
    key_id = dev.create_key().json()["result"]
    assert dev.post(f"{DEV}/keys/{key_id}/revoke").status_code == 200
    assert dev.dev_get("/keys")["items"][0]["revoked_at"] is not None
    assert error(dev.post(f"{DEV}/keys/{key_id}/revoke")) == (409, "api_key_revoked")
    audit = rows(prod_engine, "SELECT changes FROM audit_log WHERE event = 'api_key.revoke'")
    assert list(audit[0]["changes"]) == ["revoked_at"]

    other = DevUser(erp_app.app, prod_engine, "other@example.com")
    other.ready(tax_id=TAX_IDS[1])
    other.website()
    other_key = other.create_key().json()["result"]
    assert error(dev.post(f"{DEV}/keys/{other_key}/revoke")) == (404, "api_key_missing")
    assert [k["id"] for k in dev.dev_get("/keys")["items"]] == [key_id]


def test_options(dev: DevUser) -> None:
    options = dev.dev_get("/options")
    assert [s["value"] for s in options["scopes"]] == list(apikeys.SCOPES)
    assert {s["value"] for s in options["scopes"] if s["default"]} == set(apikeys.DEFAULT_SCOPES)
    assert all(s["label"] for s in options["scopes"])
    assert options["webhook_events"][0] == {"value": "order.accepted", "label": "訂單已接單"}
    assert options["channel_accounts"] == []


def test_sandbox_key(sim: ApiClient, db_engine: Engine) -> None:
    before = rows(db_engine, "SELECT count(*) AS n FROM history")[0]["n"]
    res = sim.mutate("POST", f"{DEV}/keys", {"name": "沙盒"})
    assert res.status_code == 200, res.text
    assert res.json()["reveal"]["key"].startswith("erp_test_")
    items = sim.get(f"{DEV}/keys").json()["items"]
    assert items[0]["prefix"].startswith("erp_test_")
    assert items[0]["channel_account_id"] is None
    assert rows(db_engine, "SELECT count(*) AS n FROM history")[0]["n"] == before
    assert sim.get(f"{DEV}/options").json()["channel_accounts"] == []
    res = sim.mutate("POST", f"{DEV}/keys", {"name": "沙盒", "channel_account_id": None})
    assert res.status_code == 200, res.text


def test_expires_at_invalid(dev: DevUser) -> None:
    dev.website()
    for value in ("2026-13-01", "明天", 123, "2000-01-01T00:00:00+08:00"):
        assert error(dev.create_key({"expires_at": value})) == (422, "payload_invalid"), value
