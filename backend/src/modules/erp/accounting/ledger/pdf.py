"""帳簿與報表的 PDF 匯出（reportlab）。

`render(title, header, columns, rows, *, font_path=None) -> bytes`：參數同 `xlsx.render`。
每頁頁首是公司名稱、統一編號、報表名稱、期間、列印時間與列印者，頁尾「第 n 頁／共 m 頁」；
欄名在每頁重複。字型用 `font_path`（`settings.app.pdf_font`，Docker 映像安裝
`fonts-arphic-uming`）；檔案不存在或讀不了時改用 reportlab 內建的 CID 字型 `MSung-Light`
（繁體中文，不嵌入字型檔）。欄位多於 5 欄時用橫向 A4。
"""

import hashlib
import io
import logging
import os
from typing import Any

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph, SimpleDocTemplate, Table, TableStyle

from src.modules.erp.accounting.ledger.xlsx import company_line, printed_line

MEDIA_TYPE = "application/pdf"
FALLBACK_FONT = "MSung-Light"
_BOLD_KINDS = frozenset({"section", "subtotal", "total"})
_fonts: dict[str, str] = {}
_log = logging.getLogger(__name__)


def font_name(path: str | None) -> str:
    """登記字型並回傳名稱；`path` 不存在或讀不了時用 `MSung-Light`。

    只記住讀過的字型檔（成功或格式不支援）；檔案不存在時不記住，之後裝了字型不必重新啟動。"""
    key = path or ""
    if key in _fonts:
        return _fonts[key]
    if not (path and os.path.isfile(path)):
        pdfmetrics.registerFont(UnicodeCIDFont(FALLBACK_FONT))
        return FALLBACK_FONT
    name = "Report-" + hashlib.sha1(path.encode()).hexdigest()[:10]
    try:
        pdfmetrics.registerFont(TTFont(name, path, subfontIndex=0))
    except Exception:  # 字型檔格式不支援（例如 CFF 的 OpenType）時改用內建字型
        _log.warning("PDF 字型 %s 讀不了，改用 %s", path, FALLBACK_FONT)
        pdfmetrics.registerFont(UnicodeCIDFont(FALLBACK_FONT))
        name = FALLBACK_FONT
    _fonts[key] = name
    return name


def _money(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, int):
        return f"{value:,}"
    return str(value)


def render(
    title: str,
    header: dict[str, Any],
    columns: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    *,
    font_path: str | None = None,
) -> bytes:
    font = font_name(font_path)
    page = landscape(A4) if len(columns) > 5 else A4
    top = 30 * mm
    text_style = ParagraphStyle("cell", fontName=font, fontSize=8, leading=10, wordWrap="CJK")
    num_style = ParagraphStyle("num", parent=text_style, alignment=TA_RIGHT)

    def cell(value: Any, numeric: bool, level: int = 0) -> Paragraph:
        text = _money(value) if numeric else ("" if value is None else str(value))
        text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        if level:
            text = "&nbsp;" * (level * 3) + text
        return Paragraph(text, num_style if numeric else text_style)

    data: list[list[Any]] = [[cell(c["label"], False) for c in columns]]
    style = [
        ("FONTNAME", (0, 0), (-1, -1), font),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]
    for i, row in enumerate(rows, start=1):
        cells = row.get("cells", {})
        level = int(row.get("level") or 0)
        data.append(
            [
                cell(cells.get(c["key"]), bool(c.get("numeric")), level if j == 0 else 0)
                for j, c in enumerate(columns)
            ]
        )
        if row.get("kind") in _BOLD_KINDS:
            style.append(("BACKGROUND", (0, i), (-1, i), colors.HexColor("#f6f6f6")))
    width = page[0] - 20 * mm
    numeric_count = sum(1 for c in columns if c.get("numeric"))
    text_count = max(len(columns) - numeric_count, 1)
    num_w = min(28 * mm, width / max(len(columns), 1))
    text_w = (width - num_w * numeric_count) / text_count
    widths = [num_w if c.get("numeric") else text_w for c in columns]
    table = Table(data, colWidths=widths, repeatRows=1)
    table.setStyle(TableStyle(style))

    def draw_header(c: canvas.Canvas) -> None:
        c.saveState()
        c.setFont(font, 10)
        y = page[1] - 12 * mm
        c.drawString(10 * mm, y, company_line(header))
        c.setFont(font, 13)
        c.drawString(10 * mm, y - 6 * mm, title)
        c.setFont(font, 9)
        c.drawString(10 * mm, y - 12 * mm, f"期間：{header.get('period', '')}")
        c.drawRightString(page[0] - 10 * mm, y - 12 * mm, printed_line(header))
        c.restoreState()

    class _Numbered(canvas.Canvas):
        """先記下每一頁，存檔時才知道總頁數，再畫頁首與「第 n 頁／共 m 頁」。"""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._pages: list[dict[str, Any]] = []

        def showPage(self) -> None:  # reportlab 的方法名稱
            self._pages.append(dict(self.__dict__))
            self._startPage()

        def save(self) -> None:
            total = len(self._pages)
            for n, state in enumerate(self._pages, start=1):
                self.__dict__.update(state)
                draw_header(self)
                self.setFont(font, 9)
                self.drawCentredString(page[0] / 2, 8 * mm, f"第 {n} 頁／共 {total} 頁")
                super().showPage()
            super().save()

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=page,
        leftMargin=10 * mm,
        rightMargin=10 * mm,
        topMargin=top,
        bottomMargin=15 * mm,
        title=title,
    )
    doc.build([table], canvasmaker=_Numbered)
    return buf.getvalue()
