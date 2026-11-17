"""從經濟部《商業會計項目表》官方 PDF 抽取 `code,name,level`（只在開發時執行）。

用法（不加入執行期依賴）：
    uv run --with pypdf python scripts/extract_coa.py <官方 PDF> <輸出 CSV>

來源網址與抽取日期記在 `src/modules/erp/accounting/coa/official/README.md`。

抽取方式：pypdf 的 layout 模式保留欄位位置。代碼欄（一至四級）是行首的數字（二級可能是
「11-12」這種範圍，跨兩行時寫成「11-」與下一行的「12」）；名稱是代碼後面到英文名稱之前的
中文。名稱太長時會折到下一行，折行的起點與名稱欄對齊，接在後面（換頁也一樣）。名稱內不含
空白（PDF 為了對齊插入的空白一律去掉）。抽完再用不依版面的純文字模式做粗略核對：代碼要依序
出現、名稱的字要依序出現在代碼之後的一段文字中，否則中止；代碼重複也中止。名稱不是緊接在
代碼後面的列（折行、換頁）只列出來，要人工對照 PDF——這個核對擋得住大部分抽錯，但不是逐字
證明，名稱正確與否以人工對照為準。
"""

import csv
import re
import sys
from pathlib import Path

from pypdf import PdfReader

CODE_LINE = re.compile(r"^(\s*)(\d{1,3}[0-9A-Z]?(?:-\s*\d{0,3})?)(\s+)(\S.*)$")
ASCII_WORD = re.compile(r"[A-Za-z]")
HEADER = ("一級", "項目")
CJK = re.compile(r"[㐀-鿿（-～—－、（）]")


def _name_part(text: str) -> str:
    """名稱欄的文字：到英文名稱（第一個英文字母）為止，或遇到很寬的空白（說明欄）為止。"""
    match = ASCII_WORD.search(text)
    part = text[: match.start()] if match else text
    # 很寬的空白後面是說明欄；但 PDF 有時把名稱中的破折號排到很右邊，那一段保留
    chunks = re.split(r"\s{8,}", part)
    part = chunks[0] + "".join(c for c in chunks[1:] if re.fullmatch(r"[—－]\s*", c))
    return re.sub(r"\s+", "", part)


def _page_name_col(lines: list[str]) -> int | None:
    """這一頁名稱欄的起點：代碼行名稱起點最常見的位置（各頁版面略有不同）。"""
    starts: dict[int, int] = {}
    for line in lines:
        match = CODE_LINE.match(line)
        if match and CJK.match(match.group(4)):
            col = len(match.group(1)) + len(match.group(2)) + len(match.group(3))
            starts[col] = starts.get(col, 0) + 1
    return max(starts, key=lambda c: starts[c]) if starts else None


def _near(a: int, b: int | None) -> bool:
    return b is not None and abs(a - b) <= 3


def extract(pdf: Path) -> list[tuple[str, str, int]]:
    reader = PdfReader(str(pdf))
    rows: list[list[str]] = []  # [code, name]
    pending_range: list[str] | None = None
    for page in reader.pages:
        lines = page.extract_text(extraction_mode="layout").splitlines()
        page_col = _page_name_col(lines)
        for line in lines:
            stripped = line.strip()
            if (
                not stripped
                or stripped.startswith(HEADER)
                or stripped.isdigit()
                and len(line) - len(line.lstrip()) > 40
            ):
                continue
            dash = re.match(r"^\s*-\s*(\d{1,3})\b", line)
            if dash and rows and "-" not in rows[-1][0]:
                # 範圍代碼的後半寫在下一行（「139」的下一行「-146」）
                rows[-1][0] += "-" + dash.group(1)
                continue
            tail = re.match(r"^(\s*)(\d{1,3})(\s*)(.*)$", line)
            if pending_range is not None and tail:
                # 範圍代碼的後半（「11-」的下一行「12」、「611-」的下一行「613」）
                pending_range[0] += tail.group(2)
                pending_range = None
                rest = tail.group(4)
                start = len(line) - len(rest)
                if rest and CJK.match(rest) and _near(start, page_col):
                    rows[-1][1] += _name_part(rest)
                continue
            match = CODE_LINE.match(line)
            if match and CJK.match(match.group(4)):
                code = match.group(2).replace(" ", "")
                rows.append([code, _name_part(match.group(4))])
                pending_range = rows[-1] if code.endswith("-") else None
                continue
            if not rows:
                continue
            start = len(line) - len(line.lstrip())
            if _near(start, page_col) and CJK.match(stripped):
                rows[-1][1] += _name_part(stripped)
    out = []
    for code, name in rows:
        out.append((code, name, len(code.split("-")[0])))
    return out


def _subsequence(name: str, text: str) -> bool:
    it = iter(text)
    return all(ch in it for ch in name)


def verify(pdf: Path, rows: list[tuple[str, str, int]]) -> list[str]:
    """以純文字模式（不依版面）核對：代碼依序出現，名稱的每個字依序出現在代碼之後的
    一小段文字中（折行或換頁時英文名稱會插在中間）。回傳名稱不是緊接在代碼後面的列，
    給人工比對 PDF；核對失敗時中止。"""
    reader = PdfReader(str(pdf))
    plain = re.sub(r"\s+", "", "".join(p.extract_text() for p in reader.pages))
    pos = 0
    problems: list[str] = []
    review: list[str] = []
    for code, name, _level in rows:
        # 範圍代碼（「723-724」）的前後半可能被換頁隔開，只找前半
        key = code.split("-")[0] + "-" if "-" in code else code
        found = plain.find(key, pos)
        if found < 0:
            problems.append(f"{code} 不在純文字中")
            continue
        after = plain[found + len(key) : found + len(key) + 600]
        if not after.startswith(name):
            if _subsequence(name, after):
                review.append(f"{code} {name}")
            else:
                problems.append(f"{code} {name} 與純文字不符")
        pos = found + len(key)
    codes = [c for c, _n, _l in rows]
    if len(codes) != len(set(codes)):
        dup = sorted({c for c in codes if codes.count(c) > 1})
        problems.append(f"代碼重複：{dup}")
    if problems:
        raise SystemExit("抽取結果有疑點：\n" + "\n".join(problems))
    return review


def main() -> None:
    pdf, out = Path(sys.argv[1]), Path(sys.argv[2])
    rows = extract(pdf)
    for item in verify(pdf, rows):
        print(f"名稱跨行或跨頁，請對照 PDF：{item}")
    with out.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(["code", "name", "level"])
        writer.writerows(rows)
    print(f"{out}: {len(rows)} 列")


if __name__ == "__main__":
    main()
