"""B2B 發票的 A4 電子發票證明聯（細部設計 §5.13、§10 F19 格式二；Task 13）。

**開工查證（2026-11-18）**：
- 版面依「電子發票實施作業要點」附件一「壹、二、格式二」（財政部；rootlaw 收錄的 110 年版附件
  全文，與 111 年 5 月「電子發票證明聯一維及二維條碼規格說明」1.9 版同一套規定；1.9 版之後沒有
  查到新版）。格式二限營業人與營業人、機關團體交易；寬 21 公分、長 29.7 或 14.85 公分（A4）。
  正面應記載事項，不得增刪文字或變更順序：
  1. 電子發票證明聯；2. 交易日期（西元年-月-日）；3. 「發票號碼」；4. 「買方」「統一編號」
  「地址」；5. 買受人為營業人時的申報「格式」代號（一般稅額計算的電子發票是 25）；
  6. 營業人蓋統一發票專用章（得條例式列印開立人名稱、統一編號及地址，並加註「(已條列營業人
  資料者得免蓋章)」）；7. 銷售額；8. 課稅別（應稅、零稅率、免稅分別列示）；9. 稅額；10. 總計
  （中文大寫，電腦無法列印時得以阿拉伯數字代替）。交易明細得以表格呈現：品名、數量、單價、
  金額、備註。另得在格式代號下方列印「隨機碼」。
- **格式二不要求一維或二維條碼**：條碼（Code 39 一維條碼、兩個 QR Code）是格式一（5.7 公分）
  的應記載事項，QR Code 的加密驗證資訊才需要財政部核發的金鑰。所以不必改呼叫綠界的列印 API。
  依 plan 仍在隨機碼下方加印 Code 39 一維條碼（年期別 5 碼＋字軌號碼 10 碼＋隨機碼 4 碼，共
  19 碼，與格式一相同），方便掃描；不印 QR Code（格式二沒有、我方也沒有金鑰）。
- 來源：https://www.rootlaw.com.tw/Attach/L-Doc/A040070051022600-1100604-2000-001.pdf
  （作業要點附件一）、https://www.einvoice.nat.gov.tw/static/ptl/ein_upload/download/20.pdf
  （條碼規格說明 1.9 版）。

- `proof_fields(inv, setting, *, seller_tax_id=None) -> dict`：證明聯上的值。`barcode =
  f"{period}{number}{random_number}"`（例如 `"11512ZZ000000011234"`），`period_label` 是
  「115年11-12月」。
- `render_b2b_proof(inv, lines, setting, settings, *, seller_tax_id=None) -> bytes`：A4 PDF
  （reportlab）。字型用 `settings.app.pdf_font`，讀不到時用內建的 `MSung-Light`（同子專案 3 的
  帳簿 PDF）。
"""

from decimal import Decimal
from io import BytesIO
from typing import Any

from reportlab.graphics.barcode import code39
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from src.config.settings import Settings
from src.modules.einvoice.entity import EinvoiceLineRow, EinvoiceRow, EinvoiceSettingRow
from src.modules.einvoice.periods import taipei_date
from src.modules.erp.accounting.ledger.pdf import font_name

MEDIA_TYPE = "application/pdf"
TITLE = "電子發票證明聯"
FORMAT_CODE = "25"
STAMP_NOTE = "(已條列營業人資料者得免蓋章)"
_DIGITS = "零壹貳參肆伍陸柒捌玖"
_SMALL = ("", "拾", "佰", "仟")
_BIG = ("", "萬", "億", "兆")


def _period_label(period: str) -> str:
    year, month = int(period[:3]), int(period[3:])
    return f"{year}年{month - 1}-{month}月"


def chinese_amount(value: int) -> str:
    """整數元的中文大寫，例如 10500 → 「壹萬零伍佰元整」。"""
    if value == 0:
        return "零元整"
    negative = value < 0
    value = abs(value)
    groups: list[int] = []
    while value:
        groups.append(value % 10000)
        value //= 10000
    out = ""
    zero_pending = False
    for index in range(len(groups) - 1, -1, -1):
        group = groups[index]
        if group == 0:
            zero_pending = bool(out)
            continue
        if out and (zero_pending or group < 1000):
            out += "零"
        zero_pending = False
        part = ""
        gap = False
        for pos in range(3, -1, -1):
            digit = group // 10**pos % 10
            if digit == 0:
                gap = bool(part)
                continue
            if gap:
                part += "零"
                gap = False
            part += _DIGITS[digit] + _SMALL[pos]
        out += part + _BIG[index]
    return ("負" if negative else "") + out + "元整"


def proof_fields(
    inv: EinvoiceRow, setting: EinvoiceSettingRow, *, seller_tax_id: str | None = None
) -> dict[str, Any]:
    assert inv.number is not None and inv.period is not None and inv.issued_at is not None
    random_number = inv.random_number or ""
    taxable = inv.sales_amount if inv.kind == "b2b" else inv.taxable_net
    return {
        "title": TITLE,
        "date": taipei_date(inv.issued_at).isoformat(),
        "period": inv.period,
        "period_label": _period_label(inv.period),
        "number": inv.number,
        "number_label": f"{inv.number[:2]}-{inv.number[2:]}",
        "random_number": random_number,
        "barcode": f"{inv.period}{inv.number}{random_number}",
        "buyer_name": inv.buyer_name or "",
        "buyer_tax_id": inv.buyer_tax_id or "",
        "buyer_address": inv.buyer_address or "",
        "format_code": FORMAT_CODE,
        "seller_name": setting.seller_name or "",
        "seller_tax_id": seller_tax_id or "",
        "seller_address": setting.seller_address or "",
        "taxable_amount": taxable,
        "zero_tax_amount": inv.zero_tax_sales_amount,
        "free_tax_amount": inv.free_tax_sales_amount,
        "sales_amount": taxable + inv.zero_tax_sales_amount + inv.free_tax_sales_amount,
        "tax_amount": inv.tax_amount if inv.kind == "b2b" else inv.taxable_tax,
        "total_amount": inv.total_amount,
        "total_words": chinese_amount(inv.total_amount),
        "remark": inv.remark or "",
    }


def _esc(value: object) -> str:
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _qty(value: Decimal) -> str:
    return format(Decimal(value).normalize(), "f")


def _price(minor: int) -> str:
    return f"{Decimal(minor) / 100:,.2f}".rstrip("0").rstrip(".")


def barcode_of(value: str) -> code39.Standard39:
    """一維條碼（Code 39）：19 碼本身，不加檢查碼（reportlab 預設會加 mod-43 檢查碼，T13 I-2）。"""
    return code39.Standard39(value, barHeight=8 * mm, barWidth=0.25 * mm, stop=1, checksum=0)


def render_b2b_proof(
    inv: EinvoiceRow,
    lines: list[EinvoiceLineRow],
    setting: EinvoiceSettingRow,
    settings: Settings,
    *,
    seller_tax_id: str | None = None,
) -> bytes:
    f = proof_fields(inv, setting, seller_tax_id=seller_tax_id)
    font = font_name(settings.app.pdf_font)
    base = ParagraphStyle("base", fontName=font, fontSize=10, leading=14, wordWrap="CJK")
    small = ParagraphStyle("small", parent=base, fontSize=8, leading=11)
    title = ParagraphStyle("title", parent=base, fontSize=20, leading=26, alignment=1)

    def p(value: object, style: ParagraphStyle = base) -> Paragraph:
        return Paragraph(_esc(value), style)

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=15 * mm,
        rightMargin=15 * mm,
        topMargin=15 * mm,
        bottomMargin=15 * mm,
        title=f"{TITLE} {f['number_label']}",
    )
    width = A4[0] - 30 * mm
    grid = TableStyle(
        [
            ("FONTNAME", (0, 0), (-1, -1), font),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]
    )
    story: list[Any] = [p(f["title"], title), Spacer(1, 4 * mm)]
    head = Table(
        [
            [p(f"交易日期：{f['date']}"), p(f"發票號碼：{f['number_label']}")],
            [p(f"買方：{f['buyer_name']}"), p(f"統一編號：{f['buyer_tax_id']}")],
            [p(f"地址：{f['buyer_address']}"), p(f"格式：{f['format_code']}")],
            ["", p(f"隨機碼：{f['random_number']}")],
        ],
        colWidths=[width * 0.6, width * 0.4],
    )
    head.setStyle(TableStyle([("FONTNAME", (0, 0), (-1, -1), font)]))
    story += [head, Spacer(1, 2 * mm)]
    story += [
        Table([["", barcode_of(f["barcode"])]], colWidths=[width * 0.6, width * 0.4]),
        Spacer(1, 3 * mm),
    ]
    seller = (
        f"營業人蓋統一發票專用章　賣方：{f['seller_name']}　統一編號：{f['seller_tax_id']}　"
        f"地址：{f['seller_address']}　{STAMP_NOTE}"
    )
    story += [p(seller, small), Spacer(1, 3 * mm)]
    rows: list[list[Any]] = [[p("品名"), p("數量"), p("單價"), p("金額"), p("備註")]]
    for line in lines:
        rows.append(
            [
                p(line.description),
                p(_qty(line.qty)),
                p(_price(line.unit_price_minor)),
                p(f"{line.amount:,}"),
                p(line.remark or ""),
            ]
        )
    detail = Table(
        rows,
        colWidths=[width * 0.4, width * 0.1, width * 0.15, width * 0.15, width * 0.2],
        repeatRows=1,
    )
    detail.setStyle(grid)
    story += [detail, Spacer(1, 3 * mm)]
    totals = Table(
        [
            [p("銷售額"), p(f"{f['sales_amount']:,}")],
            [p("課稅別：應稅"), p(f"{f['taxable_amount']:,}")],
            [p("課稅別：零稅率"), p(f"{f['zero_tax_amount']:,}")],
            [p("課稅別：免稅"), p(f"{f['free_tax_amount']:,}")],
            [p("稅額"), p(f"{f['tax_amount']:,}")],
            [p("總計"), p(f"{f['total_amount']:,}")],
            [p("總計新臺幣"), p(f["total_words"])],
        ],
        colWidths=[width * 0.3, width * 0.7],
    )
    totals.setStyle(grid)
    story.append(totals)
    if f["remark"]:
        story += [Spacer(1, 3 * mm), p(f"備註：{f['remark']}", small)]
    doc.build(story)
    return buffer.getvalue()
