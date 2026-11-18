"""綠界物流整合 API 的共用呼叫（表單＋CheckMacValue、回應解析、錯誤分類）。

開工查證（2026-11-19，developers.ecpay.com.tw 各頁的 `.md` 版本；詳見 Task 13 報告）：
- 選用舊版「物流整合 API」：新版「全方位物流服務」（`/Express/v2/`，JSON＋AES）的建單一定要先經過
  綠界的物流選擇頁（暫存訂單 → 消費者在綠界頁面選店 → 成立），不能用已經選好的門市在背景批次
  建單（官方 GitHub ECPay/ECPay-API-Skill guides/07-logistics-allinone.md；公開文件沒有直接建單的
  端點）。舊版涵蓋 C2C 與 B2C 的選店、建單、列印、貨態通知與查詢。
- 主機：測試 `https://logistics-stage.ecpay.com.tw`、正式 `https://logistics.ecpay.com.tw`；只接受
  https（443）、POST、`application/x-www-form-urlencoded`（介接注意事項 /7400.md）。呼叫太快會回
  HTTP 403，要等 30 分鐘（同頁第 10 點）→ 當成可重試。
- 建單 `/Express/Create`（/8809.md）：成功回 `1|MerchantID=…&AllPayLogisticsID=…&CheckMacValue=…`，
  失敗回 `0|錯誤訊息`。官方 PHP SDK 以 `PostWithCmvStrResponseService` 讀它（不驗檢查碼）。
- 查詢 `/Helper/QueryLogisticsTradeInfo/V5`（/7418.md）：`TimeStamp`（Unix 時間，3 分鐘內有效）
  必填；回應是 `名稱=值&…`，官方 SDK 以 `VerifiedEncodedStrResponse`（`+` 先換成 `%2B` 再
  `parse_str`，並驗檢查碼）讀它，這裡照做。
- 綠界回的錯誤訊息只帶白話與遮蔽過的原文（`http.mask`：金鑰與這次請求的個資），截斷到 512 字，
  不寫進日誌。
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal
from urllib.parse import unquote

from pydantic import SecretStr

from src.config.settings import Settings
from src.modules.logistics.providers.ecpay import checkmac
from src.platform import http, redact

Environment = Literal["test", "live"]
ErrorKind = Literal["rejected", "ambiguous", "retryable"]

BASE_URLS: dict[str, str] = {
    "test": "https://logistics-stage.ecpay.com.tw",
    "live": "https://logistics.ecpay.com.tw",
}
CREATE = "/Express/Create"
MAP = "/Express/map"
QUERY = "/Helper/QueryLogisticsTradeInfo/V5"

MSG_CONNECT = "連不上綠界物流，系統會稍後重試。"
MSG_AMBIGUOUS = "已經送到綠界物流，但沒有收到確定的回應；系統會先查詢是否已建立，再決定是否重送。"
MSG_RETRY = "綠界物流這次沒有回應（{reason}），系統會稍後重試。"
MSG_THROTTLED = "呼叫綠界物流太頻繁，綠界要求暫停一段時間；系統會稍後重試。"
MSG_HTTP = "綠界物流回應 HTTP {status}，沒有受理這次請求。請確認物流帳號的設定，或聯絡綠界客服。"
MSG_REJECTED = "綠界物流沒有受理：{message}"
# 看不懂的回應（不是 `1|…`、`0|…` 或帶檢查碼的查詢結果）
UNREADABLE = "ecpay_unreadable"
MSG_CHECKMAC = "綠界物流回應的檢查碼不符。請確認物流帳號的特店編號、HashKey 與 HashIV。"
# 個資至少這麼長才遮蔽（太短會把一般文字也換掉）
_PII_MIN = 2


class EcpayLogisticsError(Exception):
    """呼叫綠界物流失敗。`kind`：`rejected`（綠界明確拒絕，不會成立）、`ambiguous`（寫入類送出後
    沒有確定結果，下一次先查詢）、`retryable`（沒有送達或讀取類失敗，稍後重試）。訊息已遮蔽。"""

    def __init__(self, kind: ErrorKind, code: str, message: str) -> None:
        super().__init__(message)
        self.kind: ErrorKind = kind
        self.code = code
        self.message = message


def parse_pairs(text: str) -> dict[str, str]:
    """`名稱=值&名稱=值` → 字典。值以 `unquote` 解碼（`+` 保持原字，與官方 SDK 相同）、
    去前後空白。"""
    out: dict[str, str] = {}
    for part in text.strip().split("&"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        out[unquote(name.strip())] = unquote(value).strip()
    return out


class EcpayLogisticsClient:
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
        override = settings.integrations.ecpay_logistics_base_url_override
        self.base_url = override or BASE_URLS[environment]

    def __repr__(self) -> str:
        return (
            f"EcpayLogisticsClient(environment={self.environment!r}, "
            f"merchant_id={self.merchant_id!r})"
        )

    def url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def secrets(self, extra: Sequence[str] = ()) -> list[str]:
        return [self._hash_key.get_secret_value(), self._hash_iv.get_secret_value(), *extra]

    def sign(self, params: Mapping[str, str]) -> dict[str, str]:
        """帶上 MerchantID 並簽上檢查碼（自動送出的表單也用這個）。"""
        return checkmac.sign(
            {"MerchantID": self.merchant_id, **params},
            self._hash_key.get_secret_value(),
            self._hash_iv.get_secret_value(),
        )

    def verify(self, params: Mapping[str, str]) -> bool:
        return checkmac.verify(
            params, self._hash_key.get_secret_value(), self._hash_iv.get_secret_value()
        )

    def mask(self, text: str, extra: Sequence[str] = ()) -> str:
        """遮蔽金鑰與 `extra`（個資）。`redact` 只遮 4 字以上的值，中文姓名常只有 2、3 個字，
        這裡先把個資逐一換掉（長的先換）。"""
        for value in sorted({p for p in extra if len(p) >= _PII_MIN}, key=len, reverse=True):
            text = text.replace(value, redact.MASK)
        return http.mask(text, self.secrets(extra))

    def post(
        self, path: str, params: Mapping[str, str], *, write: bool, pii: Sequence[str] = ()
    ) -> str:
        """送出簽好的表單，回傳本文文字（HTTP 200）。連線、HTTP 錯誤拋 `EcpayLogisticsError`。
        `pii`：這次請求帶的個資（收件人姓名、電話…），錯誤訊息裡一併遮蔽。"""
        hidden = self.secrets(pii)
        try:
            response = http.request(
                self.settings, "POST", self.url(path), form=self.sign(params), secrets=hidden
            )
        except http.OutboundError as exc:
            if exc.kind == "connect":
                raise EcpayLogisticsError("retryable", "ecpay_connect", MSG_CONNECT) from None
            raise self._unknown(write, f"ecpay_{exc.kind}", "逾時或連線中斷") from None
        if response.status == 403:
            raise EcpayLogisticsError("retryable", "http_403", MSG_THROTTLED)
        if response.status >= 500 or response.status == 429:
            raise self._unknown(write, f"http_{response.status}", f"HTTP {response.status}")
        if response.status != 200:
            raise EcpayLogisticsError(
                "rejected", f"http_{response.status}", MSG_HTTP.format(status=response.status)
            )
        return response.body.decode("utf-8", errors="replace")

    def _unknown(self, write: bool, code: str, reason: str) -> EcpayLogisticsError:
        if write:
            return EcpayLogisticsError("ambiguous", code, MSG_AMBIGUOUS)
        return EcpayLogisticsError("retryable", code, MSG_RETRY.format(reason=reason))

    def rejected(self, raw: str, pii: Sequence[str] = ()) -> EcpayLogisticsError:
        """綠界的錯誤原文 → `rejected`（遮蔽金鑰與個資、截斷）。"""
        text = raw.strip() or "（沒有說明）"
        return EcpayLogisticsError(
            "rejected", "ecpay_rejected", self.mask(MSG_REJECTED.format(message=text), pii)
        )

    def pipe(self, text: str, *, pii: Sequence[str] = ()) -> dict[str, str]:
        """建單的回應：`1|名稱=值&…` → 字典；只有 `0|訊息` 才是綠界明確拒絕（`rejected`）。
        其他看不懂的本文（維護頁、WAF 頁、被截斷）不知道綠界有沒有成立 → `ambiguous`，
        下一次先查詢。"""
        head, sep, rest = text.strip().partition("|")
        if sep and head.strip() == "1":
            return parse_pairs(rest)
        if sep and head.strip() == "0":
            raise self.rejected(rest, pii)
        raise EcpayLogisticsError("ambiguous", UNREADABLE, MSG_AMBIGUOUS)

    def verified_pairs(self, text: str) -> dict[str, Any]:
        """查詢的回應：`名稱=值&…`（帶 CheckMacValue）→ 字典。`0|訊息` → `rejected`（呼叫端當成
        查無資料）；其他沒有檢查碼的本文 → `retryable`（不能當成查無資料）；檢查碼不符 →
        `rejected`（`checkmac_mismatch`）。"""
        head, sep, rest = text.strip().partition("|")
        if sep and head.strip() == "0":
            raise self.rejected(rest)
        pairs = parse_pairs(text)
        if checkmac.FIELD not in pairs:
            raise EcpayLogisticsError(
                "retryable", UNREADABLE, MSG_RETRY.format(reason="回應格式看不懂")
            )
        if not self.verify(pairs):
            raise EcpayLogisticsError("rejected", "checkmac_mismatch", MSG_CHECKMAC)
        return pairs
