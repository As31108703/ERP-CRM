"""用語一致：後端送給使用者的文字一律用「你」，不用「您」。

掃 `src/` 底下每個 `.py` 的字串字面值（含 docstring 與 f-string 的文字段，不含註解），
以及 `src/` 底下的其他文字檔（信件範本等）。沒有例外清單：出現就改。
"""

import io
import tokenize
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
WORD = "您"
_STRING_TOKENS = {tokenize.STRING, tokenize.FSTRING_MIDDLE}


def _string_lines(source: str) -> list[int]:
    """字串字面值裡含「您」的行號。"""
    return [
        token.start[0]
        for token in tokenize.generate_tokens(io.StringIO(source).readline)
        if token.type in _STRING_TOKENS and WORD in token.string
    ]


def _string_hits(path: Path) -> list[str]:
    lines = _string_lines(path.read_text(encoding="utf-8"))
    return [f"{path.relative_to(SRC.parent)}:{line}" for line in lines]


def _text_hits(path: Path) -> list[str]:
    try:
        content = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return []  # 二進位檔
    return [
        f"{path.relative_to(SRC.parent)}:{number}"
        for number, line in enumerate(content.splitlines(), start=1)
        if WORD in line
    ]


def test_no_formal_you_in_backend_strings() -> None:
    hits: list[str] = []
    for path in sorted(SRC.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        hits += _string_hits(path) if path.suffix == ".py" else _text_hits(path)
    assert hits == [], f"後端字串請用「你」，不要用「{WORD}」：{hits}"


def test_scan_sees_plain_and_f_strings() -> None:
    """掃描本身要抓得到一般字串、docstring 與 f-string 的文字段，註解則不算。"""
    source = f'"""{WORD}的說明"""\nA = "{WORD}好"\nB = f"{{A}}請{WORD}確認"\n# {WORD}在註解裡不算\n'
    assert _string_lines(source) == [1, 2, 3]
