"""連綠界物流測試環境的整合測試（`ecpay_stage`，預設排除；手動執行）。

需要環境變數 `ECPAY_LOGISTICS_STAGE_MERCHANT_ID`、`ECPAY_LOGISTICS_STAGE_HASH_KEY`、
`ECPAY_LOGISTICS_STAGE_HASH_IV`（C2C 的測試特店；綠界在「測試介接資訊」
https://developers.ecpay.com.tw/7398.md 公開了一組，不寫進程式或版本庫），沒有時 skip：

    ECPAY_LOGISTICS_STAGE_MERCHANT_ID=… ECPAY_LOGISTICS_STAGE_HASH_KEY=… \\
      ECPAY_LOGISTICS_STAGE_HASH_IV=… \\
      uv run pytest -m ecpay_stage tests/integrations/test_ecpay_logistics_stage.py

順便確認文件沒寫清楚的事（結果請記進報告）：建單回應的格式、查詢回應的檢查碼能否以同一套算法
驗過、查無資料時的回應、重複 MerchantTradeNo 的訊息。測試環境沒有貨態通知（/7420.md 第 3 點），
`ServerReplyURL` 用不會被呼叫的範例網址。
"""

import os
import uuid
from collections.abc import Iterator

import httpx
import pytest
from pydantic import SecretStr

from src.config.settings import Settings
from src.modules.logistics.adapters.base import ConsignmentIn
from src.modules.logistics.providers.ecpay.adapter import (
    EcpayAccount,
    EcpayLogisticsAdapter,
    merchant_trade_no_for,
)
from src.modules.logistics.providers.ecpay.client import EcpayLogisticsError
from src.platform import http

pytestmark = pytest.mark.ecpay_stage

_ENV = (
    "ECPAY_LOGISTICS_STAGE_MERCHANT_ID",
    "ECPAY_LOGISTICS_STAGE_HASH_KEY",
    "ECPAY_LOGISTICS_STAGE_HASH_IV",
)
# 綠界文件的測試門市（/8809.md 注意事項第 4 點）
FAMILY_STAGE_STORE = "006598"


@pytest.fixture
def stage(prod_settings: Settings) -> Iterator[tuple[EcpayLogisticsAdapter, EcpayAccount]]:
    values = [os.environ.get(name, "").strip() for name in _ENV]
    if not all(values):
        pytest.skip("沒有設定綠界物流測試帳號（ECPAY_LOGISTICS_STAGE_*）")
    merchant_id, key, iv = values
    settings = prod_settings.model_copy(
        update={"app": prod_settings.app.model_copy(update={"public_url": "https://example.com"})}
    )
    # 只有這個手動測試開放真實連線，測試結束由 deny_transport 還原
    http.set_transport_for_tests(httpx.HTTPTransport())
    account = EcpayAccount(
        id=uuid.uuid4(),
        environment="test",
        merchant_id=merchant_id,
        hash_key=SecretStr(key),
        hash_iv=SecretStr(iv),
        route_token="stage" + "0" * 27,
        sender={"name": "測試寄件", "phone": "0912345678"},
    )
    yield EcpayLogisticsAdapter(settings), account


def test_stage_create_and_query(stage: tuple[EcpayLogisticsAdapter, EcpayAccount]):
    adapter, account = stage
    c = ConsignmentIn(
        merchant_trade_no=merchant_trade_no_for(uuid.uuid4()),
        service="cvs_c2c",
        sub_type="FAMIC2C",
        receiver_name="測試收件",
        receiver_phone="0987654321",
        receiver_address=None,
        cvs_store_id=FAMILY_STAGE_STORE,
        goods_amount=100,
        cod_amount=None,
        goods_name="測試商品",
    )
    created = adapter.create(account, c)
    assert created.provider_ref
    assert created.cvs_payment_no

    found = adapter.query(account, c.merchant_trade_no)
    assert found is not None
    assert found.provider_ref == created.provider_ref

    assert adapter.query(account, merchant_trade_no_for(uuid.uuid4())) is None

    with pytest.raises(EcpayLogisticsError) as again:
        adapter.create(account, c)
    assert again.value.kind == "rejected"
