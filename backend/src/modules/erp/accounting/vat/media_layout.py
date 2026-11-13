"""進銷項媒體申報檔（營業人進銷項資料檔）的欄位表（法規規則；`media.render_media` 與
`media.parse_media` 唯一的格式來源）。

**來源與版本**
- 財政部 105 年 12 月 6 日台財資字第 1050003292 號令修正「營業稅電子資料申報繳稅作業要點」第五點、
  第十八點（106 年 2 月 1 日生效），刊於行政院公報第 022 卷第 229 期，含**附件五**「營業稅　營業人
  進銷項資料檔」的欄位位置表：
  https://gazette.nat.gov.tw/EG_FileManager/eguploadpub/eg022229/ch04/type2/gov30/num6/Eg.htm
  （2026-11-13 下載，欄位起訖位置逐欄核對）。
- 記錄長度 81 字、資料碼 ASCII、主檔名為營業人統一編號、副檔名 `TXT`：同一要點第十五、十六點，
  財政部法規查詢系統的 103-10-03 歷史版本
  https://law-out.mof.gov.tw/LawContentHistory.aspx?hid=1210&id=GL009478 。

**共用欄位**（附件五同一段位置依資料種類有不同意義；這裡依位置列一欄，`media` 依資料種類填值）：
- 第 24–31 位：買受人統一編號（進項＝本公司；銷項沒有統編時全部空白）或彙加資料的發票訖號；
- 第 32–39 位：銷售人統一編號，或彙總張數（4 位）＋空白（4 位）；
- 第 40–49 位：發票字軌（2）＋發票號碼（8），或其他憑證號碼（10）、公用事業載具流水號（10）；
- 第 50–61 位：銷售金額，或海關代徵的營業稅稅基；第 80 位：彙加註記或分攤註記。

**未查證**（列在待查證 2）：
- 記錄之間的換行：要點沒有寫，這裡用 CRLF（每筆 81 位元組不含換行）；
- 文字欄（屬性 X）不足長度時左靠右補空白、數字欄（屬性 9）左補 0：要點只對金額寫明「不足位數左邊
  補零」；
- 107 年起申報書檔改為 UTF-8 分隔格式，媒體檔是否也已改版，沒有找到新的公告。
"""

from dataclasses import dataclass

RECORD_LENGTH = 81
LINE_END = b"\r\n"
ENCODING = "ascii"


@dataclass(frozen=True)
class MediaField:
    key: str
    name: str
    start: int  # 起始位置（1 起，含）
    width: int
    numeric: bool

    @property
    def end(self) -> int:
        return self.start + self.width - 1


FIELDS: tuple[MediaField, ...] = (
    MediaField("format_code", "格式代號", 1, 2, False),
    MediaField("tax_registration_no", "申報營業人稅籍編號", 3, 9, False),
    MediaField("serial", "流水號", 12, 7, False),
    MediaField("year", "資料所屬年度", 19, 3, True),
    MediaField("month", "資料所屬月份", 22, 2, True),
    MediaField("buyer", "買受人統一編號（或發票訖號）", 24, 8, False),
    MediaField("seller", "銷售人統一編號（或彙總張數）", 32, 8, False),
    MediaField("doc_no", "發票字軌號碼（或其他憑證號碼）", 40, 10, False),
    MediaField("amount", "銷售金額（或營業稅稅基）", 50, 12, True),
    MediaField("tax_category", "課稅別", 62, 1, False),
    MediaField("tax", "營業稅額", 63, 10, True),
    MediaField("deduction_code", "扣抵代號", 73, 1, False),
    MediaField("blank", "空白", 74, 5, False),
    MediaField("special_rate", "特種稅額稅率", 79, 1, False),
    MediaField("aggregate_mark", "彙加註記（或分攤註記）", 80, 1, False),
    MediaField("customs_mark", "通關方式註記", 81, 1, False),
)

# 銷項發票種類 → 格式代號（法規規則：作業要點第十八點（一），與子專案 4 的固定列舉
# `output_sources.INVOICE_KINDS` 一一對應）
OUTPUT_FORMAT_CODE: dict[str, str] = {
    "e_invoice": "35",
    "triplicate": "31",
    "computer": "31",
    "cash_register_triplicate": "35",
    "cash_register_duplicate": "32",
    "e_invoice_allowance": "33",
}
# 銷項格式代號的名稱（第十八點（一）的用語，明細 Excel 顯示用）
OUTPUT_FORMAT_LABELS: dict[str, str] = {
    "31": "三聯式、電子計算機統一發票",
    "32": "二聯式、二聯式收銀機統一發票",
    "33": "銷貨退回或折讓證明單（三聯式等及電子發票）",
    "35": "三聯式收銀機統一發票及電子發票",
}
# 課稅別（第十八點（十六））：1 應稅、2 零稅率、3 免稅、F 作廢、D 空白未使用
TAX_CATEGORY_LABELS: dict[str, str] = {
    "1": "應稅",
    "2": "零稅率",
    "3": "免稅",
    "F": "作廢",
    "D": "空白未使用",
}
TAX_CATEGORIES = tuple(TAX_CATEGORY_LABELS)
VOIDED = "F"
# 通關方式註記（第十八點（二十一））：1 非經海關出口應附證明文件、2 經海關出口免附證明文件
CUSTOMS_MARKS = ("1", "2")
# 銷售額已含營業稅、稅額欄填 0 的格式（第十八點（十五）1（3）、（十七））：二聯式收銀機發票
INCLUSIVE_FORMATS = frozenset({"32"})
# 銷貨退回或折讓證明單（第十八點（十五）1（4）：含稅者自行計算未稅銷售額，所以照未稅與稅額寫）
ALLOWANCE_FORMATS = frozenset({"33", "34"})


def inclusive(format_code: str, tax_category: str, buyer_tax_id: str | None) -> bool:
    """銷項記錄的銷售額是否含稅、稅額填 0：二聯式（32），或買受人不是營業人（沒有統編）的應稅
    發票（第十八點（十五）1（1）：「銷項統一發票之買受人為非營業人者，其發票所載金額應含營業
    稅額」，（十七）：「銷售額欄項已依規定含營業稅額…本欄項應以零表示」）；退回折讓除外。"""
    if format_code in INCLUSIVE_FORMATS:
        return True
    return tax_category == "1" and not buyer_tax_id and format_code not in ALLOWANCE_FORMATS


def _check() -> None:
    position = 1
    for f in FIELDS:
        assert f.start == position, f.key
        position += f.width
    assert position - 1 == RECORD_LENGTH
    assert len({f.key for f in FIELDS}) == len(FIELDS)


_check()
