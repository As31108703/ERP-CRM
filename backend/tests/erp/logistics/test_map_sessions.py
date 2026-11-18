"""正式模式的超商選店（Task 15）：開放 API 建立一次性連結 → 自動送出到綠界電子地圖 → 綠界導回
→ 302 回官網；規則（網域、綠界帳號、權限範圍）。"""

import html
import re
from urllib.parse import parse_qs, urlsplit

import httpx

from src.modules.logistics.providers.ecpay import checkmac
from src.modules.logistics.providers.ecpay.stub import (
    STUB_HASH_IV,
    STUB_HASH_KEY,
    EcpayLogisticsStub,
)
from tests.erp.developer.helpers import DEV
from tests.erp.developer.open_helpers import OpenUser
from tests.erp.logistics.ecpay_helpers import ecpay_account

SITE = "https://erp.example.test"
STAGE_MAP = "https://logistics-stage.ecpay.com.tw/Express/map"


def _key(user: OpenUser, scopes: list[str], hosts: list[str]) -> str:
    res = user.post(
        f"{DEV}/keys", {"name": "官網選店", "scopes": scopes, "return_url_hosts": hosts}
    )
    assert res.status_code == 200, res.text
    return str(res.json()["reveal"]["key"])


def _form(page: str) -> tuple[str, dict[str, str]]:
    action = html.unescape(re.search(r'<form[^>]*action="([^"]*)"', page).group(1))  # type: ignore[union-attr]
    fields = {
        html.unescape(k): html.unescape(v)
        for k, v in re.findall(r'name="([^"]*)" value="([^"]*)"', page)
    }
    return action, fields


def _path(url: str) -> str:
    assert url.startswith(SITE), url
    return url[len(SITE) :]


def test_open_api_map_flow(web: OpenUser, stub: EcpayLogisticsStub) -> None:
    account = ecpay_account(web)
    token = _key(web, ["logistics:cvs_map"], ["shop.example.com"])
    res = web.api_post(
        "/cvs-map-sessions",
        {"sub_type": "FAMIC2C", "return_url": "https://shop.example.com/cvs?cart=7#/ship"},
        token=token,
    )
    assert res.status_code == 201, res.text
    out = res.json()
    assert out["url"].startswith(f"{SITE}/api/hooks/cvs-map/")
    assert out["expires_at"]
    [stored] = web.rows("SELECT * FROM cvs_map_session")
    raw_token = out["url"].rsplit("/", 1)[1]
    assert raw_token.encode() not in bytes(stored["token_hash"])
    assert str(stored["logistics_account_id"]) == account

    # GET：自動送出到綠界電子地圖的表單（不能放在 iframe、只允許送到綠界）
    page = web.api.get(_path(out["url"]))
    assert page.status_code == 200, page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert (
        "form-action https://logistics-stage.ecpay.com.tw"
        in page.headers["content-security-policy"]
    )
    action, fields = _form(page.text)
    assert action == STAGE_MAP
    assert fields["LogisticsSubType"] == "FAMIC2C"
    assert fields["ServerReplyURL"] == f"{out['url']}/reply"
    assert checkmac.verify(fields, STUB_HASH_KEY, STUB_HASH_IV)

    # 替身（綠界）以固定門市 POST 回 ServerReplyURL
    reply_page = stub.handle(httpx.Request("POST", action, data=fields)).text
    reply_action, reply = _form(reply_page)
    assert reply_action == fields["ServerReplyURL"]
    back = web.api.post(_path(reply_action), data=reply, follow_redirects=False)
    assert back.status_code == 302, back.text
    location = back.headers["location"]
    assert location.startswith("https://shop.example.com/cvs?cart=7&store_id=006598")
    assert location.endswith("#/ship")
    query = parse_qs(urlsplit(location).query)
    assert query["store_name"] == ["替身全家門市"]
    assert query["brand"] == ["FAMIC2C"]
    assert query["session"] == [str(stored["id"])]
    [used] = web.rows("SELECT used_at, store FROM cvs_map_session")
    assert used["used_at"] is not None and used["store"]["store_id"] == "006598"

    # 再用一次 → 410
    again = web.api.post(_path(reply_action), data=reply, follow_redirects=False)
    assert again.status_code == 410
    assert "這個選店連結已經過期，請回到原網站重新選擇" in again.text
    assert web.api.get(_path(out["url"])).status_code == 410


def test_reply_must_match_session(web: OpenUser, stub: EcpayLogisticsStub) -> None:
    ecpay_account(web)
    token = _key(web, ["logistics:cvs_map"], ["shop.example.com"])
    out = web.api_post(
        "/cvs-map-sessions",
        {"sub_type": "UNIMARTC2C", "return_url": "https://shop.example.com/cvs"},
        token=token,
    ).json()
    reply = {
        "MerchantID": "SOMEONEELSE",
        "LogisticsSubType": "UNIMARTC2C",
        "CVSStoreID": "131386",
        "CVSStoreName": "假門市",
    }
    bad = web.api.post(_path(out["url"]) + "/reply", data=reply, follow_redirects=False)
    assert bad.status_code == 422
    # 沒有標記已用：正確的回傳仍可以用
    [row] = web.rows("SELECT used_at FROM cvs_map_session")
    assert row["used_at"] is None


def test_rules(web: OpenUser, stub: EcpayLogisticsStub) -> None:
    token = _key(web, ["logistics:cvs_map"], ["shop.example.com"])
    body = {"sub_type": "FAMIC2C", "return_url": "https://shop.example.com/cvs"}
    # 公司沒有綠界帳號 → 409
    res = web.api_post("/cvs-map-sessions", body, token=token)
    assert (res.status_code, res.json()["error"]["code"]) == (409, "logistics_not_configured")
    ecpay_account(web)
    # 網域不在名單 → 422
    res = web.api_post(
        "/cvs-map-sessions", {**body, "return_url": "https://evil.example.com/cvs"}, token=token
    )
    assert (res.status_code, res.json()["error"]["code"]) == (422, "return_url_not_allowed")
    # 缺 scope → 403
    other = _key(web, ["orders:read"], ["shop.example.com"])
    res = web.api_post("/cvs-map-sessions", body, token=other)
    assert (res.status_code, res.json()["error"]["code"]) == (403, "scope_missing")
    # 沒有開放的超商類型 → 422
    res = web.api_post("/cvs-map-sessions", {**body, "sub_type": "UNIMARTFREEZE"}, token=token)
    assert (res.status_code, res.json()["error"]["code"]) == (422, "sub_type_invalid")
    assert web.api_post("/cvs-map-sessions", body, token=token).status_code == 201
    doc = web.api.get("/api/open/v1/openapi.json").json()
    assert doc["paths"]["/cvs-map-sessions"]["post"]["security"] == [
        {"ApiKey": ["logistics:cvs_map"]}
    ]
