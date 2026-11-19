"""webhook 簽章（子專案 5 §5.12），與給官網工程師的範例
`frontend/src/modules/developer/docs/examples/verify.py` 相同：

- `Erp-Signature: t=<unix 秒>,v1=<hex>[,v1=<hex>]`；
- `v1 = HMAC-SHA256(密鑰, f"{t}." + 原始本文)` 的十六進位小寫；
- 輪換密鑰後 24 小時內新舊密鑰各簽一個 `v1`，接收端任一個對就通過；
- 驗證時拒絕與現在相差超過 `tolerance` 秒（預設 5 分鐘）的請求，以常數時間比較每一個 `v1`。
"""

import hashlib
import hmac
import re

TOLERANCE = 300
_HEX64 = re.compile(r"[0-9a-f]{64}", re.ASCII)
_DIGITS = re.compile(r"[0-9]+", re.ASCII)


def sign(secret: str, t: int, raw_body: bytes) -> str:
    message = f"{t}.".encode("ascii") + raw_body
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def signature_header(t: int, secrets: list[str], raw_body: bytes) -> str:
    if not secrets:
        raise ValueError("至少要有一把密鑰")
    return ",".join([f"t={t}", *(f"v1={sign(s, t, raw_body)}" for s in secrets)])


def verify(header: str, secret: str, raw_body: bytes, now: int, tolerance: int = TOLERANCE) -> bool:
    t: int | None = None
    signatures: list[str] = []
    for part in str(header).split(","):
        key, sep, value = part.partition("=")
        if not sep:
            continue
        key, value = key.strip(), value.strip()
        if key == "t" and _DIGITS.fullmatch(value):
            t = int(value)
        elif key == "v1" and _HEX64.fullmatch(value):
            signatures.append(value)
    if t is None or not signatures or abs(now - t) > tolerance:
        return False
    expected = sign(secret, t, raw_body)
    ok = False
    # 每個 v1 都比過，不提早結束
    for sig in signatures:
        if hmac.compare_digest(sig, expected):
            ok = True
    return ok
