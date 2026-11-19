"""綠界物流流程測試（Task 15）的輔助：官網（開放 API）的超商取貨訂單、綠界物流帳號與替身。

綠界一律用 `EcpayLogisticsStub.transport()`（`http.set_transport_for_tests`），不連外；fixture
`stub`、`web` 在 `conftest.py`。
"""

from typing import Any

from sqlalchemy import Engine, text

from src.modules.logistics import create_job
from src.modules.logistics.providers.ecpay.stub import (
    STUB_HASH_IV,
    STUB_HASH_KEY,
    STUB_MERCHANT_ID,
    EcpayLogisticsStub,
)
from src.platform import http
from tests.erp.developer.open_helpers import OpenUser, order_body
from tests.job_helpers import run_due_once

LOG = "/api/v1/logistics"
STORE = {"brand": "FAMIC2C", "store_id": "006598", "store_name": "替身全家門市"}


def ecpay_stub() -> EcpayLogisticsStub:
    """綠界替身，裝成對外連線的傳輸層。"""
    target = EcpayLogisticsStub()
    http.set_transport_for_tests(target.transport())
    return target


def web_shop(app: Any, engine: Engine) -> OpenUser:
    """已建立公司、官網與金鑰的 owner；商品 A001 有 100 件庫存。"""
    user = OpenUser(app, engine, "owner@example.com")
    user.ready_open()
    user.item("A001", qty_on_hand=100, price_cents=15000)
    return user


def ecpay_account(
    user: OpenUser,
    *,
    services: list[str] | None = None,
    credentials: bool = True,
    merchant: tuple[str, str, str] = (STUB_MERCHANT_ID, STUB_HASH_KEY, STUB_HASH_IV),
) -> str:
    """建立綠界物流帳號（測試環境、API、超商 C2C）並設定替身的憑證，回傳帳號 id。"""
    res = user.post(
        f"{LOG}/accounts",
        {
            "provider": "ecpay",
            "display_name": "綠界（替身）",
            "environment": "test",
            "connection": "api",
            "services": services or ["cvs_c2c"],
            "sender": {"name": "王小明", "phone": "0912345678"},
        },
    )
    assert res.status_code == 200, res.text
    account_id = str(res.json()["result"])
    if credentials:
        merchant_id, key, iv = merchant
        res = user.send(
            "PUT",
            f"{LOG}/accounts/{account_id}/credentials",
            {"values": {"merchant_id": merchant_id, "hash_key": key, "hash_iv": iv}},
        )
        assert res.status_code == 200, res.text
    return account_id


def cvs_order(user: OpenUser, external_order_id: str, **overrides: Any) -> str:
    """官網的超商取貨訂單（全家 C2C 門市），回傳平台訂單 id。"""
    body = order_body(
        external_order_id=external_order_id,
        fulfillment={"kind": "seller_cvs"},
        recipient={"name": "陳收件人", "phone": "0922333444", "cvs": dict(STORE)},
        **overrides,
    )
    res = user.create_order(body)
    assert res.status_code == 201, res.text
    return str(user.channel_row(external_order_id)["id"])


def batch(user: OpenUser, account_id: str, ids: list[str], **extra: Any) -> Any:
    body = {"channel_order_ids": ids, "logistics_account_id": account_id, "service": "cvs_c2c"}
    return user.post(f"{LOG}/consignments/batch", {**body, **extra})


def run_create_jobs(user: OpenUser) -> int:
    """執行到期的建立寄件單工作，直到沒有可執行的。"""
    total = 0
    while run_due_once(user.engine, user.app_settings, kind=create_job.KIND):
        total += 1
        assert total <= 200
    return total


def make_due(engine: Engine) -> None:
    """失敗等待重試的工作：讓它現在就可以執行（不等退避時間）。"""
    with engine.begin() as conn:
        conn.execute(text("UPDATE bg_job SET run_after = now() - interval '1 second'"))


def consignment(user: OpenUser, consignment_id: str) -> dict[str, Any]:
    [row] = user.rows("SELECT * FROM consignment WHERE id = :i", i=consignment_id)
    return row
