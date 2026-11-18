"""綠界物流整合 API 的檢查碼（CheckMacValue，MD5）。

依綠界開發者文件「附錄／檢查碼機制說明」https://developers.ecpay.com.tw/7424.md（2026-11-19 查閱）：

1. 除 CheckMacValue 外的全部參數依名稱由 A 到 Z 排序（第一個字母相同時比第二個，以此類推），以
   `&` 串成 `名稱=值`；
2. 最前面加 `HashKey=<HashKey>&`，最後面加 `&HashIV=<HashIV>`；
3. 整串做 URL encode，結果要符合「URLEncode 轉換表」https://developers.ecpay.com.tw/7446.md
   的「.NET 編碼(ecpay)」欄：空白變 `+`，`-_.!*()` 不編碼，`~` 編成 `%7e`；
4. 轉小寫；5. MD5；6. 轉大寫。

排序不分大小寫：文件沒有寫明（範例的鍵分不分大小寫排出來都一樣），根據是綠界官方 PHP SDK
（ECPay/ECPay-API-Skill `scripts/SDK_PHP/src/Services/ArrayService.php` 的 `naturalSort` 以
`strcasecmp` 排鍵名），所以排序鍵用 casefold；`CollectionAmount` 排在 `CVSPaymentNo` 前面。
Python 的 `quote_plus` 不編碼 `~`（.NET 會），另外補上。
"""

import hashlib
import hmac
from collections.abc import Mapping
from urllib.parse import quote_plus

FIELD = "CheckMacValue"
# .NET UrlEncode 不編碼的符號（轉換表的「.NET 編碼(ecpay)」欄）
_DOTNET_SAFE = "-_.!*()"


def _encode(raw: str) -> str:
    return quote_plus(raw, safe=_DOTNET_SAFE).replace("~", "%7e")


def compute(params: Mapping[str, str], hash_key: str, hash_iv: str) -> str:
    """參數（不含 CheckMacValue；有也會略過）→ 大寫十六進位的 MD5 檢查碼。"""
    names = sorted((k for k in params if k != FIELD), key=str.casefold)
    joined = "&".join(f"{k}={params[k]}" for k in names)
    raw = f"HashKey={hash_key}&{joined}&HashIV={hash_iv}"
    return hashlib.md5(_encode(raw).lower().encode("utf-8")).hexdigest().upper()  # noqa: S324


def sign(params: Mapping[str, str], hash_key: str, hash_iv: str) -> dict[str, str]:
    """回傳加上 CheckMacValue 的新字典。"""
    out = {k: v for k, v in params.items() if k != FIELD}
    out[FIELD] = compute(out, hash_key, hash_iv)
    return out


def verify(params: Mapping[str, str], hash_key: str, hash_iv: str) -> bool:
    """`params` 帶的 CheckMacValue 是否正確（常數時間比較；大小寫不拘）。沒有帶時 False。"""
    given = params.get(FIELD)
    if not isinstance(given, str) or not given:
        return False
    expected = compute(params, hash_key, hash_iv)
    return hmac.compare_digest(expected.encode("ascii"), given.strip().upper().encode("utf-8"))
