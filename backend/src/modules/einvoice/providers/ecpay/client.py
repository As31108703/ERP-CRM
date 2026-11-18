"""綠界電子發票 API 的共用呼叫（加密的 JSON 信封、錯誤分類）。

開工查證（2026-11-17 查閱綠界開發者文件 developers.ecpay.com.tw，各頁的 `.md` 版本）：
- 測試介接資訊 https://developers.ecpay.com.tw/7849/ ：測試環境公開的 MerchantID 2000132、
  HashKey／HashIV（只出現在測試的加密範例）；測試環境開立後直接標為「已上傳」，不真的上傳
  財政部。
- 參數加密 https://developers.ecpay.com.tw/7958/ ：AES-128、CBC、PKCS7；先 URL encode 再加密，
  大寫或小寫的百分比編碼都可以；附加密範例（`test_ecpay_crypto.py` 逐字比對）。文件沒寫
  輸出編碼，範例是 Base64。
- URLEncode 轉換表 https://developers.ecpay.com.tw/38406/ ：.NET 的 UrlEncode（空白變 `+`、
  `-_.!*()` 不編碼）也可以；伺服器端會解碼，用 `quote_plus` 即可。
- 錯誤代碼一覽表 https://developers.ecpay.com.tw/7954/ ：只列 5070350、1500047，完整清單在
  廠商後台（見 `errors.py`）。
- 每支 API 的網址都是 `https://einvoice-stage.ecpay.com.tw`（測試）與
  `https://einvoice.ecpay.com.tw`（正式）加上 `/B2CInvoice/<動作>`，POST、
  `application/json`。
- 信封：`{MerchantID, RqHeader: {Timestamp}, Data}`；Timestamp 是 Unix 時間，10 分鐘內有效
  （主機要校時）；`Data` 裡也要再帶一次 MerchantID。回應：`{MerchantID, RpHeader: {Timestamp},
  TransCode, TransMsg, Data}`；`TransCode == 1` 只代表傳輸收到，結果看解密後的 `RtnCode`
  （`1` 成功；文件範例有時寫成字串 `"1"`，兩種都接受）。

與本計畫不同之處（文件為準）：
- 綠界官方 GitHub（ECPay/ECPay-API-Skill guides/04-invoice-b2c.md）說 B2C 發票的 `RqHeader`
  還要 `Revision: "3.0.0"`，開發者文件沒有列出；照官方 SDK 一起送（`REVISION`）。
- `TransCode != 1` 代表綠界沒有受理（例如加密錯誤），一律不會開出：以
  `errors.classify_transport` 分類為 `rejected`（不查 `RtnCode` 的對照表）。
"""

from collections.abc import Sequence
from typing import Any, Literal

from pydantic import SecretStr

from src.config.settings import Settings
from src.core import clock
from src.modules.einvoice.providers.base import ProviderError
from src.modules.einvoice.providers.ecpay import errors
from src.modules.einvoice.providers.ecpay.crypto import decrypt_data, encrypt_data
from src.platform import http

Environment = Literal["test", "live"]

BASE_URLS: dict[str, str] = {
    "test": "https://einvoice-stage.ecpay.com.tw",
    "live": "https://einvoice.ecpay.com.tw",
}
REVISION = "3.0.0"

MSG_CONNECT = "連不上綠界電子發票平台，系統會稍後重試。"
MSG_AMBIGUOUS = "已經送到綠界，但沒有收到確定的回應；系統會先查詢是否已完成，再決定是否重送。"
MSG_RETRY = "綠界這次沒有回應（{reason}），系統會稍後重試。"
MSG_HTTP = "綠界回應 HTTP {status}，沒有受理這次請求。請確認綠界的設定，或聯絡綠界客服。"


def _ok(value: Any) -> bool:
    return str(value).strip() == "1"


class EcpayClient:
    def __init__(
        self,
        settings: Settings,
        environment: Environment,
        merchant_id: str,
        hash_key: SecretStr,
        hash_iv: SecretStr,
    ) -> None:
        self.settings = settings
        self.environment = environment
        self.merchant_id = merchant_id
        self._hash_key = hash_key
        self._hash_iv = hash_iv
        self.base_url = settings.einvoice.ecpay_base_url_override or BASE_URLS[environment]

    def __repr__(self) -> str:
        return f"EcpayClient(environment={self.environment!r}, merchant_id={self.merchant_id!r})"

    def _secrets(self, extra: Sequence[str]) -> list[str]:
        return [self._hash_key.get_secret_value(), self._hash_iv.get_secret_value(), *extra]

    def _failure(self, write: bool, code: str, reason: str) -> ProviderError:
        """沒有確定結果：寫入類（開立、作廢、折讓）可能已經做了 → `ambiguous`；讀取類 →
        `retryable`。"""
        if write:
            return ProviderError("ambiguous", code, MSG_AMBIGUOUS)
        return ProviderError("retryable", code, MSG_RETRY.format(reason=reason))

    def call_raw(
        self, path: str, data: dict[str, Any], *, write: bool, secrets: Sequence[str] = ()
    ) -> dict[str, Any]:
        """送出並解開回應的 `Data`，不檢查 `RtnCode`（查詢要自己判斷「查無資料」）。
        連線、HTTP 與 `TransCode` 的錯誤拋 `ProviderError`。"""
        hidden = self._secrets(secrets)
        key, iv = hidden[0], hidden[1]
        body = {
            "MerchantID": self.merchant_id,
            "RqHeader": {"Timestamp": int(clock.utcnow().timestamp()), "Revision": REVISION},
            "Data": encrypt_data({"MerchantID": self.merchant_id, **data}, key, iv),
        }
        try:
            response = http.request(
                self.settings, "POST", f"{self.base_url}{path}", json=body, secrets=hidden
            )
        except http.OutboundError as exc:
            if exc.kind == "connect":
                raise ProviderError("retryable", "ecpay_connect", MSG_CONNECT) from None
            raise self._failure(write, f"ecpay_{exc.kind}", "逾時或連線中斷") from None
        if response.status >= 500 or response.status == 429:
            raise self._failure(write, f"http_{response.status}", f"HTTP {response.status}")
        if response.status != 200:
            raise ProviderError(
                "rejected", f"http_{response.status}", MSG_HTTP.format(status=response.status)
            )
        outer: Any = None
        try:
            outer = response.json()
        except ValueError:
            outer = None
        if not isinstance(outer, dict):
            raise self._failure(write, "ecpay_bad_response", "回應格式不正確")
        if not _ok(outer.get("TransCode")):
            raise errors.classify_transport(
                str(outer.get("TransCode")), str(outer.get("TransMsg") or ""), secrets=hidden
            )
        try:
            return decrypt_data(str(outer.get("Data") or ""), key, iv)
        except ValueError:
            raise self._failure(write, "ecpay_bad_response", "回應無法解開") from None

    def call(
        self, path: str, data: dict[str, Any], *, write: bool, secrets: Sequence[str] = ()
    ) -> dict[str, Any]:
        """送出；`RtnCode != 1` 時以 `errors.classify` 拋 `ProviderError`。"""
        result = self.call_raw(path, data, write=write, secrets=secrets)
        if not _ok(result.get("RtnCode")):
            raise self.classify(path, result, secrets)
        return result

    def classify(
        self, path: str, result: dict[str, Any], secrets: Sequence[str] = ()
    ) -> ProviderError:
        return errors.classify(
            path,
            str(result.get("RtnCode")),
            str(result.get("RtnMsg") or ""),
            secrets=self._secrets(secrets),
        )
