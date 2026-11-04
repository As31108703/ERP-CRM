"""商品編號與條碼的正規化（藍圖 #55）：門市銷售匯入、搬遷匯入與平台貨號比對都用同一組函式，
「對得上」的定義完全相同。只做通用機械正規化，不維護任何別名或對照表。"""

import unicodedata

from src.core.text import digits_only


def normalize_code(s: str) -> str:
    """Unicode NFKC、去除前後空白、`casefold()`。"""
    return unicodedata.normalize("NFKC", s).strip().casefold()


def normalize_barcode(s: str) -> str:
    """NFKC 後只留數字。"""
    return digits_only(s)
