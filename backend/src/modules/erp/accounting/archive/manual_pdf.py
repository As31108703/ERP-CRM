"""「會計作業說明」PDF（細部設計 §5.16：電子方式處理會計資料的內部控制說明）。

`render(ctx) -> bytes`：給主管機關或會計師看的範本，四段：
1. 系統操作程序（日常記帳、更正、月結、營業稅、年結與封存）；
2. 權限表：會計模組每個命令（命令自己宣告的白話名稱）哪些角色可以執行，由命令表、路由與角色
   權限表（`platform.permissions`）產生，不另外維護；只由系統執行的命令（`allow_system` 且沒有
   路由）不列；
3. 備份方式（公司要辦理的程序，不是系統自動保證的事）；
4. 科目表：這家公司目前使用中的科目（代碼與名稱、類別、說明）。
頁首是公司名稱與統一編號，字型與帳簿 PDF 相同（`ledger.pdf.font_name`）。
"""

import io
from typing import Any

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from src.modules.erp.accounting.coa import roles
from src.modules.erp.accounting.coa import service as coa
from src.modules.erp.accounting.ledger import pdf
from src.platform import commands, permissions
from src.platform.context import CommandContext

TITLE = "會計作業說明"
MODULE = "accounting"

PROCEDURES: tuple[tuple[str, str], ...] = (
    (
        "日常記帳",
        "銷貨、進貨、收款、付款等業務單據確認後，系統自動產生傳票；其他交易由會計或記帳士以"
        "手動傳票記錄，原始憑證（發票、收據）以照片或 PDF 附在單據或傳票上。"
        "傳票過帳後不能修改或刪除。",
    ),
    (
        "更正",
        "已過帳的傳票只能沖回，或以「調整」同時產生沖回與更正兩張傳票，三張互相連結並留下原因；"
        "自動傳票要從業務單據作廢或開反向單據更正。",
    ),
    (
        "確認",
        "委任記帳士時，記帳士逐張確認傳票；有疑問時在系統中詢問公司，公司回覆後再確認。",
    ),
    (
        "月結",
        "每月依步驟檢查單據與入帳、成本結算、銀行與平台撥款對帳、傳票確認與數字檢查後結帳；"
        "結帳後該月份鎖定，要修改須由有權限的人重新開啟並填寫原因。",
    ),
    (
        "營業稅",
        "每期依系統計算的 401 申報書與媒體檔申報，申報後標記已申報。",
    ),
    (
        "年結與封存",
        "年度最後一個月結帳後，在決算調整期記錄折舊、呆帳、應計費用、存貨跌價與所得稅等決算調整，"
        "再年結：系統產生結帳傳票、鎖定決算調整期，並產生年度封存包（帳簿與報表 PDF、傳票 CSV、"
        "原始憑證與每個檔案的 SHA-256 清單），清單的雜湊記在操作紀錄中。",
    ),
)

BACKUP = (
    "系統資料存放在資料庫與檔案儲存區（原始憑證與年度封存包）。備份由公司（或受託管理系統的人員）"
    "依下列程序辦理：定期備份資料庫與檔案儲存區，備份檔保存在與主機不同的位置，並定期試著還原，"
    "確認備份可以使用；每次年結後下載年度封存包另行保存，也可以一次匯出全部年度的封存包。"
    "憑證至少保存 5 年、帳簿與財務報表至少保存 10 年（自年度決算終了起算）；停止使用本系統前，"
    "請先匯出全部年度封存包。"
)

_ROLE_ORDER = (
    permissions.OWNER,
    permissions.ACCOUNTANT,
    permissions.SALES,
    permissions.WAREHOUSE,
    permissions.BOOKKEEPER,
)


def _routed_actions() -> set[str]:
    """以命令名稱登記（`name=action`）的 HTTP 路由。"""
    from src.modules.erp.routers import ROUTERS

    return {getattr(route, "name", "") for router in ROUTERS for route in router.routes}


def _permission_rows() -> list[list[str]]:
    rows: list[list[str]] = []
    seen: set[str] = set()
    routed = _routed_actions()
    for module, command in commands.all_commands():
        if module != MODULE or not command.label:
            continue
        if command.allow_system and command.action not in routed:
            # 只由系統執行的命令（例如「自動入帳」「產生定期傳票草稿」）不是人可以操作的，不列
            continue
        if command.label in seen:
            continue
        seen.add(command.label)
        holders = {
            role
            for role in _ROLE_ORDER
            if command.permission in permissions.ROLE_PERMISSIONS.get(role, frozenset())
        }
        if not holders:
            continue
        rows.append([command.label, *("可" if r in holders else "" for r in _ROLE_ORDER)])
    return rows


def render(ctx: CommandContext) -> bytes:
    company = ctx.require_workspace()
    font = pdf.font_name(ctx.settings.app.pdf_font)
    body = ParagraphStyle("body", fontName=font, fontSize=10, leading=15, wordWrap="CJK")
    small = ParagraphStyle("small", parent=body, fontSize=8, leading=10)
    h1 = ParagraphStyle("h1", parent=body, fontSize=16, leading=22, spaceAfter=6)
    h2 = ParagraphStyle("h2", parent=body, fontSize=12, leading=18, spaceBefore=10, spaceAfter=4)

    def p(value: Any, style: ParagraphStyle = small) -> Paragraph:
        text = "" if value is None else str(value)
        text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return Paragraph(text, style)

    def table(header: list[str], rows: list[list[Any]], widths: list[float]) -> Table:
        data = [[p(h) for h in header], *[[p(c) for c in row] for row in rows]]
        t = Table(data, colWidths=widths, repeatRows=1)
        t.setStyle(
            TableStyle(
                [
                    ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee")),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ]
            )
        )
        return t

    who = company.company_name + (f"（統一編號 {company.tax_id}）" if company.tax_id else "")
    story: list[Any] = [p(TITLE, h1), p(who, body), Spacer(1, 4 * mm)]
    story.append(p("一、系統操作程序", h2))
    for n, (name, text_) in enumerate(PROCEDURES, start=1):
        story.append(p(f"{n}. {name}：{text_}", body))
    story.append(p("二、權限表", h2))
    story.append(p("「可」表示這個角色可以執行；角色由老闆在公司成員中指派。", body))
    role_names = [permissions.ROLE_LABELS[r] for r in _ROLE_ORDER]
    story.append(table(["操作", *role_names], _permission_rows(), [70 * mm] + [20 * mm] * 5))
    story.append(p("三、備份方式", h2))
    story.append(p(BACKUP, body))
    story.append(p("四、科目表", h2))
    accounts = [
        [f"{a.code} {a.name}", roles.CATEGORY_LABELS.get(a.category, a.category), a.explanation]
        for a in coa.all_accounts(ctx.db, company.id)
        if a.archived_at is None
    ]
    story.append(table(["科目", "類別", "說明"], accounts, [60 * mm, 30 * mm, 80 * mm]))
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=15 * mm,
        rightMargin=15 * mm,
        topMargin=15 * mm,
        bottomMargin=15 * mm,
        title=TITLE,
    )
    doc.build(story)
    return buf.getvalue()
