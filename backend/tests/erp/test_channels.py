"""通路帳號主檔（子專案 2 §5.3，藍圖 #29）。"""

from fastapi.testclient import TestClient
from sqlalchemy import Engine

from tests.erp.helpers import ErpUser, add_member
from tests.prod_helpers import TAX_IDS, error

CHANNELS = "/api/v1/sales/channel-accounts"


def test_channel_account_uniqueness(erp_app: TestClient, prod_engine: Engine, owner: ErpUser):
    owner.ready()
    first = owner.create_doc(
        CHANNELS, {"kind": "shopee", "display_name": "蝦皮主店", "external_shop_id": " 12345 "}
    )
    got = owner.ok(owner.get(CHANNELS))["items"]
    assert [(c["id"], c["external_shop_id"]) for c in got] == [(first, "12345")]
    dup = {"kind": "shopee", "display_name": "重複", "external_shop_id": "12345"}
    assert error(owner.post(CHANNELS, dup)) == (409, "channel_account_taken")
    # 賣場編號每家公司各自唯一（migration 000515）：另一家公司可以登記同一個編號
    other = ErpUser(erp_app.app, prod_engine, "other@example.com")
    other.ready(tax_id=TAX_IDS[1])
    assert other.post(CHANNELS, dup).status_code == 200
    assert error(other.post(CHANNELS, dup)) == (409, "channel_account_taken")
    # 不同通路的同一個編號、官網沒有店鋪編號都可以
    assert (
        other.post(
            CHANNELS, {"kind": "momo_store", "display_name": "momo", "external_shop_id": "12345"}
        ).status_code
        == 200
    )
    assert other.post(CHANNELS, {"kind": "website", "display_name": "官網"}).status_code == 200
    assert other.post(CHANNELS, {"kind": "website", "display_name": "官網二"}).status_code == 200
    # 非官網一定要店鋪編號
    assert error(other.post(CHANNELS, {"kind": "shopee", "display_name": "x"})) == (
        422,
        "external_shop_id_required",
    )
    assert error(other.post(CHANNELS, {"kind": "line", "display_name": "x"})) == (
        422,
        "channel_kind_invalid",
    )


def test_channel_update_archive_and_permissions(
    erp_app: TestClient, prod_engine: Engine, owner: ErpUser
):
    company = owner.ready()
    warehouse = owner.ok(owner.get("/api/v1/inventory/warehouses"))["items"][0]["id"]
    channel = owner.create_doc(
        CHANNELS,
        {
            "kind": "pchome_24h",
            "display_name": "PChome",
            "external_shop_id": "V1",
            "default_warehouse_id": warehouse,
        },
    )
    version = owner.ok(owner.get(CHANNELS))["items"][0]["row_version"]
    assert (
        owner.patch(
            f"{CHANNELS}/{channel}", {"display_name": "PChome 24h"}, record_version=version
        ).status_code
        == 200
    )
    assert error(
        owner.patch(f"{CHANNELS}/{channel}", {"kind": "shopee"}, record_version=version + 1)
    ) == (
        422,
        "fields_invalid",
    )
    assert error(
        owner.patch(
            f"{CHANNELS}/{channel}",
            {"default_warehouse_id": "00000000-0000-0000-0000-000000000000"},
            record_version=version + 1,
        )
    ) == (404, "warehouse_missing")
    assert error(
        owner.patch(f"{CHANNELS}/{channel}", {"display_name": "x"}, record_version=version)
    ) == (
        409,
        "record_stale",
    )
    keeper = ErpUser(erp_app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, company, "warehouse")
    assert error(keeper.post(CHANNELS, {"kind": "website", "display_name": "x"})) == (
        403,
        "permission_denied",
    )
    assert keeper.ok(keeper.get(CHANNELS))["items"]
    assert (
        owner.post(f"{CHANNELS}/{channel}/archive", record_version=version + 1).status_code == 200
    )
    assert owner.ok(owner.get(CHANNELS))["items"] == []
    assert len(owner.ok(owner.get(CHANNELS + "?include_archived=true"))["items"]) == 1


def test_archived_warehouse_rejected(owner: ErpUser):
    owner.ready()
    base = "/api/v1/inventory/warehouses"
    house = owner.create_doc(base, {"name": "舊倉"})
    assert owner.post(f"{base}/{house}/archive", record_version=1).status_code == 200
    res = owner.post(
        CHANNELS, {"kind": "website", "display_name": "官網", "default_warehouse_id": house}
    )
    assert error(res) == (409, "record_archived")
