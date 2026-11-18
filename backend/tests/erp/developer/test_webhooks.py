"""開發者：webhook 端點的網址規則、密鑰加密與綁定、輪換（子專案 5 Task 5）。"""

import uuid
from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.modules.developer import signing, webhooks
from src.modules.developer.entity import WebhookEndpointRow
from src.platform import secretbox
from tests.erp.developer.helpers import DEV, DevUser, FrozenClock, Receiver, rows
from tests.helpers import ApiClient
from tests.prod_helpers import TAX_IDS, error


def test_url_rules(dev: DevUser, sim: ApiClient) -> None:
    assert error(dev.create_hook("http://hooks.example.com/erp")) == (422, "webhook_url_invalid")
    assert error(dev.create_hook("https://hooks.example.com:8443/erp")) == (
        422,
        "webhook_url_invalid",
    )
    assert error(dev.create_hook("https://10.0.0.1/erp")) == (422, "webhook_url_blocked")
    assert error(dev.create_hook(events=["order.foo"])) == (422, "payload_invalid")
    assert error(dev.create_hook(events=[])) == (422, "payload_invalid")
    assert dev.create_hook().status_code == 200

    res = sim.mutate(
        "POST", f"{DEV}/webhooks", {"url": "http://hooks.example.com/erp", "events": ["ping"]}
    )
    assert error(res) == (422, "payload_invalid")
    res = sim.mutate(
        "POST",
        f"{DEV}/webhooks",
        {"url": "http://hooks.example.com:8080/erp", "events": ["order.shipped"]},
    )
    assert res.status_code == 200, res.text
    assert res.json()["reveal"]["secret"].startswith("whsec_")
    items = sim.get(f"{DEV}/webhooks").json()["items"]
    assert items[0]["status"] == "active" and items[0]["status_label"] == "啟用中"

    # 修改網址同樣檢查
    endpoint_id = dev.dev_get("/webhooks")["items"][0]["id"]
    res = dev.patch(f"{DEV}/webhooks/{endpoint_id}", {"url": "http://hooks.example.com/x"})
    assert error(res) == (422, "webhook_url_invalid")
    res = dev.patch(f"{DEV}/webhooks/{endpoint_id}", {"events": ["invoice.issued"]})
    assert res.status_code == 200, res.text
    assert dev.dev_get("/webhooks")["items"][0]["events"] == ["invoice.issued"]


def test_secret_encrypted_and_bound(dev: DevUser, erp_app: TestClient, prod_engine: Engine) -> None:
    endpoint_id, secret = dev.hook()
    assert len(secret) == len("whsec_") + 43
    stored = dev.endpoint(endpoint_id)
    assert secret not in stored["secret_enc"]
    for table in ("receipt", "audit_log", "history", "webhook_endpoint"):
        found = rows(
            prod_engine,
            f"SELECT count(*) AS n FROM {table} t WHERE t::text LIKE :s",
            s=f"%{secret}%",
        )  # noqa: E501, S608
        assert found[0]["n"] == 0, table
    assert dev.dev_get("/webhooks")["items"][0].get("secret") is None

    other = DevUser(erp_app.app, prod_engine, "other@example.com")
    other.ready(tax_id=TAX_IDS[1])
    other_id, _ = other.hook()
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE webhook_endpoint SET secret_enc = :s WHERE id = :i"),
            {"s": stored["secret_enc"], "i": other_id},
        )
    with Session(prod_engine) as db:
        mine = db.get(WebhookEndpointRow, {"workspace_id": dev.company_id, "id": endpoint_id})
        theirs = db.get(WebhookEndpointRow, {"workspace_id": other.company_id, "id": other_id})
        assert mine is not None and theirs is not None
        now = mine.created_at
        assert webhooks.secrets_for(dev.app_settings, mine, now) == [secret]
        with pytest.raises(secretbox.BindingMismatch):
            webhooks.secrets_for(dev.app_settings, theirs, now)
        assert "secret_enc" not in repr(mine)

    # 別家公司的端點：404
    assert error(dev.hook_verb(other_id, "disable")) == (404, "webhook_endpoint_missing")
    assert error(dev.patch(f"{DEV}/webhooks/{other_id}", {"events": ["order.shipped"]})) == (
        404,
        "webhook_endpoint_missing",
    )


def test_rotate_overlap(frozen: FrozenClock, dev: DevUser) -> None:
    receiver = Receiver().install()
    endpoint_id, old = dev.hook()
    res = dev.hook_verb(endpoint_id, "rotate-secret")
    assert res.status_code == 200, res.text
    new = res.json()["reveal"]["secret"]
    assert new != old and new.startswith("whsec_")
    assert dev.dev_get("/webhooks")["items"][0]["previous_expires_at"] is not None

    dev.publish()
    dev.run_jobs()
    request = receiver.requests[-1]
    header = request.headers["Erp-Signature"]
    assert header.count("v1=") == 2
    t = int(frozen.now.timestamp())
    assert signing.verify(header, new, request.content, t)
    assert signing.verify(header, old, request.content, t)

    frozen.advance(hours=25)
    dev.publish()
    dev.run_jobs()
    request = receiver.requests[-1]
    header = request.headers["Erp-Signature"]
    t = int(frozen.now.timestamp())
    assert header.count("v1=") == 1
    assert signing.verify(header, new, request.content, t)
    assert not signing.verify(header, old, request.content, t)
    # 超過 5 分鐘的簽章不通過
    assert not signing.verify(header, new, request.content, t + 301)


def test_disable_enable_reason(dev: DevUser) -> None:
    endpoint_id, _ = dev.hook()
    assert dev.hook_verb(endpoint_id, "disable").status_code == 200
    item = dev.dev_get("/webhooks")["items"][0]
    assert (item["status"], item["status_label"], item["disabled_reason"]) == (
        "disabled",
        "已停用",
        "手動停用",
    )
    assert error(dev.hook_verb(endpoint_id, "disable")) == (409, "webhook_endpoint_disabled")
    assert error(dev.hook_verb(endpoint_id, "test")) == (409, "webhook_endpoint_disabled")
    assert dev.hook_verb(endpoint_id, "enable").status_code == 200
    item = dev.dev_get("/webhooks")["items"][0]
    assert (item["status"], item["disabled_reason"]) == ("active", None)
    assert error(dev.hook_verb(str(uuid.uuid4()), "enable")) == (404, "webhook_endpoint_missing")


def test_sandbox_secret_unavailable(make_client: Callable[..., TestClient]) -> None:
    api = ApiClient(make_client())
    api.setup()
    res = api.mutate(
        "POST",
        f"{DEV}/webhooks",
        {"url": "http://hooks.example.com/erp", "events": ["order.shipped"]},
    )
    assert error(res) == (409, "sandbox_secret_unavailable")
    assert "APP__SECRET_KEY" in res.json()["error"]["message"]
    assert api.get(f"{DEV}/webhooks").json()["items"] == []


# --- Fix round 1 -----------------------------------------------------------------------


def test_url_change_resets_streak_and_audits_origin(dev: DevUser, prod_engine: Engine) -> None:
    endpoint_id, _ = dev.hook("https://hooks.example.com/erp/t0k3n-path?sig=abc")
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE webhook_endpoint SET consecutive_failure_since = now() WHERE id = :i"),
            {"i": endpoint_id},
        )
    res = dev.patch(f"{DEV}/webhooks/{endpoint_id}", {"url": "https://new.example.com/n3w-path"})
    assert res.status_code == 200, res.text
    assert dev.endpoint(endpoint_id)["consecutive_failure_since"] is None

    audit = rows(
        prod_engine,
        "SELECT event, changes FROM audit_log WHERE target_kind = 'webhook_endpoint' ORDER BY id",
    )
    assert [a["event"] for a in audit] == ["webhook_endpoint.create", "webhook_endpoint.update"]
    assert audit[0]["changes"]["url"] == {"from": None, "to": "https://hooks.example.com"}
    assert audit[1]["changes"] == {
        "url": {"from": "https://hooks.example.com", "to": "https://new.example.com"}
    }
    found = rows(
        prod_engine,
        "SELECT count(*) AS n FROM audit_log t "
        "WHERE t::text LIKE '%path%' OR t::text LIKE '%sig=%'",
    )
    assert found[0]["n"] == 0


def test_second_rotation_warns(dev: DevUser) -> None:
    endpoint_id, _ = dev.hook()
    first = dev.hook_verb(endpoint_id, "rotate-secret").json()
    assert first["warnings"] == []
    second = dev.hook_verb(endpoint_id, "rotate-secret").json()
    assert [w["code"] for w in second["warnings"]] == ["previous_secret_revoked"]
    assert second["warnings"][0]["label"]
