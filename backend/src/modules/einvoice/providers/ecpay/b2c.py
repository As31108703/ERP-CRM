"""綠界 B2C 電子發票的欄位對應（內部資料結構 ↔ 綠界 `Data`）。綠界的欄位名稱只出現在這裡。

買方有統編的發票（我方 `kind="b2b"`）也走這裡（裁定 T6-b2b-route REVISED、綠界文件的建議，
見下方「有統編的發票」）；B2B 存證 API 的對應在 `b2b.py`，預設不使用。

開工查證（2026-11-17 查閱，網址都在 developers.ecpay.com.tw，信封與加密見 `client.py`）：
- 一般開立發票 /7896/ → `/B2CInvoice/Issue`。RelateNumber String(50)、唯一、不可用特殊符號、
  **英文大小寫視為相同**；CarrierType：空＝無載具、`1` 綠界會員載具（CarrierNum 留空，以
  Email 或手機通知）、`2` 自然人憑證、`3` 手機條碼、`4` 悠遊卡、`5` 一卡通；Print `0|1`；
  Donation `0|1`＋LoveCode（3–7 碼數字）；TaxType `1|2|3|4|9`（`9` 要另外申請）；TaxType `3`
  時 SpecialTaxType 必填 `8`；TaxType `2|9` 時 ClearanceMark 必填，2026-01-01 起
  ZeroTaxRateReason（71–79）也必填；SalesAmount 是**含稅總額**（整數）；TaxAmount 可省略由
  綠界計算；`vat` `1`＝單價含稅（預設）、`0`＝未稅；ItemPrice、ItemCount 最多 7 位小數；
  ItemAmount 一律含稅、全部加總四捨五入要等於 SalesAmount；ItemTaxType 只在 TaxType 9 有作用，
  且只能應稅＋免稅或應稅＋零稅率。CustomerEmail 與 CustomerPhone 至少一個（另一個空白時必填），
  Print=1 時 CustomerName、CustomerAddr 必填。回應 InvoiceNo、InvoiceDate
  （`yyyy-MM-dd HH:mm:ss` 或 `yyyy/MM/dd HH:mm:ss`）、RandomNumber。
- 作廢發票 /7906/ → `/B2CInvoice/Invalid`：InvoiceNo、InvoiceDate（`yyyy-MM-dd`）、Reason
  String(20) 必填；已折讓的發票要先作廢折讓。
- 一般開立折讓（紙本同意）/7901/ → `/B2CInvoice/Allowance`：AllowanceAmount 是**含稅**總額、
  大於 0；ItemAmount 含稅、加總等於 AllowanceAmount、可與 ItemPrice×ItemCount 差 1 元以內；
  AllowanceNotify `S|E|A|N`。**折讓單號由綠界產生**（回應 IA_Allow_No，16 碼），我方的
  `allowance_number` 不送出；回應 IA_Date（`yyyy-MM-dd HH:mm:ss`）。
- 作廢折讓 /7911/ → `/B2CInvoice/AllowanceInvalid`：InvoiceNo、AllowanceNo（綠界的折讓單號）、
  Reason String(20)。
- 查詢發票明細 /7923/ → `/B2CInvoice/GetIssue`：以 RelateNumber 查（文字寫 String(50)，同頁的
  YAML 寫 maxLength 30）；回應 IIS_Number、IIS_Random_Number、IIS_Create_Date（開立日期時間
  `yyyy-MM-dd HH:mm:ss`）、IIS_Issue_Status（`0` 已註銷）、IIS_Invalid_Status（`1` 已作廢）、
  IIS_Upload_Status（`1` 已上傳財政部）。
- 查詢折讓明細 /7928/ → `/B2CInvoice/GetAllowanceList`：SearchType `0` 以綠界折讓單號查；
  AllowanceInfo[] 有 IA_Allow_No、IA_Date、IA_Invalid_Status、IA_Upload_Status。
- 手機條碼驗證 /7886/ → `/B2CInvoice/CheckBarcode`（BarCode）、捐贈碼驗證 /7891/ →
  `/B2CInvoice/CheckLoveCode`（LoveCode）：RtnCode 1 時看 IsExist `Y|N`。
- 註銷重開 /7918/ → `/B2CInvoice/VoidWithReIssue`：一次完成註銷與重開，新發票沿用原發票的
  RelateNumber 與開立時間；和我方「先註銷、再開一張新的（新的 RelateNumber）」的流程不同，
  本 Task 不接（`capabilities().cancel_for_reissue` 為 False，Task 5 退回一般作廢）。

與本計畫不同之處（文件為準）：
- RelateNumber：查詢頁的 YAML 上限 30 字，比發票 id 的 32 碼十六進位短；改用 id 的 Base32
  （26 字，`issuing.relate_number`）。大小寫視為相同，Base32 只有大寫英文與數字，不受影響。
- 載具類別：`3J0002` → `3`、`CQ0001` → `2`、`vendor`（綠界會員載具）→ `1`（CarrierNum 留空）。
- 單價：送 `vat=1`（含稅），ItemPrice 以「明細含稅金額 ÷ 數量」計算（最多 7 位小數），讓
  ItemPrice × ItemCount 與 ItemAmount 一致，不用分位四捨五入過的單價。
- 折讓：綠界的 AllowanceAmount 與 ItemAmount 是含稅金額，等於我方的 `amount + tax_amount`；
  明細依各列金額比例分攤含稅總額。折讓單只能以綠界的折讓單號查詢，`ProviderRef` 因此加了
  `provider_allowance_no`；沒有它時無法查詢（回 `unsupported`）。
- 混合稅別（`9`）只允許應稅＋免稅或應稅＋零稅率，與 Task 3 的 `resolve_tax_type` 一致；文件
  沒有提到負數明細，Task 3 已確保明細不為負。

有統編的發票（Task 6 fix round 1，2026-11-17 重新查閱 /7896/）：
- CustomerIdentifier 帶買方統編（8 碼數字）；不能捐贈。CustomerName 請帶營業人名稱。
- Print 依載具：載具空白時只能 `1`（列印，CustomerName、CustomerAddr 必填）；載具 `1`／`2` 時只能
  `0`；載具 `3` 時 `0` 或 `1`。我方 B2B 沒有載具（Task 3），所以：買方名稱與地址都有、或要紙本
  時 `Print=1`、不帶載具；否則有 Email 時改用綠界會員載具（`CarrierType=1`、`Print=0`）；兩者
  都不行就在送出前退回（`b2b_delivery_missing`）。Task 7 起組發票時已用同一個規則檢查
  （`request_mapping.b2b_delivery_problem`），這裡是最後防線。
- 稅額由我方帶入：`TaxAmount`（選填，「若自行帶入，差距不得超過1元」）送我方的 `tax_amount`。
  綠界的算法是「應稅品項含稅小計 ÷ 1.05 × 0.05 四捨五入」；我方稅額＝round(未稅 × 5%)，
  含稅＝未稅＋稅額，兩者的差距不會超過 1 元。
- 金額照 B2C 的規則：`vat=1`、SalesAmount＝含稅總額（我方 `total_amount`＝未稅＋稅額＋零稅率＋
  免稅）、ItemAmount 含稅。我方 B2B 明細是各稅別的未稅金額，所以應稅列以「未稅＋稅額」依明細
  金額比例分攤成含稅金額（零稅率、免稅列不變），ItemPrice＝含稅金額 ÷ 數量。文件寫 `vat=0` 時
  ItemPrice×ItemCount×1.05＝ItemAmount（含稅），會有分位誤差，所以不用 `vat=0`。
- 混合稅別 `9`（應稅＋免稅或應稅＋零稅率）與 B2C 相同，可以開。

文件沒寫、待以綠界測試環境確認（`test_ecpay_stage.py` 有對應的情境）：
- 明細金額 0 元（`ItemAmount=0`，贈品或折扣併完的列）是否接受：文件只要求加總等於
  SalesAmount，沒有禁止；照決策 9 保留 0 元列照送。
- 查詢「查無資料」的 RtnCode：文件沒有列出。這裡把 `RtnCode != 1` 且不是可重試的代碼都當成
  查無資料（之後重送仍有 RelateNumber 重複擋著）。
- 捐贈或紙本發票沒有買方 Email 時，CustomerPhone／CustomerEmail 都是空白會不會被退回。
- 作廢原因 Reason String(20) 以字或位元組計算（這裡以字截斷）；`RqHeader.Revision` 是否必要。
"""

from datetime import datetime
from decimal import Decimal
from typing import Any

from src.core import clock
from src.modules.einvoice.periods import TAIPEI
from src.modules.einvoice.providers.base import (
    AllowanceRequest,
    AllowanceResult,
    IssueLine,
    IssueRequest,
    IssueResult,
    ProviderError,
    ProviderRef,
    ProviderStatus,
    VoidAllowanceRequest,
    VoidRequest,
)
from src.modules.einvoice.request_mapping import MSG_B2B_DELIVERY
from src.modules.erp.common.pricing import allocate

ISSUE = "/B2CInvoice/Issue"
INVALID = "/B2CInvoice/Invalid"
ALLOWANCE = "/B2CInvoice/Allowance"
ALLOWANCE_INVALID = "/B2CInvoice/AllowanceInvalid"
GET_ISSUE = "/B2CInvoice/GetIssue"
GET_ALLOWANCE_LIST = "/B2CInvoice/GetAllowanceList"
CHECK_BARCODE = "/B2CInvoice/CheckBarcode"
CHECK_LOVE_CODE = "/B2CInvoice/CheckLoveCode"

# 我方載具類型（MIG 4.1 代碼與綠界會員載具）→ 綠界 CarrierType（外部規格的翻譯）
CARRIER_TYPES: dict[str, str] = {"3J0002": "3", "CQ0001": "2", "vendor": "1"}
# 要送 CarrierNum 的綠界載具類別（會員載具不送號碼）
CARRIER_WITH_NUM = frozenset({"2", "3"})
INV_TYPE_GENERAL = "07"
VAT_INCLUSIVE = "1"
# 免稅發票的特種稅額類別（文件：TaxType 3 時必填 8）
SPECIAL_TAX_EXEMPT = 8
REASON_MAX = 20
DEFAULT_VOID_REASON = "作廢"
DEFAULT_ALLOWANCE_VOID_REASON = "作廢折讓"
_PRICE_PLACES = Decimal("0.0000001")
_DATETIME_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S")

MSG_CARRIER = "不認得的載具類型，無法送到綠界。請改成手機條碼、自然人憑證或會員載具後再重送。"
MSG_NO_ALLOWANCE_NO = "沒有綠界的折讓單號，無法處理這張折讓。請到綠界廠商後台確認。"
MSG_QUERY_ALLOWANCE = (
    "沒有綠界的折讓單號，無法向綠界查詢這張折讓。請到綠界廠商後台確認是否已經開立。"
)
MSG_NO_ISSUED_AT = "綠界沒有回傳這張發票的開立時間；系統會稍後再查詢。"
TAXABLE = "1"


def _number(value: Decimal) -> int | float:
    """JSON 數值：整數送 int，有小數送 float（最多 7 位小數，float 能精確表示其十進位寫法）。"""
    value = value.normalize()
    if value == value.to_integral_value():
        return int(value)
    return float(value)


def _price(amount: int, qty: Decimal) -> int | float:
    if qty == 0:
        return 0
    return _number((Decimal(amount) / qty).quantize(_PRICE_PLACES))


def _items(lines: list[IssueLine], amounts: list[int] | None = None) -> list[dict[str, Any]]:
    items = []
    for i, line in enumerate(lines):
        amount = line.amount if amounts is None else amounts[i]
        items.append(
            {
                "ItemSeq": line.seq,
                "ItemName": line.description,
                "ItemCount": _number(line.qty),
                "ItemWord": line.unit,
                "ItemPrice": _price(amount, line.qty),
                "ItemTaxType": line.tax_type,
                "ItemAmount": amount,
                "ItemRemark": line.remark or "",
            }
        )
    return items


def parse_datetime(value: Any) -> datetime | None:
    """綠界的日期時間（臺灣時間，`yyyy-MM-dd HH:mm:ss` 或 `yyyy/MM/dd HH:mm:ss`）→ 帶時區的
    datetime；空白或格式不符回 None。"""
    text = str(value or "").strip()
    for fmt in _DATETIME_FORMATS:
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=TAIPEI)
        except ValueError:
            continue
    return None


# --- 開立 ---------------------------------------------------------------------------------


def carrier_num(req: IssueRequest) -> str:
    """要送出的載具號碼（會員載具與沒有載具時是空字串）。"""
    ecpay_type = CARRIER_TYPES.get(req.carrier_type or "", "")
    if ecpay_type in CARRIER_WITH_NUM and req.carrier_id is not None:
        return req.carrier_id.get_secret_value()
    return ""


def _gross_amounts(req: IssueRequest) -> list[int]:
    """有統編的發票：應稅列的未稅金額＋稅額依比例分攤成含稅金額；零稅率、免稅列不變。"""
    taxable = [i for i, line in enumerate(req.lines) if line.tax_type == TAXABLE]
    amounts = [line.amount for line in req.lines]
    if not taxable:
        return amounts
    shares = allocate(req.sales_amount + req.tax_amount, [amounts[i] for i in taxable])
    for i, share in zip(taxable, shares, strict=True):
        amounts[i] = share
    return amounts


def _with_tax_id(req: IssueRequest, data: dict[str, Any]) -> None:
    """有統編的發票（我方 `kind="b2b"`）：統編、列印或會員載具、我方的稅額與含稅明細。"""
    data["CustomerIdentifier"] = req.buyer_tax_id
    data["Donation"], data["LoveCode"], data["CarrierNum"] = "0", "", ""
    if req.print_mark or (req.buyer_name and req.buyer_address):
        if not (req.buyer_name and req.buyer_address):
            raise ProviderError("rejected", "b2b_delivery_missing", MSG_B2B_DELIVERY)
        data["Print"], data["CarrierType"] = "1", ""
    elif req.buyer_email:
        data["Print"], data["CarrierType"] = "0", CARRIER_TYPES["vendor"]
    else:
        raise ProviderError("rejected", "b2b_delivery_missing", MSG_B2B_DELIVERY)
    data["TaxAmount"] = req.tax_amount
    data["Items"] = _items(req.lines, _gross_amounts(req))


def issue_data(req: IssueRequest) -> dict[str, Any]:
    if req.carrier_type and req.carrier_type not in CARRIER_TYPES:
        raise ProviderError("rejected", "carrier_invalid", MSG_CARRIER)
    donate = bool(req.donate_npoban)
    data: dict[str, Any] = {
        "RelateNumber": req.relate_number,
        "CustomerIdentifier": "",
        "CustomerName": req.buyer_name or "",
        "CustomerAddr": req.buyer_address or "",
        "CustomerPhone": "",
        "CustomerEmail": req.buyer_email or "",
        "Print": "1" if req.print_mark and not donate else "0",
        "Donation": "1" if donate else "0",
        "LoveCode": req.donate_npoban or "",
        "CarrierType": CARRIER_TYPES.get(req.carrier_type or "", ""),
        "CarrierNum": carrier_num(req),
        "TaxType": req.tax_type,
        "SalesAmount": req.total_amount,
        "InvoiceRemark": req.remark or "",
        "InvType": INV_TYPE_GENERAL,
        "vat": VAT_INCLUSIVE,
        "Items": _items(req.lines),
    }
    if req.buyer_tax_id:
        _with_tax_id(req, data)
    if req.tax_type in ("2", "9"):
        data["ClearanceMark"] = req.customs_clearance_mark or ""
        if req.zero_tax_reason:
            data["ZeroTaxRateReason"] = req.zero_tax_reason
    if req.tax_type == "3":
        data["SpecialTaxType"] = SPECIAL_TAX_EXEMPT
    return data


def parse_issue(result: dict[str, Any]) -> IssueResult:
    issued_at = parse_datetime(result.get("InvoiceDate"))
    if issued_at is None:
        # 不以「現在」代替（期末最後一刻會算錯期別）：改走查詢，以 IIS_Create_Date 補上
        raise ProviderError("ambiguous", "issued_at_missing", MSG_NO_ISSUED_AT)
    return IssueResult(
        number=str(result.get("InvoiceNo") or ""),
        random_number=str(result.get("RandomNumber") or ""),
        issued_at=issued_at,
        provider_ref=None,
    )


# --- 作廢、折讓 -----------------------------------------------------------------------------


def void_data(req: VoidRequest) -> dict[str, Any]:
    return {
        "InvoiceNo": req.number,
        "InvoiceDate": req.issued_on.isoformat(),
        "Reason": (req.reason.strip() or DEFAULT_VOID_REASON)[:REASON_MAX],
    }


def allowance_data(req: AllowanceRequest) -> dict[str, Any]:
    total = req.amount + req.tax_amount
    amounts = allocate(total, [line.amount for line in req.lines])
    return {
        "InvoiceNo": req.invoice_number,
        "InvoiceDate": req.invoice_issued_on.isoformat(),
        "AllowanceNotify": "E" if req.buyer_email else "N",
        "CustomerName": req.buyer_name or "",
        "NotifyMail": req.buyer_email or "",
        "NotifyPhone": "",
        "AllowanceAmount": total,
        "Items": _items(req.lines, amounts),
    }


def parse_allowance(result: dict[str, Any]) -> AllowanceResult:
    """沒有 IA_Date 時 `issued_at` 為 None：呼叫端以 IA_Allow_No 查詢折讓時間（GetAllowanceList），
    查不到才以現在代替（Task 5）。"""
    issued_at = parse_datetime(result.get("IA_Date"))
    no_date = issued_at is None and not result.get("IA_Allow_No")
    return AllowanceResult(
        provider_allowance_no=str(result.get("IA_Allow_No") or "") or None,
        issued_at=clock.utcnow() if no_date else issued_at,
    )


def void_allowance_data(req: VoidAllowanceRequest) -> dict[str, Any]:
    if not req.provider_allowance_no:
        raise ProviderError("rejected", "allowance_no_missing", MSG_NO_ALLOWANCE_NO)
    return {
        "InvoiceNo": req.invoice_number,
        "AllowanceNo": req.provider_allowance_no,
        "Reason": (req.reason.strip() or DEFAULT_ALLOWANCE_VOID_REASON)[:REASON_MAX],
    }


# --- 查詢、驗證 -----------------------------------------------------------------------------


def query_invoice_data(ref: ProviderRef) -> dict[str, Any]:
    return {"RelateNumber": ref.relate_number}


def parse_invoice_status(result: dict[str, Any]) -> ProviderStatus:
    number = str(result.get("IIS_Number") or "").strip()
    if not number:
        return ProviderStatus(found=False)
    issued_at = parse_datetime(result.get("IIS_Create_Date"))
    if issued_at is None:
        # 不以「現在」代替：跨期時會把期別與作廢期限算錯（Task 3 審查 m-1）
        raise ProviderError("ambiguous", "issued_at_missing", MSG_NO_ISSUED_AT)
    return ProviderStatus(
        found=True,
        number=number,
        random_number=str(result.get("IIS_Random_Number") or "") or None,
        issued_at=issued_at,
        uploaded=str(result.get("IIS_Upload_Status") or "").strip() == "1",
        voided=str(result.get("IIS_Invalid_Status") or "").strip() == "1"
        or str(result.get("IIS_Issue_Status") or "").strip() == "0",
    )


def query_allowance_data(ref: ProviderRef) -> dict[str, Any]:
    if not ref.provider_allowance_no:
        raise ProviderError("unsupported", "allowance_query_unavailable", MSG_QUERY_ALLOWANCE)
    return {"SearchType": "0", "AllowanceNo": ref.provider_allowance_no}


def parse_allowance_status(result: dict[str, Any], provider_allowance_no: str) -> ProviderStatus:
    infos = result.get("AllowanceInfo") or []
    for info in infos if isinstance(infos, list) else []:
        if isinstance(info, dict) and str(info.get("IA_Allow_No") or "") == provider_allowance_no:
            return ProviderStatus(
                found=True,
                issued_at=parse_datetime(info.get("IA_Date")),
                uploaded=str(info.get("IA_Upload_Status") or "").strip() == "1",
                voided=str(info.get("IA_Invalid_Status") or "").strip() == "1",
            )
    return ProviderStatus(found=False)


def barcode_data(code: str) -> dict[str, Any]:
    return {"BarCode": code}


def love_code_data(code: str) -> dict[str, Any]:
    return {"LoveCode": code}


def exists(result: dict[str, Any]) -> bool:
    return str(result.get("IsExist") or "").strip().upper() == "Y"
