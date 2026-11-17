"""綠界電子發票的測試替身（單元測試以 `httpx.MockTransport`、端對端以 `stub_server`）。

照綠界文件的信封與加密（見 `client.py`、`b2c.py`、`b2b.py`、`tracks.py`）回應，狀態都在程序內：
- 金鑰是自編的假值 `STUB_*`（不是綠界的測試帳號），特店編號或加密不符時回 `TransCode` 錯誤；
- 開立以 RelateNumber 去重（大小寫視為相同，與綠界相同），重複時回 `DUPLICATE_CODE`；
  字軌 `ST` 依序配號；`received` 依序記下每個請求 `{"path", "data"}`（解密後的 `Data`）；
- 模式（`set_mode`）：`ok`；`down`（一律拋 `httpx.ConnectError`，直到改回 `ok`）；
  `timeout_after_commit`（下一個寫入類請求照常處理、記下後拋 `httpx.ReadTimeout`，只一次）；
  `reject_next`（下一個寫入類請求以指定代碼與訊息退回、不處理，只一次）。
- 查無資料的代碼 `NOT_FOUND_CODE` 是替身自編的（綠界文件沒有列出）。
- B2B 存證（Task 6）：開立、作廢、折讓、作廢折讓、查詢（`RtnData` 以 JSON 字串回傳），B2B 發票
  與 B2C 共用 `ST` 配號；開立時間取請求的 InvoiceTime。
- 字軌（Task 6）：`add_gov_allocation` 設定大平台授權的號碼、`add_track_setting` 設定已在綠界的
  字軌；`default_tracks` 為 True（預設）時，每一期的 B2C 字軌另有一段 `ST00000000`–`ST00000999`
  （使用中，已用張數＝替身已配出的號碼數，跨期、B2C 與 B2B 共用同一個計數）；授權配號或字軌
  查詢沒有資料時回非 1 代碼（`NOT_FOUND_CODE`）。停用、待審核、審核不通過的字軌不能改狀態。
- 有統編的 B2C 開立檢查列印與載具規則，以及自行帶入的 TaxAmount 與綠界算法差距不超過 1 元。
- 新增字軌的狀態是未啟用，要再呼叫啟用。
"""

import json
import threading
from decimal import Decimal
from typing import Any, Literal

import httpx

from src.core import clock
from src.modules.einvoice.periods import TAIPEI
from src.modules.einvoice.providers.ecpay import b2b, b2c, tracks
from src.modules.einvoice.providers.ecpay.crypto import decrypt_data, encrypt_data

STUB_MERCHANT_ID = "STUB0001"
STUB_HASH_KEY = "STUBHASHKEY12345"
STUB_HASH_IV = "STUBHASHIV123456"
TRACK = "ST"
# 綠界官方 GitHub（ECPay-API-Skill）列的 RelateNumber 重複代碼
DUPLICATE_CODE = 10000009
# 綠界文件的統一編號檢查碼錯誤
TAX_ID_CODE = 1200125
# 替身自編
NOT_FOUND_CODE = 1600003
AMOUNT_MISMATCH_CODE = 10000002

Mode = Literal["ok", "down", "timeout_after_commit", "reject_next"]
MODES: tuple[str, ...] = ("ok", "down", "timeout_after_commit", "reject_next")
TRACK_DEFAULT_END = 999
# 替身自編：字軌區間與已設定的重疊
TRACK_OVERLAP_CODE = 5070351
# 替身自編：字軌狀態不可變更、或狀態值不正確
TRACK_STATUS_CODE = 5070352
_TRACK_WRITES = {
    tracks.path(category, action) for category in ("b2c", "b2b") for action in tracks.WRITE_ACTIONS
}
WRITE_PATHS = frozenset(
    {b2c.ISSUE, b2c.INVALID, b2c.ALLOWANCE, b2c.ALLOWANCE_INVALID, *b2b.WRITE_PATHS, *_TRACK_WRITES}
)
_FMT = "%Y-%m-%d %H:%M:%S"


def _now_text() -> str:
    return clock.utcnow().astimezone(TAIPEI).strftime(_FMT)


class EcpayStub:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.received: list[dict[str, Any]] = []
        self.mode: Mode = "ok"
        self.reject_code = TAX_ID_CODE
        self.reject_message = "統一編號檢查碼驗證失敗，請再確認"
        self.invoices: dict[str, dict[str, Any]] = {}
        self.allowances: dict[str, dict[str, Any]] = {}
        self.missing_barcodes: set[str] = set()
        self.missing_love_codes: set[str] = set()
        self._next_no = 0
        self._next_allowance = 0
        self._next_track = 0
        self.default_tracks = True
        self.gov_allocations: list[dict[str, Any]] = []
        self.track_settings: list[dict[str, Any]] = []

    # --- 測試用的操作 -------------------------------------------------------------------------

    def set_mode(self, mode: Mode, *, code: int | None = None, message: str | None = None) -> None:
        if mode not in MODES:
            raise ValueError(f"不認得的替身模式：{mode}")
        with self._lock:
            self.mode = mode
            if mode == "reject_next":
                self.reject_code = TAX_ID_CODE if code is None else code
                self.reject_message = message or "統一編號檢查碼驗證失敗，請再確認"

    def mark_uploaded(self, number: str) -> None:
        with self._lock:
            for invoice in self.invoices.values():
                if invoice["number"] == number:
                    invoice["uploaded"] = True

    def add_gov_allocation(
        self, period: str, header: str, start: int, end: int, inv_type: str = "07"
    ) -> None:
        """大平台授權給綠界的號碼（GetGovInvoiceWordSetting 會列出）。"""
        year, term = tracks.year_term(period)
        with self._lock:
            self.gov_allocations.append(
                {
                    "year": year,
                    "term": term,
                    "header": header,
                    "start": start,
                    "end": end,
                    "inv_type": inv_type,
                }
            )

    def add_track_setting(
        self,
        period: str,
        header: str,
        start: int,
        end: int,
        *,
        used: int = 0,
        status: str = "2",
        category: int = 1,
    ) -> str:
        """已設定在綠界的字軌（GetInvoiceWordSetting 會列出），回傳 TrackID。"""
        year, term = tracks.year_term(period)
        with self._lock:
            return self._new_setting(year, term, category, "07", header, start, end, used, status)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def data_of(self, path: str) -> list[dict[str, Any]]:
        """某支 API 收到的 `Data`（依序）。"""
        return [r["data"] for r in self.received if r["path"] == path]

    # --- 處理請求 -----------------------------------------------------------------------------

    def _reply(self, outer: dict[str, Any], status: int = 200) -> httpx.Response:
        return httpx.Response(status, json=outer)

    def _transport_error(self, message: str) -> httpx.Response:
        return self._reply(
            {
                "MerchantID": "",
                "RpHeader": {"Timestamp": int(clock.utcnow().timestamp())},
                "TransCode": 999,
                "TransMsg": message,
                "Data": "",
            }
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.mode == "down":
            raise httpx.ConnectError("綠界替身：暫停服務", request=request)
        path = request.url.path
        try:
            outer = json.loads(request.content)
        except ValueError:
            return self._transport_error("請求不是 JSON")
        if not isinstance(outer, dict) or outer.get("MerchantID") != STUB_MERCHANT_ID:
            return self._transport_error("特店編號不正確")
        try:
            data = decrypt_data(str(outer.get("Data") or ""), STUB_HASH_KEY, STUB_HASH_IV)
        except ValueError:
            return self._transport_error("Data 解密失敗")
        if data.get("MerchantID") != STUB_MERCHANT_ID:
            return self._transport_error("Data 的特店編號不正確")
        write = path in WRITE_PATHS
        timeout = False
        with self._lock:
            self.received.append({"path": path, "data": data})
            if write and self.mode == "reject_next":
                self.mode = "ok"
                result: dict[str, Any] = {
                    "RtnCode": self.reject_code,
                    "RtnMsg": self.reject_message,
                }
            else:
                if write and self.mode == "timeout_after_commit":
                    self.mode = "ok"
                    timeout = True
                result = self._dispatch(path, data)
        if timeout:
            raise httpx.ReadTimeout("綠界替身：處理完但不回應", request=request)
        return self._reply(
            {
                "MerchantID": STUB_MERCHANT_ID,
                "RpHeader": {"Timestamp": int(clock.utcnow().timestamp())},
                "TransCode": 1,
                "TransMsg": "",
                "Data": encrypt_data(result, STUB_HASH_KEY, STUB_HASH_IV),
            }
        )

    def _dispatch(self, path: str, data: dict[str, Any]) -> dict[str, Any]:
        handlers = {
            b2c.ISSUE: self._issue,
            b2c.INVALID: self._invalid,
            b2c.ALLOWANCE: self._allowance,
            b2c.ALLOWANCE_INVALID: self._allowance_invalid,
            b2c.GET_ISSUE: self._get_issue,
            b2c.GET_ALLOWANCE_LIST: self._get_allowance_list,
            b2c.CHECK_BARCODE: self._check_barcode,
            b2c.CHECK_LOVE_CODE: self._check_love_code,
        }
        handlers.update(
            {
                b2b.ISSUE: self._b2b_issue,
                b2b.INVALID: self._b2b_invalid,
                b2b.ALLOWANCE: self._b2b_allowance,
                b2b.CANCEL_ALLOWANCE: self._b2b_cancel_allowance,
                b2b.GET_ISSUE: self._b2b_get_issue,
                b2b.GET_ALLOWANCE: self._b2b_get_allowance,
            }
        )
        for category in ("b2c", "b2b"):
            code = tracks.CATEGORY_CODES[category]
            handlers[tracks.path(category, tracks.GOV)] = self._gov_word_setting
            handlers[tracks.path(category, tracks.SETTINGS)] = self._word_setting
            handlers[tracks.path(category, tracks.ADD)] = lambda data, code=code: (
                self._add_word_setting(data, code)
            )
            handlers[tracks.path(category, tracks.UPDATE_STATUS)] = self._update_word_status
        handler = handlers.get(path)
        if handler is None:
            return {"RtnCode": NOT_FOUND_CODE, "RtnMsg": f"替身沒有這支 API：{path}"}
        return handler(data)

    # 以下由 handle 在持有鎖時呼叫

    def _find_number(self, number: str, kind: str) -> dict[str, Any] | None:
        return next(
            (i for i in self.invoices.values() if i["number"] == number and i["kind"] == kind),
            None,
        )

    def _new_number(self) -> tuple[str, str]:
        number = f"{TRACK}{self._next_no:08d}"
        self._next_no += 1
        return number, f"{(self._next_no * 7919) % 10000:04d}"

    def _issue(self, data: dict[str, Any]) -> dict[str, Any]:
        relate = str(data.get("RelateNumber") or "").upper()
        if not relate:
            return {"RtnCode": AMOUNT_MISMATCH_CODE, "RtnMsg": "RelateNumber 必填"}
        if relate in self.invoices:
            return {"RtnCode": DUPLICATE_CODE, "RtnMsg": "特店自訂編號重複"}
        items = data.get("Items") or []
        total = sum(float(item.get("ItemAmount") or 0) for item in items)
        if round(total) != int(data.get("SalesAmount") or 0):
            return {"RtnCode": AMOUNT_MISMATCH_CODE, "RtnMsg": "商品合計與發票金額不符"}
        problem = self._check_tax_id(data) or self._check_tax_amount(data)
        if problem:
            return {"RtnCode": AMOUNT_MISMATCH_CODE, "RtnMsg": problem}
        number, random = self._new_number()
        created = _now_text()
        self.invoices[relate] = {
            "kind": "b2c",
            "number": number,
            "random": random,
            "created": created,
            "voided": False,
            "uploaded": False,
            "data": data,
        }
        invoice = self.invoices[relate]
        return {
            "RtnCode": 1,
            "RtnMsg": "開立發票成功",
            "InvoiceNo": number,
            "InvoiceDate": created,
            "RandomNumber": invoice["random"],
        }

    @staticmethod
    def _check_tax_id(data: dict[str, Any]) -> str | None:
        """有統編時的規則（/7896/）：不能捐贈；載具空白時 Print 只能 1，載具 1、2 時只能 0；
        Print=1 時名稱與地址必填。"""
        tax_id = str(data.get("CustomerIdentifier") or "")
        if not tax_id:
            return None
        if len(tax_id) != 8 or not tax_id.isdigit():
            return "統一編號格式不正確"
        carrier, printed = str(data.get("CarrierType") or ""), str(data.get("Print") or "")
        if str(data.get("Donation")) == "1":
            return "有統一編號時不能捐贈"
        if (carrier == "" and printed != "1") or (carrier in ("1", "2") and printed != "0"):
            return "統一編號發票的列印註記與載具不符"
        if printed == "1" and not (data.get("CustomerName") and data.get("CustomerAddr")):
            return "列印時客戶名稱與地址必填"
        return None

    @staticmethod
    def _check_tax_amount(data: dict[str, Any]) -> str | None:
        """自行帶入 TaxAmount 時，與綠界算法（應稅含稅小計 ÷ 1.05 × 0.05 四捨五入）差距不得
        超過 1 元（/7896/）。"""
        if "TaxAmount" not in data:
            return None
        tax_type = str(data.get("TaxType") or "")
        items = data.get("Items") or []
        if tax_type == "9":
            gross = sum(
                Decimal(str(i.get("ItemAmount") or 0))
                for i in items
                if str(i.get("ItemTaxType")) == "1"
            )
        elif tax_type == "1":
            gross = sum(Decimal(str(i.get("ItemAmount") or 0)) for i in items)
        else:
            gross = Decimal(0)
        expected = int(Decimal(gross) / 21 + Decimal("0.5"))
        if abs(int(data.get("TaxAmount") or 0) - expected) > 1:
            return "稅額與綠界計算的差距超過 1 元"
        return None

    def _invalid(self, data: dict[str, Any]) -> dict[str, Any]:
        invoice = self._find_number(str(data.get("InvoiceNo") or ""), "b2c")
        if invoice is None:
            return {"RtnCode": NOT_FOUND_CODE, "RtnMsg": "查無發票資料"}
        invoice["voided"] = True
        return {"RtnCode": 1, "RtnMsg": "作廢發票成功", "InvoiceNo": invoice["number"]}

    def _allowance(self, data: dict[str, Any]) -> dict[str, Any]:
        invoice = self._find_number(str(data.get("InvoiceNo") or ""), "b2c")
        if invoice is None:
            return {"RtnCode": NOT_FOUND_CODE, "RtnMsg": "查無發票資料"}
        amount = int(data.get("AllowanceAmount") or 0)
        items_total = sum(float(item.get("ItemAmount") or 0) for item in data.get("Items") or [])
        if amount <= 0 or round(items_total) != amount:
            return {"RtnCode": AMOUNT_MISMATCH_CODE, "RtnMsg": "折讓金額不符"}
        self._next_allowance += 1
        now = clock.utcnow().astimezone(TAIPEI)
        allow_no = f"{now:%Y%m%d%H%M}{self._next_allowance:04d}"
        created = now.strftime(_FMT)
        self.allowances[allow_no] = {
            "invoice_no": invoice["number"],
            "created": created,
            "amount": amount,
            "voided": False,
            "uploaded": False,
        }
        return {
            "RtnCode": 1,
            "RtnMsg": "折讓單資料新增成功",
            "IA_Allow_No": allow_no,
            "IA_Invoice_No": invoice["number"],
            "IA_Date": created,
            "IA_Remain_Allowance_Amt": 0,
        }

    def _allowance_invalid(self, data: dict[str, Any]) -> dict[str, Any]:
        allowance = self.allowances.get(str(data.get("AllowanceNo") or ""))
        if allowance is None or allowance["invoice_no"] != data.get("InvoiceNo"):
            return {"RtnCode": NOT_FOUND_CODE, "RtnMsg": "查無折讓資料"}
        allowance["voided"] = True
        return {"RtnCode": 1, "RtnMsg": "作廢折讓成功", "IA_Invoice_No": allowance["invoice_no"]}

    def _get_issue(self, data: dict[str, Any]) -> dict[str, Any]:
        invoice = self.invoices.get(str(data.get("RelateNumber") or "").upper())
        if invoice is None or invoice["kind"] != "b2c":
            return {"RtnCode": NOT_FOUND_CODE, "RtnMsg": "查無發票資料"}
        return {
            "RtnCode": 1,
            "RtnMsg": "查詢成功",
            "IIS_Number": invoice["number"],
            "IIS_Relate_Number": invoice["data"].get("RelateNumber"),
            "IIS_Random_Number": invoice["random"],
            "IIS_Create_Date": invoice["created"],
            "IIS_Issue_Status": "1",
            "IIS_Invalid_Status": "1" if invoice["voided"] else "0",
            "IIS_Upload_Status": "1" if invoice["uploaded"] else "0",
            "IIS_Sales_Amount": invoice["data"].get("SalesAmount"),
        }

    def _get_allowance_list(self, data: dict[str, Any]) -> dict[str, Any]:
        allow_no = str(data.get("AllowanceNo") or "")
        allowance = self.allowances.get(allow_no)
        if str(data.get("SearchType")) != "0" or allowance is None:
            return {"RtnCode": NOT_FOUND_CODE, "RtnMsg": "查無折讓資料"}
        return {
            "RtnCode": 1,
            "RtnMsg": "查詢成功",
            "AllowanceInfo": [
                {
                    "IA_Allow_No": allow_no,
                    "IA_Date": allowance["created"],
                    "IA_Invoice_No": allowance["invoice_no"],
                    "IA_Invalid_Status": "1" if allowance["voided"] else "0",
                    "IA_Upload_Status": "1" if allowance["uploaded"] else "0",
                    "IA_Total_Tax_Amount": allowance["amount"],
                }
            ],
        }

    def _check_barcode(self, data: dict[str, Any]) -> dict[str, Any]:
        code = str(data.get("BarCode") or "")
        return {
            "RtnCode": 1,
            "RtnMsg": "",
            "IsExist": "N" if code in self.missing_barcodes else "Y",
        }

    def _check_love_code(self, data: dict[str, Any]) -> dict[str, Any]:
        code = str(data.get("LoveCode") or "")
        if code in self.missing_love_codes:
            return {"RtnCode": 1, "RtnMsg": "成功取得查詢結果", "IsExist": "N", "OrganName": ""}
        return {
            "RtnCode": 1,
            "RtnMsg": "成功取得查詢結果",
            "IsExist": "Y",
            "OrganName": "替身基金會",
        }

    # --- B2B 存證（Task 6）----------------------------------------------------------------------

    def _b2b_issue(self, data: dict[str, Any]) -> dict[str, Any]:
        relate = str(data.get("RelateNumber") or "").upper()
        tax_id = str(data.get("CustomerIdentifier") or "")
        if not relate or len(tax_id) != 8 or not tax_id.isdigit():
            return {"RtnCode": AMOUNT_MISMATCH_CODE, "RtnMsg": "RelateNumber 或買方統編不正確"}
        if relate in self.invoices:
            return {"RtnCode": DUPLICATE_CODE, "RtnMsg": "特店自訂編號重複"}
        items_total = sum(float(item.get("ItemAmount") or 0) for item in data.get("Items") or [])
        sales = int(data.get("SalesAmount") or 0)
        tax = int(data.get("TaxAmount") or 0)
        if str(data.get("TaxType") or "") not in ("1", "2", "3"):
            return {"RtnCode": AMOUNT_MISMATCH_CODE, "RtnMsg": "B2B 課稅別只能是 1、2、3"}
        if (
            sales <= 0
            or round(items_total) != sales
            or int(data.get("TotalAmount") or 0) != (sales + tax)
        ):
            return {"RtnCode": AMOUNT_MISMATCH_CODE, "RtnMsg": "商品合計與發票金額不符"}
        number, random = self._new_number()
        self.invoices[relate] = {
            "kind": "b2b",
            "number": number,
            "random": random,
            "created": str(data.get("InvoiceTime") or "") or _now_text(),
            "voided": False,
            "uploaded": False,
            "data": data,
        }
        return {"RtnCode": 1, "RtnMsg": "新增成功", "InvoiceNumber": number, "RandomNumber": random}

    def _b2b_invalid(self, data: dict[str, Any]) -> dict[str, Any]:
        invoice = self._find_number(str(data.get("InvoiceNumber") or ""), "b2b")
        if invoice is None or invoice["created"][:10] != data.get("InvoiceDate"):
            return {"RtnCode": NOT_FOUND_CODE, "RtnMsg": "查無發票資料"}
        invoice["voided"] = True
        return {"RtnCode": 1, "RtnMsg": "新增成功"}

    def _b2b_allowance(self, data: dict[str, Any]) -> dict[str, Any]:
        details = data.get("Details") or []
        if not details:
            return {"RtnCode": AMOUNT_MISMATCH_CODE, "RtnMsg": "Details 必填"}
        invoice = self._find_number(str(details[0].get("OriginalInvoiceNumber") or ""), "b2b")
        if invoice is None:
            return {"RtnCode": NOT_FOUND_CODE, "RtnMsg": "查無發票資料"}
        amount = int(data.get("TotalAmount") or 0)
        items_total = sum(float(d.get("ItemAmount") or 0) for d in details)
        if amount <= 0 or round(items_total) != amount:
            return {"RtnCode": AMOUNT_MISMATCH_CODE, "RtnMsg": "折讓金額不符"}
        self._next_allowance += 1
        now = clock.utcnow().astimezone(TAIPEI)
        allow_no = f"{now:%Y%m%d%H%M}{self._next_allowance:04d}"
        self.allowances[allow_no] = {
            "invoice_no": invoice["number"],
            "created": str(data.get("AllowanceDate") or "") or now.strftime(_FMT),
            "amount": amount,
            "tax": int(data.get("TaxAmount") or 0),
            "voided": False,
            "uploaded": False,
            "kind": "b2b",
        }
        return {"RtnCode": 1, "RtnMsg": "", "AllowanceNo": allow_no, "AllowanceNumber": allow_no}

    def _b2b_cancel_allowance(self, data: dict[str, Any]) -> dict[str, Any]:
        allowance = self.allowances.get(str(data.get("AllowanceNo") or ""))
        if allowance is None or allowance.get("kind") != "b2b":
            return {"RtnCode": NOT_FOUND_CODE, "RtnMsg": "查無折讓資料"}
        allowance["voided"] = True
        return {"RtnCode": 1, "RtnMsg": "新增成功"}

    def _b2b_get_issue(self, data: dict[str, Any]) -> dict[str, Any]:
        invoice = self._find_number(str(data.get("InvoiceNumber") or ""), "b2b")
        if invoice is None or invoice["created"][:10] != data.get("InvoiceDate"):
            return {"RtnCode": NOT_FOUND_CODE, "RtnMsg": "查無發票資料"}
        sent = invoice["data"]
        rtn = {
            "InvoiceNumber": invoice["number"],
            "InvoiceDate": invoice["created"][:10],
            "RelateNumber": sent.get("RelateNumber"),
            "Buyer_Identifier": sent.get("CustomerIdentifier"),
            "TaxType": int(sent.get("TaxType") or 1),
            "SalesAmount": sent.get("SalesAmount"),
            "TaxAmount": sent.get("TaxAmount"),
            "TotalAmount": sent.get("TotalAmount"),
            "CreateDate": invoice["created"],
            "Issue_Status": "1",
            "Invalid_Status": "1" if invoice["voided"] else "0",
            "Upload_Status": "1" if invoice["uploaded"] else "0",
            "ExchangeMode": "0",
            "RandomNumber": invoice["random"],
        }
        return {"RtnCode": 1, "RtnMsg": "查詢成功", "RtnData": json.dumps(rtn, ensure_ascii=False)}

    def _b2b_get_allowance(self, data: dict[str, Any]) -> dict[str, Any]:
        allow_no = str(data.get("AllowanceNo") or "")
        allowance = self.allowances.get(allow_no)
        if allowance is None or allowance.get("kind") != "b2b":
            return {"RtnCode": NOT_FOUND_CODE, "RtnMsg": "查無折讓資料"}
        rtn = {
            "AllowanceNo": allow_no,
            "AllowanceDate": allowance["created"],
            "TotalAmount": allowance["amount"],
            "TaxAmount": allowance["tax"],
            "Upload_Status": "1" if allowance["uploaded"] else "0",
            "Invalid_Status": "1" if allowance["voided"] else "0",
        }
        return {"RtnCode": 1, "RtnMsg": "查詢成功", "RtnData": json.dumps(rtn, ensure_ascii=False)}

    # --- 字軌（Task 6）-------------------------------------------------------------------------

    def _new_setting(
        self,
        year: str,
        term: int,
        category: int,
        inv_type: str,
        header: str,
        start: int,
        end: int,
        used: int,
        status: str,
    ) -> str:
        self._next_track += 1
        track_id = f"{self._next_track:010d}"
        self.track_settings.append(
            {
                "track_id": track_id,
                "year": year,
                "term": term,
                "category": category,
                "inv_type": inv_type,
                "header": header,
                "start": start,
                "end": end,
                "used": used,
                "status": status,
            }
        )
        return track_id

    def _gov_word_setting(self, data: dict[str, Any]) -> dict[str, Any]:
        year = str(data.get("InvoiceYear") or "")
        infos = [
            {
                "InvoiceTerm": g["term"],
                "InvType": g["inv_type"],
                "InvoiceHeader": g["header"],
                "InvoiceStart": f"{g['start']:08d}",
                "InvoiceEnd": f"{g['end']:08d}",
                "Number": (g["end"] - g["start"] + 1) // tracks.BOOK,
            }
            for g in self.gov_allocations
            if g["year"] == year
        ]
        if not infos:
            return {"RtnCode": NOT_FOUND_CODE, "RtnMsg": "查無資料"}
        return {"RtnCode": 1, "RtnMsg": "成功", "InvoiceInfo": infos}

    def _word_setting(self, data: dict[str, Any]) -> dict[str, Any]:
        year = str(data.get("InvoiceYear") or "")
        term = int(data.get("InvoiceTerm") or 0)
        category = int(data.get("InvoiceCategory") or 0)
        rows = [
            r
            for r in self.track_settings
            if r["year"] == year and r["category"] == category and term in (0, r["term"])
        ]
        if self.default_tracks and category == 1 and term:
            rows.append(
                {
                    "track_id": f"DEFAULT{year}{term}",
                    "year": year,
                    "term": term,
                    "category": 1,
                    "inv_type": "07",
                    "header": TRACK,
                    "start": 0,
                    "end": TRACK_DEFAULT_END,
                    "used": self._next_no,
                    "status": "2",
                }
            )
        infos = [
            {
                "TrackID": r["track_id"],
                "InvoiceYear": r["year"],
                "InvoiceTerm": r["term"],
                "InvoiceCategory": r["category"],
                "InvType": r["inv_type"],
                "InvoiceHeader": r["header"],
                "InvoiceStart": f"{r['start']:08d}",
                "InvoiceEnd": f"{r['end']:08d}",
                "InvoiceNo": f"{r['start'] + r['used'] - 1:08d}" if r["used"] else "",
                "UseStatus": int(r["status"]),
            }
            for r in rows
        ]
        if not infos:
            return {"RtnCode": NOT_FOUND_CODE, "RtnMsg": "查無資料"}
        return {"RtnCode": 1, "RtnMsg": "查詢成功", "InvoiceInfo": infos}

    def _add_word_setting(self, data: dict[str, Any], category: int) -> dict[str, Any]:
        header = str(data.get("InvoiceHeader") or "")
        start = int(data.get("InvoiceStart") or 0)
        end = int(data.get("InvoiceEnd") or 0)
        year, term = str(data.get("InvoiceYear") or ""), int(data.get("InvoiceTerm") or 0)
        for r in self.track_settings:
            if (r["year"], r["term"], r["header"]) == (year, term, header) and not (
                end < r["start"] or start > r["end"]
            ):
                return {"RtnCode": TRACK_OVERLAP_CODE, "RtnMsg": "字軌區間重複"}
        inv_type = str(data.get("InvType") or "07")
        track_id = self._new_setting(year, term, category, inv_type, header, start, end, 0, "1")
        return {"RtnCode": 1, "RtnMsg": "成功", "TrackID": track_id}

    def _update_word_status(self, data: dict[str, Any]) -> dict[str, Any]:
        track_id = str(data.get("TrackID") or "")
        row = next((r for r in self.track_settings if r["track_id"] == track_id), None)
        if row is None:
            return {"RtnCode": NOT_FOUND_CODE, "RtnMsg": "查無字軌資料"}
        # 設定的 InvoiceStatus（0 停用、1 暫停、2 啟用）→ 查詢的 UseStatus
        status = {"0": "3", "1": "4", "2": "2"}.get(str(data.get("InvoiceStatus")))
        if status is None:
            return {"RtnCode": TRACK_STATUS_CODE, "RtnMsg": "字軌狀態不正確"}
        if row["status"] in ("3", "5", "6"):
            # 停用後不能再啟用；待審核、審核不通過不能設定狀態
            return {"RtnCode": TRACK_STATUS_CODE, "RtnMsg": "此字軌狀態不可變更"}
        row["status"] = status
        return {"RtnCode": 1, "RtnMsg": "成功"}
