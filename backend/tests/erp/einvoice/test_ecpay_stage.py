"""連綠界測試環境的整合測試（`ecpay_stage`，預設排除；手動執行）。

需要環境變數 `STAGE_ECPAY_MERCHANT_ID`、`STAGE_ECPAY_HASH_KEY`、`STAGE_ECPAY_HASH_IV`（使用者
自己的測試帳號，不寫進程式或版本庫），沒有時 skip：

    STAGE_ECPAY_MERCHANT_ID=… STAGE_ECPAY_HASH_KEY=… STAGE_ECPAY_HASH_IV=… \\
      uv run pytest -m ecpay_stage tests/erp/einvoice/test_ecpay_stage.py

除了開立再作廢，也順便確認文件沒寫清楚的幾件事（見 `b2c.py` 的「待以綠界測試環境確認」）：
0 元明細是否接受、以 RelateNumber 查詢的回應（開立時間）、RelateNumber 重複的代碼、
Revision 欄位、作廢原因的長度單位。
"""

import os
import uuid
from collections.abc import Iterator
from decimal import Decimal

import httpx
import pytest
from pydantic import SecretStr

from src.config.settings import Settings
from src.modules.einvoice import issuing
from src.modules.einvoice.periods import taipei_date
from src.modules.einvoice.providers.base import (
    IssueLine,
    IssueRequest,
    ProviderError,
    ProviderRef,
    VoidRequest,
)
from src.modules.einvoice.providers.ecpay.provider import EcpayProvider
from src.platform import http

pytestmark = pytest.mark.ecpay_stage

_ENV = ("STAGE_ECPAY_MERCHANT_ID", "STAGE_ECPAY_HASH_KEY", "STAGE_ECPAY_HASH_IV")


@pytest.fixture
def stage(prod_settings: Settings) -> Iterator[EcpayProvider]:
    values = [os.environ.get(name, "").strip() for name in _ENV]
    if not all(values):
        pytest.skip("沒有設定綠界測試帳號（STAGE_ECPAY_*）")
    merchant_id, hash_key, hash_iv = values
    # 只有這個手動測試開放真實連線，測試結束由 deny_transport 還原
    http.set_transport_for_tests(httpx.HTTPTransport())
    yield EcpayProvider(
        prod_settings,
        environment="test",
        merchant_id=merchant_id,
        hash_key=SecretStr(hash_key),
        hash_iv=SecretStr(hash_iv),
    )


def test_stage_issue_and_void(stage: EcpayProvider):
    relate = issuing.relate_number(uuid.uuid4())
    req = IssueRequest(
        relate_number=relate,
        kind="b2c",
        buyer_tax_id=None,
        buyer_name="測試買方",
        buyer_email="test@example.com",
        buyer_address=None,
        carrier_type="vendor",
        carrier_id=None,
        donate_npoban=None,
        print_mark=False,
        tax_type="1",
        zero_tax_reason=None,
        customs_clearance_mark=None,
        sales_amount=105,
        zero_tax_sales_amount=0,
        free_tax_sales_amount=0,
        tax_amount=0,
        total_amount=105,
        lines=[
            IssueLine(1, "測試商品", Decimal("1"), "個", Decimal("105.00"), 105, "1"),
            IssueLine(2, "贈品", Decimal("1"), "個", Decimal("0.00"), 0, "1"),
        ],
    )
    issued = stage.issue(req)
    assert len(issued.number) == 10 and len(issued.random_number) == 4
    found = stage.query(ProviderRef(relate_number=relate, kind="b2c", number=None, issued_on=None))
    assert found.found and found.number == issued.number and found.issued_at is not None
    with pytest.raises(ProviderError) as exc:
        stage.issue(req)
    assert exc.value.code == "duplicate_relate_number"
    stage.void(
        VoidRequest(
            relate_number=relate,
            kind="b2c",
            number=issued.number,
            issued_on=taipei_date(issued.issued_at),
            # 剛好 20 個中文字：確認 Reason String(20) 以字還是位元組計算
            reason="整合測試作廢原因剛好二十個中文字確認長度",
        )
    )
    after = stage.query(ProviderRef(relate_number=relate, kind="b2c", number=None, issued_on=None))
    assert after.voided is True
