"""驗證 ERP webhook 簽章（Python 3.9 以上，只用標準函式庫）。

Erp-Signature 標頭的格式是 ``t=<unix 秒>,v1=<hex>[,v1=<hex>]``；
v1 = HMAC-SHA256(密鑰, f"{t}.{原始本文}") 的十六進位小寫。
輪換密鑰後 24 小時內會有兩個 v1，任一個對就算通過。
請用「收到的原始本文」（bytes）驗證，不要先解析 JSON 再重新產生。

用法（Flask）::

    @app.post("/erp-webhook")
    def erp_webhook():
        ok = verify_erp_signature(
            request.headers.get("Erp-Signature", ""),
            os.environ["ERP_WEBHOOK_SECRET"],
            request.get_data(),
            int(time.time()),
        )
        if not ok:
            return "", 400
        # 以 Erp-Event-Id 去重；以 data.order.version 丟棄較舊的事件
        return "", 200
"""

import hashlib
import hmac
import re

_HEX64 = re.compile(r"[0-9a-f]{64}")
_DIGITS = re.compile(r"[0-9]+")


def verify_erp_signature(header: str, secret: str, raw_body: bytes, now: int, tolerance: int = 300) -> bool:
    t = None
    signatures = []
    for part in str(header).split(","):
        key, sep, value = part.partition("=")
        if not sep:
            continue
        key, value = key.strip(), value.strip()
        if key == "t" and _DIGITS.fullmatch(value):
            t = int(value)
        elif key == "v1" and _HEX64.fullmatch(value):
            signatures.append(value)
    if t is None or not signatures:
        return False
    # 拒絕與現在相差超過 5 分鐘的請求（防重放）
    if abs(now - t) > tolerance:
        return False
    if isinstance(raw_body, str):
        raw_body = raw_body.encode("utf-8")
    expected = hmac.new(secret.encode("utf-8"), f"{t}.".encode("ascii") + raw_body, hashlib.sha256).hexdigest()
    # 常數時間比較；每個 v1 都比過，不提早結束
    ok = False
    for sig in signatures:
        if hmac.compare_digest(sig, expected):
            ok = True
    return ok
