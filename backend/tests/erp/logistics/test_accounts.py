"""物流帳號（子專案 5 Task 11）：只有老闆能管理、路由碼、憑證只回末四碼、修改與暫停、物流業者。"""

from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from tests.erp.helpers import add_member
from tests.erp.logistics.helpers import LOG, LogUser, fake_ecpay
from tests.prod_helpers import TAX_IDS

SECRET = "HashKey5ecret7781"


def err(res: Any) -> tuple[int, str]:
    return res.status_code, res.json()["error"]["code"]


def _hits(engine: Engine, table: str, needle: str) -> int:
    with engine.connect() as conn:
        return conn.execute(
            text(f"SELECT count(*) FROM {table} t WHERE t::text LIKE :n"), {"n": f"%{needle}%"}
        ).scalar_one()


def test_account_and_credentials_owner_only(
    shop: LogUser, erp_app: TestClient, prod_engine: Engine
) -> None:
    clerk = LogUser(erp_app.app, prod_engine, "warehouse@example.com")
    add_member(prod_engine, clerk, shop.company_id, "warehouse")
    res = clerk.new_logistics_account(provider="hct", display_name="新竹物流")
    assert err(res) == (403, "permission_denied")

    with fake_ecpay():
        ecpay = shop.ok(
            shop.new_logistics_account(
                provider="ecpay",
                display_name="綠界（特店 3002607）",
                merchant_ref="3002607",
                environment="test",
                connection="api",
                services=["cvs_c2c", "home"],
                sender={"name": "甲公司", "phone": "０９１２-345 678"},
            )
        )["result"]
        hct = shop.ok(shop.new_logistics_account(provider="hct", display_name="新竹物流"))["result"]
        tokens = [
            r["route_token"]
            for r in shop.rows("SELECT route_token FROM logistics_account ORDER BY seq")
        ]
        assert len(tokens) == 2 and len(set(tokens)) == 2
        assert all(len(t) == 32 for t in tokens)

        items = {a["id"]: a for a in shop.logistics_accounts()}
        assert list(items) == [ecpay, hct]
        view = items[ecpay]
        assert view["credential"] == {"configured": False, "last4": None}
        assert view["services"] == [
            {"value": "home", "label": "宅配"},
            {"value": "cvs_c2c", "label": "超商取貨（店到店）"},
        ]
        assert view["sender"] == {"name": "甲公司", "phone": "0912345678"}
        assert "route_token" not in view
        assert items[hct]["credential"] is None
        assert items[hct]["capabilities"] == ["file_tracking"]
        assert items[hct]["connection_label"] == "自行建單後帶回單號"

        values = {"merchant_id": "3002607", "hash_key": SECRET, "hash_iv": "IvValue1234"}
        res = clerk.put(f"{LOG}/accounts/{ecpay}/credentials", {"values": values})
        assert err(res) == (403, "permission_denied")
        res = shop.put(f"{LOG}/accounts/{ecpay}/credentials", {"values": values})
        assert res.status_code == 200, res.text
        assert SECRET not in res.text
        assert shop.logistics_accounts()[0]["credential"] == {
            "configured": True,
            "last4": SECRET[-4:],
        }
        for table in ("integration_credential", "audit_log", "receipt"):
            assert _hits(prod_engine, table, SECRET) == 0, table
        [entry] = shop.rows(
            "SELECT changes, target_kind FROM audit_log WHERE event = :e",
            e="logistics_account.set_credentials",
        )
        assert entry == {"changes": {"changed": True}, "target_kind": "logistics_account"}
        [stored] = shop.rows("SELECT ref FROM integration_credential")
        assert stored["ref"] == ecpay

        # 沒有 API 的物流商：不能設定憑證、不能選 API 建單
        res = shop.put(f"{LOG}/accounts/{hct}/credentials", {"values": values})
        assert err(res) == (422, "logistics_capability_missing")
        res = shop.patch(f"{LOG}/accounts/{hct}", {"connection": "api"}, record_version=1)
        assert err(res) == (422, "logistics_capability_missing")

    # 倉管看得到帳號，但看不到寄件人資料
    seen = {a["id"]: a for a in clerk.logistics_accounts()}
    assert seen[ecpay]["sender"] is None


def test_update_pause_and_isolation(
    shop: LogUser, erp_app: TestClient, prod_engine: Engine
) -> None:
    hct = shop.ok(shop.new_logistics_account(provider="hct", display_name="新竹物流"))["result"]
    res = shop.patch(f"{LOG}/accounts/{hct}", {"display_name": "新竹（客代 A1）"})
    assert err(res) == (428, "record_version_required")
    res = shop.patch(f"{LOG}/accounts/{hct}", {"merchant_ref": "A1"}, record_version=1)
    assert res.status_code == 200, res.text
    res = shop.patch(f"{LOG}/accounts/{hct}", {"merchant_ref": "A2"}, record_version=1)
    assert err(res) == (409, "record_stale")
    res = shop.patch(f"{LOG}/accounts/{hct}", {"provider": "tcat"}, record_version=2)
    assert err(res) == (422, "fields_invalid")
    assert err(shop.new_logistics_account(provider="dhl", display_name="x")) == (
        422,
        "fields_invalid",
    )

    assert shop.post(f"{LOG}/accounts/{hct}/pause", {}).status_code == 200
    assert err(shop.post(f"{LOG}/accounts/{hct}/pause", {})) == (409, "account_status")
    assert shop.post(f"{LOG}/accounts/{hct}/resume", {}).status_code == 200
    [view] = shop.logistics_accounts()
    assert (view["merchant_ref"], view["status"], view["row_version"]) == ("A1", "active", 4)

    other = LogUser(erp_app.app, prod_engine, "other@example.com")
    other.ready_channels(tax_id=TAX_IDS[1])
    assert other.logistics_accounts() == []
    assert err(other.post(f"{LOG}/accounts/{hct}/pause", {})) == (404, "record_missing")
    res = other.patch(f"{LOG}/accounts/{hct}", {"merchant_ref": "X"}, record_version=4)
    assert err(res) == (404, "record_missing")


def test_sender_phone_normalized_and_c2c_needs_cell(shop: LogUser) -> None:
    def ecpay(**kw: Any) -> Any:
        base: dict[str, Any] = {
            "provider": "ecpay",
            "display_name": "綠界",
            "environment": "test",
            "connection": "api",
            "services": ["cvs_c2c"],
        }
        return shop.new_logistics_account(**{**base, **kw})

    with fake_ecpay():
        res = ecpay(sender={"phone": "abc0912"})
        assert err(res) == (422, "fields_invalid")
        problem = res.json()["error"]
        assert problem["detail"] == {"field": "sender.phone"}
        assert "abc0912" not in res.text
        # 店到店要手機：沒填、市話都擋
        for sender in ({"name": "甲"}, {"phone": "02-2345-6789"}):
            res = ecpay(sender=sender)
            assert err(res) == (422, "fields_invalid")
            assert res.json()["error"]["detail"] == {"field": "sender.phone"}
        # 不走 API 或沒勾店到店時，市話可以
        manual = shop.ok(ecpay(connection="file", sender={"phone": "02 2345 6789"}))["result"]
        shop.ok(ecpay(services=["home"], sender={"phone": "02-23456789"}))
        acc = shop.ok(ecpay(sender={"phone": "0912-345-678"}))["result"]
    views = {a["id"]: a for a in shop.logistics_accounts()}
    assert views[manual]["sender"] == {"phone": "0223456789"}
    assert views[acc]["sender"] == {"phone": "0912345678"}
    # 改成 API 建單時要檢查合併後的資料；只改名稱的舊帳號不受影響
    res = shop.patch(f"{LOG}/accounts/{manual}", {"connection": "api"}, record_version=1)
    assert err(res) == (422, "fields_invalid")
    res = shop.patch(f"{LOG}/accounts/{manual}", {"display_name": "綠界手動"}, record_version=1)
    assert res.status_code == 200, res.text
    res = shop.patch(f"{LOG}/accounts/{acc}", {"sender": {"phone": "0223456789"}}, record_version=1)
    assert err(res) == (422, "fields_invalid")


def test_carriers(shop: LogUser) -> None:
    carriers = {c["carrier"]: c for c in shop.ok(shop.get(f"{LOG}/carriers"))}
    assert carriers["tcat"] == {
        "carrier": "tcat",
        "label": "黑貓宅急便",
        "tracking_url": "https://www.t-cat.com.tw/inquire/trace.aspx",
        "attachable": True,
        "tracking_file": True,
    }
    assert carriers["hct"]["tracking_url"].startswith("https://www.hct.com.tw/")
    assert carriers["cvs_family"]["tracking_url"] is None
    # 平台物流的單號隨平台訂單同步，不能手動帶回；超商的單號可以刷，但沒有託運單號檔案
    assert (carriers["platform"]["attachable"], carriers["platform"]["tracking_file"]) == (
        False,
        False,
    )
    assert (carriers["cvs_family"]["attachable"], carriers["cvs_family"]["tracking_file"]) == (
        True,
        False,
    )
    assert carriers["other"]["tracking_file"] is True


def test_providers(shop: LogUser) -> None:
    """物流帳號設定畫面的選項取自轉接器宣告（畫面不另存清單）。"""
    items = shop.ok(shop.get(f"{LOG}/providers"))
    by = {p["provider"]: p for p in items}
    assert [p["provider"] for p in items] == ["ecpay", "tcat", "hct", "platform", "manual"]
    ecpay = by["ecpay"]
    assert ecpay["label"] == "綠界科技"
    assert [s["value"] for s in ecpay["services"]] == ["cvs_c2c", "cvs_b2c"]
    assert [c["value"] for c in ecpay["connections"]] == ["api", "file"]
    assert [f["name"] for f in ecpay["credential_fields"]] == ["merchant_id", "hash_key", "hash_iv"]
    assert ecpay["credential_fields"][0]["label"] == "特店編號（MerchantID）"
    assert all(f["hint"] for f in ecpay["credential_fields"])
    assert "create" in ecpay["capabilities"]
    tcat = by["tcat"]
    assert tcat["services"] == [
        {
            "value": "home",
            "label": "宅配",
            "needs_sender_cell": False,
            "needs_b2c_verification": False,
        }
    ]
    # 寄送方式要填的欄位與環境選項也由後端提供（最終審查 M2）
    flags = {
        s["value"]: (s["needs_sender_cell"], s["needs_b2c_verification"]) for s in ecpay["services"]
    }
    assert flags == {"cvs_c2c": (True, False), "cvs_b2c": (False, True)}
    assert [(e["value"], e["label"]) for e in ecpay["environments"]] == [
        ("test", "測試環境"),
        ("live", "正式環境"),
    ]
    assert [c["value"] for c in tcat["connections"]] == ["file"]
    assert tcat["credential_fields"] == []
    assert len(by["manual"]["services"]) == 3
    assert {p["provider"]: p["account_creatable"] for p in items} == {
        "ecpay": True,
        "tcat": True,
        "hct": True,
        "platform": False,
        "manual": False,
    }


def test_no_account_for_platform_or_manual(shop: LogUser) -> None:
    for provider in ("platform", "manual"):
        res = shop.new_logistics_account(provider=provider, display_name="不需要")
        assert res.status_code == 422, res.text
        error = res.json()["error"]
        assert (error["code"], error["detail"]) == ("fields_invalid", {"field": "provider"})
        assert "不需要建立物流帳號" in error["message"]
    assert shop.logistics_accounts() == []


def test_account_actions_and_poll_note(
    shop: LogUser, erp_app: TestClient, prod_engine: Engine
) -> None:
    """帳號列的 `actions` 依角色與狀態（最終審查前端 I-2）；`poll_note` 是排程查詢貨態的說明句。"""
    from src.modules.logistics import accounts

    with fake_ecpay():
        ecpay = shop.ok(
            shop.new_logistics_account(
                provider="ecpay",
                display_name="綠界",
                environment="test",
                connection="api",
                services=["home"],
            )
        )["result"]
        hct = shop.ok(shop.new_logistics_account(provider="hct", display_name="新竹物流"))["result"]
        views = {a["id"]: a for a in shop.logistics_accounts()}
        assert views[ecpay]["actions"] == {"pause": True, "resume": False, "set_credentials": True}
        assert views[hct]["actions"] == {"pause": True, "resume": False, "set_credentials": False}
        assert [f["name"] for f in views[ecpay]["credential_fields"]] == [
            "merchant_id",
            "hash_key",
            "hash_iv",
        ]
        assert views[hct]["credential_fields"] == []
        poll = "status_poll" in views[ecpay]["capabilities"]
        assert views[ecpay]["poll_note"] == (accounts.POLL_NOTE if poll else None)
        assert views[hct]["poll_note"] is None

        assert shop.post(f"{LOG}/accounts/{ecpay}/pause", {}).status_code == 200
        [paused] = [a for a in shop.logistics_accounts() if a["id"] == ecpay]
        assert paused["actions"] == {"pause": False, "resume": True, "set_credentials": True}

        clerk = LogUser(erp_app.app, prod_engine, "warehouse@example.com")
        add_member(prod_engine, clerk, shop.company_id, "warehouse")
        for view in clerk.logistics_accounts():
            assert view["actions"] == {"pause": False, "resume": False, "set_credentials": False}
