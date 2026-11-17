"""綠界 B2C 電子發票的測試替身（單元測試以 `httpx.MockTransport`、端對端以 `stub_server`）。

照綠界文件的信封與加密（見 `client.py`、`b2c.py`）回應，狀態都在程序內：
- 金鑰是自編的假值 `STUB_*`（不是綠界的測試帳號），特店編號或加密不符時回 `TransCode` 錯誤；
- 開立以 RelateNumber 去重（大小寫視為相同，與綠界相同），重複時回 `DUPLICATE_CODE`；
  字軌 `ST` 依序配號；`received` 依序記下每個請求 `{"path", "data"}`（解密後的 `Data`）；
- 模式（`set_mode`）：`ok`；`down`（一律拋 `httpx.ConnectError`，直到改回 `ok`）；
  `timeout_after_commit`（下一個寫入類請求照常處理、記下後拋 `httpx.ReadTimeout`，只一次）；
  `reject_next`（下一個寫入類請求以指定代碼與訊息退回、不處理，只一次）。
- 查無資料的代碼 `NOT_FOUND_CODE` 是替身自編的（綠界文件沒有列出）。
"""

import json
import threading
from typing import Any, Literal

import httpx

from src.core import clock
from src.modules.einvoice.periods import TAIPEI
from src.modules.einvoice.providers.ecpay import b2c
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
WRITE_PATHS = frozenset({b2c.ISSUE, b2c.INVALID, b2c.ALLOWANCE, b2c.ALLOWANCE_INVALID})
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
        handler = handlers.get(path)
        if handler is None:
            return {"RtnCode": NOT_FOUND_CODE, "RtnMsg": f"替身沒有這支 API：{path}"}
        return handler(data)

    # 以下由 handle 在持有鎖時呼叫

    def _find_number(self, number: str) -> dict[str, Any] | None:
        return next((i for i in self.invoices.values() if i["number"] == number), None)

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
        number = f"{TRACK}{self._next_no:08d}"
        self._next_no += 1
        created = _now_text()
        self.invoices[relate] = {
            "number": number,
            "random": f"{(self._next_no * 7919) % 10000:04d}",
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

    def _invalid(self, data: dict[str, Any]) -> dict[str, Any]:
        invoice = self._find_number(str(data.get("InvoiceNo") or ""))
        if invoice is None:
            return {"RtnCode": NOT_FOUND_CODE, "RtnMsg": "查無發票資料"}
        invoice["voided"] = True
        return {"RtnCode": 1, "RtnMsg": "作廢發票成功", "InvoiceNo": invoice["number"]}

    def _allowance(self, data: dict[str, Any]) -> dict[str, Any]:
        invoice = self._find_number(str(data.get("InvoiceNo") or ""))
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
        if invoice is None:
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
