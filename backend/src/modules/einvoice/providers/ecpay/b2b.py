"""綠界 B2B 電子發票（存證模式）的欄位對應（內部資料結構 ↔ 綠界 `Data`）。綠界的欄位名稱只出現
在這裡；信封與加密和 B2C 相同（`client.py`）。

**預設不使用**（裁定 T6-b2b-route REVISED）：買方有統編的發票走 B2C API（`b2c.py`「有統編的
發票」），這裡保留為能力，`EcpayProvider(b2b_storage=True)` 才會用到。

開工查證（2026-11-17 查閱綠界開發者文件 developers.ecpay.com.tw「B2B 電子發票 API 技術文件」
存證模式，各頁的 `.md` 版本）：
- 首頁 https://developers.ecpay.com.tw/24139/ ：B2B 分交換與存證兩種模式；**文件明白建議「開立
  對象是營業人、需要輸入買方統編時，串接 B2C 電子發票 API 即可，不需要特別串接 B2B」**（開立頁
  也重複這段）。B2B 發票由綠界在 7 天內上傳財政部。
- 交易對象維護 /24201/ → `/B2BInvoice/MaintainMerchantCustomerData`：「在串接此規格文件前，必須
  先用此 API 設定交易對象」（Identifier、CompanyName、TradingSlang、EmailAddress 必填，
  ExchangeMode `0` 存證）。**本 Task 沒有接這支**（介面沒有對應的方法，且買方 Email 不一定有），
  見下方「待確認」。
- 開立發票 /24230/ → `/B2BInvoice/Issue`：RelateNumber String(50)（大小寫視為相同）；
  CustomerIdentifier 必填；**沒有買方名稱欄位**（取自交易對象維護）；InvoiceTime
  `yyyy-mm-dd hh:mm:ss`（只接受過去 6 天內，要注意順時順號；不帶時以當下開立）；InvType `07`／`08`；
  TaxType 在 `07` 時只能 `1`、`2`、`3`（**沒有混合稅別 `9`**，也沒有 ItemTaxType）；TaxType `2` 時
  ClearanceMark（Number，`1` 非經海關出口、`2` 經海關出口），自 115-01-01 起 ZeroTaxRateReason
  （71–79）也必填；TaxType `3` 時 SpecialTaxType 填 `8`。**金額一律未稅**：ItemPrice「請固定填入
  未稅價」、ItemAmount 未稅（與 ItemCount×ItemPrice 差 1 以內）、SalesAmount＝ItemAmount 加總
  （不可為 0）、TaxAmount 必填（與 SalesAmount×稅率差 2 以內）、TotalAmount＝SalesAmount＋
  TaxAmount；ItemTax 選填（不上傳，只用來檢核稅額合計）。回應只有 InvoiceNumber、RandomNumber，
  **沒有開立時間**。
- 作廢發票 /24235/ → `/B2BInvoice/Invalid`：InvoiceNumber、InvoiceDate（`yyyy-mm-dd`）、Reason
  String(20)；已折讓的發票要先作廢折讓；奇數月 13 日後不能作廢前兩個月的發票。
- 賣方開立折讓發票 /24245/ → `/B2BInvoice/Allowance`：AllowanceDate（`yyyy-mm-dd hh:mm:ss`，6 天內，
  不帶時為當下）；TotalAmount 是**未稅**折讓合計（不可為 0）、TaxAmount 必填；Details[] 每列
  OriginalInvoiceNumber、OriginalInvoiceDate（`yyyy-mm-dd`）、OriginalSequenceNumber（要與原發票
  明細序號相同）、ItemName（要與原發票該列相同）、ItemCount、ItemPrice（都不可超過原發票）、
  ItemAmount（未稅）、Tax。回應 AllowanceNo（綠界折讓編號，16 碼），**沒有折讓日期**。
- 作廢折讓發票 /24253/ → `/B2BInvoice/CancelAllowance`（**不是** B2C 的 AllowanceInvalid）：
  AllowanceNo、Reason String(20)。
- 查詢發票 /24271/ → `/B2BInvoice/GetIssue`：InvoiceCategory `0`（銷項）、**InvoiceNumber 與
  InvoiceDate 必填**（RelateNumber 選填）；回應 `RtnData`（文件型別寫 String）內有 InvoiceNumber、
  InvoiceDate（`yyyy-mm-dd`，只有日期）、CreateDate（建檔時間 `yyyy-mm-dd hh:mm:ss`）、
  RandomNumber、Issue_Status（`0` 退回、`1` 開立）、Invalid_Status（`1` 已作廢）、
  **Upload_Status（`0` 未上傳、`1` 已上傳、`2` 上傳失敗）**。
- 查詢折讓發票 /24286/ → `/B2BInvoice/GetAllowance`：AllowanceNo；`RtnData` 有 AllowanceDate、
  Upload_Status、Invalid_Status。
- 查詢特定多筆發票 /62730/ → `/B2BInvoice/GetIssueList`：InvoiceType 必填，`1` 以發票號碼、`2` 以
  號碼區間（InvoiceStart、InvoiceEnd）查，另要 BeginDate、EndDate（DateType `2` 為建檔日期）；
  RelateNumber 可當篩選條件、回應每筆也帶 RelateNumber。**所以不知道號碼時，可以用 B2B 字軌的
  號碼區間＋送出日前後的日期查，再比對 RelateNumber**（fix round 1，I-2；本 Task 還沒有實作）。
- 註銷重開 /49927/ → `/B2BInvoice/VoidWithReIssue`：與 B2C 相同，沿用原發票號碼與開立時間，
  和我方流程不同，不接（`capabilities().cancel_for_reissue` 仍是 False）。
- 交易訊息代碼一覽表 /24319/：同 B2C，只列 5070350、1500047。

與本計畫不同之處（文件為準）：
- **B2B 的 GetIssue 不能只用 RelateNumber**（要發票號碼與日期）。以 GetIssueList 的號碼區間
  補查（見上）目前還沒有自動化：`EcpayProvider.query` 對沒有號碼的 B2B 存證查詢回
  `unsupported`（Task 3 的送出工作把查詢錯誤當成 `ambiguous`，發票停在 `issuing`、
  `needs_query`，絕不重開），開立被退回後也不做 B2C 那種補查。
- **開立與折讓的時間由我方帶入**（InvoiceTime、AllowanceDate＝送出當下的臺灣時間，到秒）：回應沒有
  時間，GetIssue 也不能事後以 RelateNumber 查；這是我方送出的值，不是以「現在」猜。文件建議開立
  時間不帶值，見「待確認」。
- **混合稅別不能開 B2B**：TaxType `9` 一律以 `rejected`（`b2b_mixed_tax`）退回。
- 明細金額：開立的 ItemAmount 是 Task 3 依稅別分攤的未稅金額，ItemPrice＝ItemAmount÷數量（最多
  7 位小數）；ItemTax 以稅額合計依明細金額比例分攤（零稅率、免稅為 0），讓兩者加總一致。
- 折讓：TotalAmount＝`amount`（未稅）、TaxAmount＝`tax_amount`；兩者都依明細金額比例分攤到各列
  （ItemAmount、Tax），不論呼叫端給的明細是含稅或未稅。OriginalSequenceNumber 用 `IssueLine.seq`、
  ItemName 用 `IssueLine.description`：呼叫端要給原發票的序號與品名。
- `ProviderStatus.uploaded` 取 Upload_Status `1`；`2`（上傳失敗）視為未上傳。查詢的開立時間：
  CreateDate 與 InvoiceDate 同一天時用 CreateDate，否則用 InvoiceDate 的 00:00（臺灣時間）。

文件沒寫、待以綠界測試帳號確認：
- 交易對象沒有先維護時開立會不會被退回、代碼為何（若一定要，需另外決定在哪裡維護交易對象）。
- GetIssue 只帶 RelateNumber（不帶號碼與日期）是否可查；可以的話就能補上「不知道成功沒有」的補查。
- 帶入 InvoiceTime 時「順時順號」怎麼檢查（多個工作同時送出、秒數相同或先後顛倒會不會被退回）。
- `RtnData` 實際是 JSON 物件還是 JSON 字串（兩種都接受）；B2B 的 RelateNumber 重複代碼是否也是
  10000009；Reason 以字或位元組計算（同 B2C）。
"""

import json
from datetime import date, datetime, time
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
from src.modules.einvoice.providers.ecpay.b2c import (
    DEFAULT_ALLOWANCE_VOID_REASON,
    DEFAULT_VOID_REASON,
    INV_TYPE_GENERAL,
    REASON_MAX,
    SPECIAL_TAX_EXEMPT,
    _number,
    _price,
    parse_datetime,
)
from src.modules.erp.common.pricing import allocate

ISSUE = "/B2BInvoice/Issue"
INVALID = "/B2BInvoice/Invalid"
ALLOWANCE = "/B2BInvoice/Allowance"
CANCEL_ALLOWANCE = "/B2BInvoice/CancelAllowance"
GET_ISSUE = "/B2BInvoice/GetIssue"
GET_ALLOWANCE = "/B2BInvoice/GetAllowance"
WRITE_PATHS = frozenset({ISSUE, INVALID, ALLOWANCE, CANCEL_ALLOWANCE})

# 查詢發票的 InvoiceCategory：0＝銷項
CATEGORY_SALES = 0
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
_SINGLE_TAX_TYPES = frozenset({"1", "2", "3"})

MSG_MIXED_TAX = (
    "綠界的 B2B 發票不能在同一張裡混合應稅與零稅率或免稅。請把不同稅別的品項分開開立後再重送。"
)
MSG_NO_TAX_ID = "B2B 發票需要買方統一編號。請補上統一編號後再重送。"
MSG_NO_NUMBER = "綠界回覆開立成功，但沒有回傳發票號碼；請到綠界廠商後台確認這張發票。"
MSG_NO_ALLOWANCE_NO = "沒有綠界的折讓編號，無法處理這張 B2B 折讓。請到綠界廠商後台確認。"
MSG_QUERY_NEEDS_NUMBER = (
    "還沒有發票號碼，系統目前還不會自動向綠界確認這張 B2B 發票是否已經開立。"
    "請到綠界廠商後台以自訂編號查詢後，再處理這張發票。"
)
MSG_QUERY_ALLOWANCE = (
    "沒有綠界的折讓編號，無法向綠界查詢這張 B2B 折讓。請到綠界廠商後台確認是否已經開立。"
)
MSG_RTN_DATA = "綠界回覆查詢成功，但回應的資料無法解讀；系統會稍後再查詢。"
MSG_RETURNED = "綠界顯示這張 B2B 發票已被退回；請到綠界廠商後台確認後再處理。"
MSG_NO_ISSUED_AT = "綠界沒有回傳這張 B2B 發票的開立日期；系統會稍後再查詢。"


def send_time() -> datetime:
    """送出當下的臺灣時間（到秒），同時是送給綠界的 InvoiceTime／AllowanceDate。"""
    return clock.utcnow().astimezone(TAIPEI).replace(microsecond=0)


def _reason(text: str, default: str) -> str:
    return (text.strip() or default)[:REASON_MAX]


def _items(lines: list[IssueLine], amounts: list[int], taxes: list[int]) -> list[dict[str, Any]]:
    return [
        {
            "ItemSeq": line.seq,
            "ItemName": line.description,
            "ItemCount": _number(line.qty),
            "ItemWord": line.unit,
            "ItemPrice": _price(amounts[i], line.qty),
            "ItemAmount": amounts[i],
            "ItemTax": taxes[i],
            "ItemRemark": line.remark or "",
        }
        for i, line in enumerate(lines)
    ]


# --- 開立 ---------------------------------------------------------------------------------


def issue_data(req: IssueRequest, invoice_time: datetime) -> dict[str, Any]:
    if req.tax_type not in _SINGLE_TAX_TYPES:
        raise ProviderError("rejected", "b2b_mixed_tax", MSG_MIXED_TAX)
    if not req.buyer_tax_id:
        raise ProviderError("rejected", "b2b_tax_id_missing", MSG_NO_TAX_ID)
    amounts = [line.amount for line in req.lines]
    sales = req.sales_amount + req.zero_tax_sales_amount + req.free_tax_sales_amount
    taxes = allocate(req.tax_amount, amounts) if req.tax_type == "1" else [0] * len(amounts)
    data: dict[str, Any] = {
        "RelateNumber": req.relate_number,
        "InvoiceTime": invoice_time.strftime(_TIME_FORMAT),
        "CustomerIdentifier": req.buyer_tax_id,
        "CustomerEmail": req.buyer_email or "",
        "CustomerAddress": req.buyer_address or "",
        "InvType": INV_TYPE_GENERAL,
        "TaxType": req.tax_type,
        "SalesAmount": sales,
        "TaxAmount": req.tax_amount,
        "TotalAmount": req.total_amount,
        "InvoiceRemark": req.remark or "",
        "Items": _items(req.lines, amounts, taxes),
    }
    if req.tax_type == "2":
        data["ClearanceMark"] = (
            int(req.customs_clearance_mark) if req.customs_clearance_mark else ""
        )
        if req.zero_tax_reason:
            data["ZeroTaxRateReason"] = req.zero_tax_reason
    if req.tax_type == "3":
        data["SpecialTaxType"] = SPECIAL_TAX_EXEMPT
    return data


def parse_issue(result: dict[str, Any], invoice_time: datetime) -> IssueResult:
    number = str(result.get("InvoiceNumber") or "").strip()
    if not number:
        raise ProviderError("ambiguous", "b2b_number_missing", MSG_NO_NUMBER)
    return IssueResult(
        number=number,
        random_number=str(result.get("RandomNumber") or ""),
        issued_at=invoice_time,
        provider_ref=None,
    )


# --- 作廢、折讓 -----------------------------------------------------------------------------


def void_data(req: VoidRequest) -> dict[str, Any]:
    return {
        "InvoiceNumber": req.number,
        "InvoiceDate": req.issued_on.isoformat(),
        "Reason": _reason(req.reason, DEFAULT_VOID_REASON),
    }


def allowance_data(req: AllowanceRequest, allowance_time: datetime) -> dict[str, Any]:
    weights = [line.amount for line in req.lines]
    amounts = allocate(req.amount, weights)
    taxes = allocate(req.tax_amount, weights)
    details = [
        {
            "OriginalInvoiceNumber": req.invoice_number,
            "OriginalInvoiceDate": req.invoice_issued_on.isoformat(),
            "OriginalSequenceNumber": line.seq,
            "ItemName": line.description,
            "ItemCount": _number(line.qty),
            "ItemPrice": _price(amounts[i], line.qty),
            "ItemAmount": amounts[i],
            "Tax": taxes[i],
        }
        for i, line in enumerate(req.lines)
    ]
    return {
        "AllowanceDate": allowance_time.strftime(_TIME_FORMAT),
        "CustomerEmail": req.buyer_email or "",
        "TaxAmount": req.tax_amount,
        "TotalAmount": req.amount,
        "Details": details,
    }


def parse_allowance(result: dict[str, Any], allowance_time: datetime) -> AllowanceResult:
    return AllowanceResult(
        provider_allowance_no=str(result.get("AllowanceNo") or "").strip() or None,
        issued_at=allowance_time,
    )


def void_allowance_data(req: VoidAllowanceRequest) -> dict[str, Any]:
    if not req.provider_allowance_no:
        raise ProviderError("rejected", "allowance_no_missing", MSG_NO_ALLOWANCE_NO)
    return {
        "AllowanceNo": req.provider_allowance_no,
        "Reason": _reason(req.reason, DEFAULT_ALLOWANCE_VOID_REASON),
    }


# --- 查詢 ---------------------------------------------------------------------------------


def query_invoice_data(ref: ProviderRef) -> dict[str, Any]:
    if not ref.number or ref.issued_on is None:
        raise ProviderError("unsupported", "b2b_query_needs_number", MSG_QUERY_NEEDS_NUMBER)
    return {
        "InvoiceCategory": CATEGORY_SALES,
        "InvoiceNumber": ref.number,
        "InvoiceDate": ref.issued_on.isoformat(),
        "RelateNumber": ref.relate_number,
    }


def rtn_data(result: dict[str, Any]) -> dict[str, Any]:
    """`RtnData`：文件型別寫 String，可能是 JSON 字串或物件。空白或沒有時當成沒有資料；
    有值但解不開時（綠界回成功卻讀不懂）拋 `ambiguous`，不當成查無資料（fix round 1，M-1）。"""
    raw = result.get("RtnData")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    if not isinstance(raw, dict):
        raise ProviderError("ambiguous", "b2b_rtn_data_invalid", MSG_RTN_DATA)
    return raw


def _date(value: Any) -> date | None:
    text = str(value or "").strip()[:10].replace("/", "-")
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _issued_at(data: dict[str, Any]) -> datetime | None:
    day = _date(data.get("InvoiceDate"))
    if day is None:
        return None
    created = parse_datetime(data.get("CreateDate"))
    if created is not None and created.date() == day:
        return created
    return datetime.combine(day, time(0, 0), tzinfo=TAIPEI)


def parse_invoice_status(result: dict[str, Any]) -> ProviderStatus:
    data = rtn_data(result)
    number = str(data.get("InvoiceNumber") or "").strip()
    if not number:
        return ProviderStatus(found=False)
    if str(data.get("Issue_Status") or "").strip() == "0":
        # Issue_Status 0 是「發票退回」（交換模式買方的動作），不是作廢（fix round 1，M-4）
        raise ProviderError("ambiguous", "b2b_returned", MSG_RETURNED)
    issued_at = _issued_at(data)
    if issued_at is None:
        raise ProviderError("ambiguous", "issued_at_missing", MSG_NO_ISSUED_AT)
    return ProviderStatus(
        found=True,
        number=number,
        random_number=str(data.get("RandomNumber") or "") or None,
        issued_at=issued_at,
        uploaded=str(data.get("Upload_Status") or "").strip() == "1",
        voided=str(data.get("Invalid_Status") or "").strip() == "1",
    )


def query_allowance_data(ref: ProviderRef) -> dict[str, Any]:
    if not ref.provider_allowance_no:
        raise ProviderError("unsupported", "allowance_query_unavailable", MSG_QUERY_ALLOWANCE)
    return {"AllowanceNo": ref.provider_allowance_no}


def parse_allowance_status(result: dict[str, Any], provider_allowance_no: str) -> ProviderStatus:
    data = rtn_data(result)
    if str(data.get("AllowanceNo") or "").strip() != provider_allowance_no:
        return ProviderStatus(found=False)
    issued_at = parse_datetime(data.get("AllowanceDate"))
    if issued_at is None:
        day = _date(data.get("AllowanceDate"))
        issued_at = datetime.combine(day, time(0, 0), tzinfo=TAIPEI) if day else None
    return ProviderStatus(
        found=True,
        issued_at=issued_at,
        uploaded=str(data.get("Upload_Status") or "").strip() == "1",
        voided=str(data.get("Invalid_Status") or "").strip() == "1",
    )
