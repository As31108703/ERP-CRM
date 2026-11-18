"""綠界回應代碼 → `ProviderError`（對外部規格的翻譯，Global Constraints 允許的對照表）。

綠界文件的「錯誤代碼一覽表」（https://developers.ecpay.com.tw/7954/）只列出 5070350、
1500047，完整清單要到廠商後台查（「因錯誤代碼一直在新增」）。下表每一筆都註明來源；
查不到的代碼一律 `rejected`，訊息帶綠界的原文（已遮蔽）與代碼。

- `TABLE`：`RtnCode` → （類別、白話說明）。
- `TransCode`（傳輸層）是另一個代碼空間，不查 `TABLE`：`TransCode != 1` 代表綠界沒有受理
  （加密、特店編號、格式錯誤），一律 `rejected`，代碼前加 `trans_`（`classify_transport`）。
- 開立時 RelateNumber 重複轉成 `code="duplicate_relate_number"`（Task 3 的送出工作把它當成
  「不知道開了沒」，下一次先查詢）。綠界文件沒有公開這個代碼；`provider.issue` 另外在任何
  `rejected` 之後以 RelateNumber 查一次，查得到就同樣回 `duplicate_relate_number`，不依賴
  這個代碼是否正確。
"""

from collections.abc import Sequence
from typing import Literal

from src.modules.einvoice.providers.base import ProviderError
from src.platform import http

DUPLICATE_RELATE_NUMBER = "duplicate_relate_number"
TRANSPORT_PREFIX = "trans_"
# B2B 開立的重複代碼文件同樣沒有公開，比照 B2C（Task 6）
ISSUE_PATHS = frozenset({"/B2CInvoice/Issue", "/B2BInvoice/Issue"})

TABLE: dict[str, tuple[Literal["retryable", "rejected"], str]] = {
    # 一般開立發票（7896）、統一編號檢核（32089）：統一編號檢查碼驗證失敗
    "1200125": ("rejected", "買方統一編號的檢查碼不正確。請確認統一編號後修改再重送。"),
    # 錯誤代碼一覽表（7954）：字軌與配號設定
    "5070350": (
        "rejected",
        "綠界沒有可用的發票號碼。請到綠界廠商後台的「字軌與配號設定」確認當期字軌已新增、"
        "已啟用，且號碼還沒用完。",
    ),
    "1500047": (
        "rejected",
        "綠界沒有可用的發票號碼。請到綠界廠商後台的「字軌與配號設定」確認當期字軌已新增、"
        "已啟用，且號碼還沒用完。",
    ),
    # 手機條碼驗證（7886）：財政部系統呼叫失敗（通常是維護中），稍後重試
    "9000001": ("retryable", "財政部的系統暫時無法使用（通常是維護中），系統會稍後重試。"),
    # 綠界官方 GitHub ECPay/ECPay-API-Skill guides/04-invoice-b2c.md（非開發者文件）：必填欄位遺漏
    "10000002": ("rejected", "送出的發票資料缺少必填欄位或格式不符。請確認買方與明細資料。"),
}

# 綠界官方 GitHub ECPay/ECPay-API-Skill guides/04-invoice-b2c.md：RelateNumber 重複
DUPLICATE_CODES = frozenset({"10000009"})
MSG_DUPLICATE = "這張發票先前已經送到綠界（自訂編號重複），系統會先查詢再決定。"
MSG_UNKNOWN = "加值中心回覆：{message}（代碼 {code}）。請確認資料，或聯絡綠界客服。"
MSG_TRANSPORT = (
    "綠界沒有受理這次請求：{message}（傳輸代碼 {code}）。請確認綠界的特店編號與金鑰，"
    "或聯絡綠界客服。"
)


def classify(path: str, code: str, raw_msg: str, *, secrets: Sequence[str] = ()) -> ProviderError:
    """綠界的 `RtnCode`（或 `TransCode`）與訊息 → `ProviderError`。訊息先遮蔽 `secrets`
    （金鑰、載具號碼）再截斷。"""
    code = str(code).strip()
    if path in ISSUE_PATHS and code in DUPLICATE_CODES:
        return ProviderError("rejected", DUPLICATE_RELATE_NUMBER, MSG_DUPLICATE)
    known = TABLE.get(code)
    if known is not None:
        kind, plain = known
        return ProviderError(kind, code, f"{plain}（代碼 {code}）")
    message = http.mask(str(raw_msg or "").strip(), secrets) or "沒有說明"
    return ProviderError("rejected", code, MSG_UNKNOWN.format(message=message, code=code))


def classify_transport(code: str, raw_msg: str, *, secrets: Sequence[str] = ()) -> ProviderError:
    """`TransCode != 1`：綠界沒有受理這次請求（不會開出），一律 `rejected`。"""
    code = str(code).strip()
    message = http.mask(str(raw_msg or "").strip(), secrets) or "沒有說明"
    return ProviderError(
        "rejected", f"{TRANSPORT_PREFIX}{code}", MSG_TRANSPORT.format(message=message, code=code)
    )
