"""表頭辨識與正規化（細部設計 §5.18 第 4 項）。

只有機械式的規則（NFKC、casefold、空白折疊、去掉必填記號），沒有別名表、沒有相似度猜測。
"""

import hashlib
import re
import unicodedata

from src.platform.fileimport.values import parse_number

# 自動找表頭時只看前幾列
HEADER_SCAN_ROWS = 20
_SPACES = re.compile(r"\s+")


def normalize_header(s: str) -> str:
    """NFKC（全形轉半形）、去掉「＊」「*」、casefold、去頭尾空白並把連續空白折成一個。"""
    text = unicodedata.normalize("NFKC", s).replace("*", "")
    return _SPACES.sub(" ", text.casefold()).strip()


def _trimmed(headers: list[str]) -> list[str]:
    out = [normalize_header(h) for h in headers]
    while out and out[-1] == "":
        out.pop()
    return out


def header_hash(headers: list[str]) -> str:
    """正規化後以 `\\x1f` 連接的 sha256（結尾的空白欄不計）。"""
    return hashlib.sha256("\x1f".join(_trimmed(headers)).encode("utf-8")).hexdigest()


def find_header_row(rows: list[list[str]]) -> int:
    """前 20 列中非空儲存格最多、且沒有數字型儲存格的第一列；都不符合時為 0。"""
    best, best_count = 0, 0
    for index, row in enumerate(rows[:HEADER_SCAN_ROWS]):
        cells = [c for c in row if c.strip()]
        if any(parse_number(c) is not None for c in cells):
            continue
        if len(cells) > best_count:
            best, best_count = index, len(cells)
    return best
