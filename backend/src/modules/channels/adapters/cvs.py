"""超商品牌（產品常數，Task 9 修正輪 M2）：平台報表的配送方式裡出現的超商品牌 → 統一訂單的
`cvs_*` 物流業者。蝦皮、momo 商店、PChome 24h 共用這一份；新增品牌寫法只改這裡並補測試。

比對方式是通用的機械正規化（NFKC＋casefold 後的子字串），不是逐值的別名表。
"""

import unicodedata

# 品牌字樣（NFKC＋casefold 後）→ 物流業者。7-11 與 7-ELEVEN 是同一品牌的兩種寫法。
CVS_BRANDS: tuple[tuple[str, str], ...] = (
    ("7-eleven", "cvs_711"),
    ("7-11", "cvs_711"),
    ("全家", "cvs_family"),
    ("萊爾富", "cvs_hilife"),
    ("ok mart", "cvs_ok"),
)
# 超商物流業者代碼 → 畫面上的品牌名稱（物流的託運單句子、物流業者清單共用這一份）
CVS_LABELS: dict[str, str] = {
    "cvs_711": "7-ELEVEN",
    "cvs_family": "全家",
    "cvs_hilife": "萊爾富",
    "cvs_ok": "OK超商",
}
# 配送方式是超商取貨、但沒寫品牌時的字樣
CVS_WORDS: tuple[str, ...] = ("超商", "超取")


def fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def cvs_carrier(text: str) -> str | None:
    """配送方式裡的超商品牌 → `cvs_*`；沒有時 None。"""
    folded = fold(text)
    return next((carrier for brand, carrier in CVS_BRANDS if brand in folded), None)


def is_cvs(text: str) -> bool:
    """配送方式是超商取貨（有品牌或有超商字樣）。"""
    folded = fold(text)
    return cvs_carrier(folded) is not None or any(w in folded for w in CVS_WORDS)
