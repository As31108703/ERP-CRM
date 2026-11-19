"""通路連線（子專案 5 Task 3）：連線方式、暫停與恢復、平台憑證、通路頁的讀取與連線環境。"""

from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.config.settings import IntegrationsConfig
from src.modules.channels import connections
from tests.erp.channels.helpers import CHN, ChnUser, FakeAdapter, registered
from tests.erp.helpers import add_member
from tests.prod_helpers import CLOUD_MAIL, TAX_IDS

SECRET = "Secret9912"


def err(res) -> tuple[int, str]:
    return res.status_code, res.json()["error"]["code"]


@pytest.fixture
def momo() -> Iterator[FakeAdapter]:
    adapter = FakeAdapter("momo_supplier", ("file_orders",), credential_kind="momo_supplier_api")
    with registered(adapter):
        yield adapter


def _text_hits(engine: Engine, table: str, needle: str) -> int:
    with engine.connect() as conn:
        return conn.execute(
            text(f"SELECT count(*) FROM {table} t WHERE t::text LIKE :n"), {"n": f"%{needle}%"}
        ).scalar_one()


def test_set_credentials_masked(
    chn_owner: ChnUser, momo: FakeAdapter, erp_app: TestClient, prod_engine: Engine
):
    chn_owner.ready_channels()
    account = chn_owner.channel_account("momo_supplier", "momo 供應商", "V001")
    view = chn_owner.channel_account_view(account)
    assert view["credential"] == {"configured": False, "last4": None}
    assert (view["connection"], view["status"], view["row_version"]) == ("file", "active", 0)
    assert view["kind_label"] == "momo 供應商" and view["platform_name"] == "momo"

    values = {"vendor_code": "V001", "password": SECRET, "otp_last3": "123"}
    res = chn_owner.connection_cmd(account, "credentials", {"values": values})
    assert res.status_code == 200, res.text
    assert res.json()["result"] == account
    assert SECRET not in res.text
    assert chn_owner.channel_account_view(account)["credential"] == {
        "configured": True,
        "last4": "9912",
    }
    for table in ("integration_credential", "audit_log", "receipt"):
        assert _text_hits(prod_engine, table, SECRET) == 0, table
    [entry] = chn_owner.rows(
        "SELECT changes, target_kind, target_id FROM audit_log WHERE event = :e",
        e="channel_connection.set_credentials",
    )
    assert entry["changes"] == {"changed": True}
    assert (entry["target_kind"], entry["target_id"]) == ("channel_connection", account)
    [stored] = chn_owner.rows("SELECT ref FROM integration_credential")
    assert stored["ref"] == account

    # 缺欄位：訊息不帶值
    res = chn_owner.connection_cmd(account, "credentials", {"values": {"vendor_code": "V001"}})
    assert err(res) == (422, "credential_invalid")

    # 倉管沒有 channels:manage
    clerk = ChnUser(erp_app.app, prod_engine, "clerk@example.com")
    add_member(prod_engine, clerk, chn_owner.company_id, "warehouse")
    res = clerk.connection_cmd(account, "credentials", {"values": values})
    assert err(res) == (403, "permission_denied")
    assert clerk.channel_account_view(account)["credential"]["configured"] is True

    # 另一家公司的通路帳號：404 record_missing，不透露是否存在
    other = ChnUser(erp_app.app, prod_engine, "other@example.com")
    other.ready(tax_id=TAX_IDS[1])
    for verb, body in (
        ("credentials", {"values": values}),
        ("connection", {"connection": "file"}),
        ("pause", {}),
        ("resume", {}),
    ):
        assert err(other.connection_cmd(account, verb, body)) == (404, "record_missing"), verb
    assert err(other.connection_cmd("not-a-uuid", "pause")) == (404, "record_missing")
    assert other.channel_accounts() == []


def test_api_connection_requires_capability(chn_owner: ChnUser, fake_platform: FakeAdapter):
    chn_owner.ready_channels()
    account = chn_owner.channel_account("shopee", "蝦皮賣場")
    res = chn_owner.connection_cmd(account, "connection", {"connection": "api"})
    assert err(res) == (422, "channel_capability_missing")
    assert res.json()["error"]["message"] == "蝦皮目前只能用上傳報表的方式連線"
    # 沒有憑證種類的轉接器不能設定憑證
    res = chn_owner.connection_cmd(account, "credentials", {"values": {"a": "b"}})
    assert err(res) == (422, "channel_capability_missing")
    assert chn_owner.channel_account_view(account)["credential"] is None
    assert err(chn_owner.connection_cmd(account, "connection", {"connection": "fax"})) == (
        422,
        "fields_invalid",
    )

    with registered(FakeAdapter("shopee", ("file_orders", "api_orders"))):
        res = chn_owner.connection_cmd(account, "connection", {"connection": "api"})
        assert res.status_code == 200, res.text
    view = chn_owner.channel_account_view(account)
    assert (view["connection"], view["row_version"]) == ("api", 2)
    [entry] = chn_owner.rows(
        "SELECT changes FROM audit_log WHERE event = 'channel_connection.update'"
    )
    assert entry["changes"] == {"connection": {"from": "file", "to": "api"}}

    # 版本：沒帶 If-Match-Record 428；拿舊版本（例如同時開著兩個畫面）409 record_stale
    path = f"{CHN}/accounts/{account}/connection"
    assert err(chn_owner.send("PATCH", path, {"connection": "file"})) == (
        428,
        "record_version_required",
    )
    stale = chn_owner.connection_cmd(
        account, "connection", {"connection": "file"}, record_version=0
    )
    assert err(stale) == (409, "record_stale")
    assert stale.json()["error"]["detail"] == {"current_version": 2}
    assert chn_owner.channel_account_view(account)["connection"] == "api"

    # 暫停與恢復
    assert chn_owner.connection_cmd(account, "pause").status_code == 200
    assert chn_owner.channel_account_view(account)["status"] == "paused"
    assert err(chn_owner.connection_cmd(account, "pause")) == (409, "connection_status")
    assert chn_owner.connection_cmd(account, "resume").status_code == 200
    assert chn_owner.channel_account_view(account)["status"] == "active"
    assert err(chn_owner.connection_cmd(account, "resume")) == (409, "connection_status")


def test_accounts_and_platforms(chn_owner: ChnUser, fake_platform: FakeAdapter):
    chn_owner.ready_channels()
    web = chn_owner.channel_account("website", "官網")
    shop = chn_owner.channel_account("shopee", "蝦皮賣場", "S-1")
    items = chn_owner.channel_accounts()
    assert [i["channel_account_id"] for i in items] == [web, shop]
    website = items[0]
    assert website["capabilities"] == ["open_api"]
    assert website["file_kinds"] == [] and website["credential"] is None
    assert website["attention_count"] == 0
    assert items[1]["external_shop_id"] == "S-1"
    assert items[1]["platform_name"] == "蝦皮"

    platforms = {p["kind"]: p for p in chn_owner.ok(chn_owner.get(f"{CHN}/platforms"))}
    assert list(platforms) == ["shopee", "momo_supplier", "momo_store", "pchome_24h", "website"]
    assert platforms["website"]["platform_name"] == "自家官網"
    assert platforms["momo_store"]["capabilities"] == ["file_orders", "file_settlement"]
    assert platforms["shopee"]["capabilities"] == ["file_orders"]
    assert platforms["shopee"]["credential_fields"] is None


def test_platform_credential_fields(chn_owner: ChnUser, momo: FakeAdapter):
    chn_owner.ready_channels()
    platforms = {p["kind"]: p for p in chn_owner.ok(chn_owner.get(f"{CHN}/platforms"))}
    assert platforms["momo_supplier"]["credential_fields"] == [
        {"key": "vendor_code", "label": "供應商編號"},
        {"key": "password", "label": "主帳號密碼"},
        {"key": "otp_last3", "label": "OTP 序號末三碼"},
    ]


def test_module_gate(chn_owner: ChnUser):
    chn_owner.ready_channels()
    with chn_owner.engine.begin() as conn:
        conn.execute(
            text("UPDATE workspace SET modules = array_remove(modules, 'channels') WHERE id = :c"),
            {"c": chn_owner.company_id},
        )
    assert err(chn_owner.get(f"{CHN}/accounts")) == (403, "module_disabled")


def test_environment_push_reachable(
    make_prod_client: Callable[..., TestClient], prod_engine: Engine
):
    cases = (
        ("http://localhost:18081", False),
        ("https://localhost", False),
        ("https://192.168.1.20", False),
        ("https://backend", False),
        ("https://erp.example.com", True),
    )
    for i, (public_url, reachable) in enumerate(cases):
        app = make_prod_client(deployment="cloud", mail=CLOUD_MAIL, public_url=public_url)
        settings = app.app.state.settings
        app.app.state.settings = settings.model_copy(
            update={"integrations": IntegrationsConfig(egress_ip="203.0.113.10")}
        )
        user = ChnUser(app.app, prod_engine, f"env{i}@example.com")
        user.ready_channels(tax_id=TAX_IDS[i])
        env = user.ok(user.get(f"{CHN}/environment"))
        assert env == {
            "egress_ip": "203.0.113.10",
            "callback_base_url": f"{public_url}/api/hooks",
            "push_reachable": reachable,
            "stubs": False,
            "logistics_stub": False,
            "webhook_stub": False,
        }, public_url
    # 內網保留網域（RFC 6762、8375 等）也不算公開主機
    settings = app.app.state.settings
    for public_url in (
        "https://nas.local",
        "https://erp.internal",
        "https://erp.lan",
        "https://erp.home.arpa",
        "https://a.localhost",
    ):
        app_config = settings.app.model_copy(update={"public_url": public_url})
        env = connections.environment(settings.model_copy(update={"app": app_config}))
        assert env["push_reachable"] is False, public_url
    # 連的是測試替身時各自的旗標是 true，`stubs` 是任一個（端對端寫入前先確認，裁定 R-27）
    for stub, logistics, webhook in (
        (IntegrationsConfig(webhook_stub_host="127.0.0.1"), False, True),
        (
            IntegrationsConfig(ecpay_logistics_base_url_override="http://127.0.0.1:18292"),
            True,
            False,
        ),
    ):
        env = connections.environment(settings.model_copy(update={"integrations": stub}))
        assert (env["stubs"], env["logistics_stub"], env["webhook_stub"]) == (
            True,
            logistics,
            webhook,
        )


def test_account_actions_and_status_notice(
    chn_owner: ChnUser, momo: FakeAdapter, erp_app: TestClient, prod_engine: Engine
):
    """通路帳號列的 `actions` 依角色與連線狀態，中斷或暫停後可以恢復、可以重新輸入憑證；卡片的
    提醒句 `status_notice` 一切正常時是 null（最終審查前端 I-1、M1）。"""
    chn_owner.ready_channels()
    account = chn_owner.channel_account("momo_supplier", "momo 供應商", "V002")
    shopee = chn_owner.channel_account("shopee", "蝦皮賣場", "S-2")
    view = chn_owner.channel_account_view(account)
    assert view["actions"] == {"pause": True, "resume": False, "set_credentials": True}
    assert view["status_notice"] is None
    assert [f["key"] for f in view["credential_fields"]] == ["vendor_code", "password", "otp_last3"]
    plain = chn_owner.channel_account_view(shopee)
    assert plain["actions"]["set_credentials"] is False
    assert plain["credential_fields"] is None

    # 平台拒絕憑證（抓單排程以系統命令中斷）：可以恢復，也可以重新輸入憑證
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO channel_connection (workspace_id, channel_account_id, connection, "
                "status, row_version) VALUES (:w, :a, 'file', 'disconnected', 1) "
                "ON CONFLICT (workspace_id, channel_account_id) "
                "DO UPDATE SET status = 'disconnected'"
            ),
            {"w": chn_owner.company_id, "a": account},
        )
    view = chn_owner.channel_account_view(account)
    assert view["actions"] == {"pause": False, "resume": True, "set_credentials": True}
    assert view["status_notice"] == view["status_label"]
    assert chn_owner.connection_cmd(account, "resume").status_code == 200
    view = chn_owner.channel_account_view(account)
    assert view["status"] == "active" and view["actions"]["pause"] is True
    assert chn_owner.connection_cmd(account, "pause").status_code == 200
    view = chn_owner.channel_account_view(account)
    assert view["actions"] == {"pause": False, "resume": True, "set_credentials": True}
    assert view["status_notice"] == view["status_label"]

    # 沒有 channels:manage 的角色看不到任何動作
    clerk = ChnUser(erp_app.app, prod_engine, "accountant@example.com")
    add_member(prod_engine, clerk, chn_owner.company_id, "accountant")
    for item in clerk.channel_accounts():
        assert item["actions"] == {"pause": False, "resume": False, "set_credentials": False}
