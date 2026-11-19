"""金絲雀密鑰掃描（細部設計 §5.17，子專案 5 Task 17）。

金絲雀字串 `CANARY` 當作 momo 供應商密碼、綠界 HashKey 與 HashIV；綠界替身回含它的錯誤、
連線拋含它的例外。實際產生的 API 金鑰（全文與 secret 部分）與 webhook 密鑰也是金絲雀，
webhook 接收端把收到的密鑰與簽章原樣放進回應本文（接收端回應的其他文字是給開發者看的
內容，只遮蔽這次請求用到的密鑰，所以接收端回的是實際的密鑰，不是固定的 CANARY 字串）。
跑完設定憑證、建寄件單失敗、貨態通知驗章失敗、webhook 投遞失敗、金鑰認證失敗之後：

- loguru 的全部輸出；
- 正式資料庫所有 `text`／`varchar`／`jsonb`（與文字陣列）欄位（以 `information_schema.columns`
  逐欄查詢）；
- 所有 API 回應本文（建立金鑰與端點當下那一次的 `reveal` 除外）

都找不到任何金絲雀。
"""

from collections.abc import Callable, Iterator

import httpx
import pytest
from fastapi.testclient import TestClient
from loguru import logger
from sqlalchemy import Engine, text

from src.modules.channels import dispatch
from src.modules.developer import delivery
from src.modules.logistics.providers.ecpay.stub import EcpayLogisticsStub
from src.platform import events, http, redact
from tests.erp.developer.helpers import DEV, HOOK_URL, PUBLIC_IP, run_jobs
from tests.erp.developer.open_helpers import OPEN, OpenUser
from tests.erp.einvoice.conftest import _einvoice_hooks, _simulated_provider  # noqa: F401
from tests.erp.logistics.ecpay_helpers import (
    LOG,
    batch,
    consignment,
    cvs_order,
    ecpay_account,
    make_due,
    run_create_jobs,
)
from tests.integrations.test_ssrf import fake_resolver
from tests.prod_helpers import CLOUD_MAIL, SITE

CANARY = "CANARY-7f3a9c-SECRET"
MERCHANT = "CNRY0001"
CHN = "/api/v1/channels"


@pytest.fixture
def app(make_prod_client: Callable[..., TestClient]) -> TestClient:
    return make_prod_client(deployment="cloud", mail=CLOUD_MAIL, public_url=SITE)


@pytest.fixture
def _public_dns() -> Iterator[None]:
    delivery.set_resolver_for_tests(fake_resolver(PUBLIC_IP))
    yield
    delivery.set_resolver_for_tests(None)


class World:
    """綠界替身與官網接收端共用一個對外傳輸層（依主機分流）。"""

    def __init__(self) -> None:
        self.stub = EcpayLogisticsStub()
        self.stub.add_merchant(MERCHANT, CANARY, CANARY)
        self.explode = False
        self.echo: list[str] = []

    def route(self, request: httpx.Request) -> httpx.Response:
        # webhook 以解析出的位址連線，主機名稱在 Host 標頭
        if request.headers.get("host") == "hooks.example.com":
            # 設定錯誤的接收端：把收到的密鑰與簽章原樣回傳，再回 500。回應本文只會遮蔽這次請求
            # 用到的密鑰（細部設計 §5.17）；接收端自己寫的其他文字是給開發者看的內容，照樣保留，
            # 所以這裡回傳的是實際的 webhook 密鑰（金絲雀），不是固定的 CANARY 字串
            signature = request.headers.get("erp-signature", "")
            return httpx.Response(500, text=f"echo {' '.join(self.echo)} {signature}")
        if self.explode:
            raise httpx.ConnectError(f"connection reset by {CANARY}", request=request)
        return self.stub.handle(request)


def _recorder(sink: list[tuple[str, str, str]]) -> Callable[[httpx.Response], None]:
    def record(response: httpx.Response) -> None:
        response.read()
        sink.append((response.request.method, response.request.url.path, response.text))

    return record


def _text_columns(engine: Engine) -> list[tuple[str, str]]:
    with engine.connect() as conn:
        return [
            (r.table_name, r.column_name)
            for r in conn.execute(
                text(
                    "SELECT c.table_name, c.column_name FROM information_schema.columns c "
                    "JOIN information_schema.tables t ON t.table_schema = c.table_schema "
                    "AND t.table_name = c.table_name AND t.table_type = 'BASE TABLE' "
                    "WHERE c.table_schema = 'public' AND (c.data_type IN "
                    "('text', 'character varying', 'jsonb', 'json') "
                    "OR c.udt_name IN ('_text', '_varchar')) ORDER BY 1, 2"
                )
            )
        ]


def _db_hits(engine: Engine, canaries: list[str]) -> list[tuple[str, str, str]]:
    hits = []
    with engine.connect() as conn:
        for table, column in _text_columns(engine):
            for canary in canaries:
                found = conn.execute(
                    text(
                        f'SELECT count(*) FROM "{table}" '
                        f'WHERE strpos(CAST("{column}" AS text), :c) > 0'
                    ),
                    {"c": canary},
                ).scalar_one()
                if found:
                    hits.append((table, column, canary[:6]))
    return hits


def _reveal(method: str, path: str) -> bool:
    return method == "POST" and path in (f"{DEV}/keys", f"{DEV}/webhooks")


def test_canary_never_leaks(app: TestClient, prod_engine: Engine, _public_dns: None) -> None:
    world = World()
    http.set_transport_for_tests(httpx.MockTransport(world.route))
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="DEBUG")
    responses: list[tuple[str, str, str]] = []
    try:
        user = OpenUser(app.app, prod_engine, "owner@example.com")
        for client in (user.client, user.api):
            client.event_hooks["response"].append(_recorder(responses))
        user.ready_open()
        user.item("A001", qty_on_hand=100, price_cents=15000)
        token = user.token
        secret = user.open_hook(HOOK_URL)
        world.echo = [secret]
        canaries = [CANARY, token, token.rsplit("_", 1)[1], secret]

        # 1. 設定憑證：momo 供應商密碼（欄位不齊時的 422 也不能回顯）、綠界 HashKey／HashIV
        momo = user.channel_account("momo_supplier", "momo 供應商")
        bad = user.connection_cmd(momo, "credentials", {"values": {"password": CANARY}})
        assert bad.status_code == 422
        ok = user.connection_cmd(
            momo,
            "credentials",
            {"values": {"vendor_code": "V0001", "password": CANARY, "otp_last3": "123"}},
        )
        assert ok.status_code == 200, ok.text
        account = ecpay_account(user, merchant=(MERCHANT, CANARY, CANARY))

        # 2. 建寄件單失敗：綠界拒絕（訊息含金絲雀）、連線拋含金絲雀的例外
        rejected, broken, fine = (cvs_order(user, f"W{n}") for n in (7001, 7002, 7003))
        world.stub.reject_next(f"拒絕：{CANARY}")
        assert batch(user, account, [rejected]).status_code == 200
        run_create_jobs(user)
        [failed] = user.rows("SELECT * FROM consignment WHERE channel_order_id = :c", c=rejected)
        assert failed["status"] == "failed" and redact.MASK in failed["last_error"]
        world.explode = True
        assert batch(user, account, [broken]).status_code == 200
        run_create_jobs(user)
        make_due(user.engine)
        run_create_jobs(user)
        [stuck] = user.rows("SELECT * FROM consignment WHERE channel_order_id = :c", c=broken)
        assert stuck["status"] == "requested" and stuck["last_error"]
        world.explode = False
        assert batch(user, account, [fine]).status_code == 200
        run_create_jobs(user)
        [created] = user.rows("SELECT * FROM consignment WHERE channel_order_id = :c", c=fine)
        assert created["status"] == "created"

        # 3. 貨態通知驗章失敗（表單帶著金絲雀）
        [acc] = user.rows("SELECT route_token FROM logistics_account WHERE id = :i", i=account)
        trade_no = consignment(user, created["id"])["merchant_trade_no"]
        form = world.stub.notify_form(MERCHANT, "2067", merchant_trade_no=trade_no)
        form["RtnMsg"] = CANARY
        form["CheckMacValue"] = "0" * 64
        hook = user.api.post(f"/api/hooks/ecpay_logistics/{acc['route_token']}", data=form)
        assert hook.status_code == 401
        responses.append(("POST", "/api/hooks", hook.text))

        # 4. webhook 投遞失敗（接收端回 500，本文含密鑰與簽章）
        events.consume(user.engine, dispatch.NAME, settings=user.app_settings)
        run_jobs(user.engine, user.app_settings)
        failures = user.rows("SELECT * FROM webhook_delivery WHERE status <> 'delivered'")
        assert failures and all(f["last_status_code"] == 500 for f in failures)
        assert all(redact.MASK in f["last_response_excerpt"] for f in failures)

        # 5. 金鑰認證失敗：錯一個字、只有 secret 部分、放在別的標頭
        broken_token = token[:-1] + ("A" if token[-1] != "A" else "B")
        for headers in (
            {"Authorization": f"Bearer {broken_token}"},
            {"Authorization": f"Bearer {token.rsplit('_', 1)[1]}"},
            {"Authorization": f"Token {token}"},
        ):
            res = user.api.get(f"{OPEN}/orders/W7001", headers=headers)
            assert res.status_code == 401

        # 讀取畫面：開發者頁、物流、通路
        for path in (
            f"{DEV}/summary",
            f"{DEV}/keys",
            f"{DEV}/webhooks",
            f"{DEV}/deliveries",
            f"{LOG}/accounts",
            f"{LOG}/consignments",
            f"{CHN}/accounts",
            f"{CHN}/orders",
        ):
            assert user.get(path).status_code == 200, path
    finally:
        logger.remove(sink)
        http.set_transport_for_tests(None)

    # 至少有一份回應是 reveal（證明金絲雀真的出現過），其他回應都不能有
    revealed = [r for r in responses if _reveal(r[0], r[1])]
    assert any(token in body for _, _, body in revealed)
    assert any(secret in body for _, _, body in revealed)
    leaked = [
        (method, path, canary[:6])
        for method, path, body in responses
        if not _reveal(method, path)
        for canary in canaries
        if canary in body
    ]
    assert leaked == []

    log_text = "\n".join(lines)
    assert lines
    assert [c[:6] for c in canaries if c in log_text] == []

    assert _db_hits(prod_engine, canaries) == []


def test_db_scan_finds_a_planted_canary(prod_engine: Engine, app: TestClient) -> None:
    """掃描本身有效：故意寫進一個文字欄位的金絲雀找得到（避免查詢寫錯而永遠通過）。"""
    OpenUser(app.app, prod_engine, "owner@example.com")
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE account SET display_name = :c WHERE email = 'owner@example.com'"),
            {"c": f"x{CANARY}x"},
        )
    assert ("account", "display_name", CANARY[:6]) in _db_hits(prod_engine, [CANARY])
