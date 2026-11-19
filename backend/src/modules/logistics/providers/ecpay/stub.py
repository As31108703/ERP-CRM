"""綠界物流的測試替身（單元測試以 `httpx.MockTransport`、端對端以 `stub_server`）。

照綠界物流整合 API 的表單與檢查碼回應（見 `client.py`、`adapter.py`），狀態都在程序內：
- 特店與金鑰是自編的假值 `STUB_*`（不是綠界公開的測試帳號）；`add_merchant` 可以再加一組
  （例如另一家公司）。特店不認得或檢查碼不符時回 `0|…`（替身自編的訊息）。
- 建單：`AllPayLogisticsID` 從 `FIRST_ID` 起遞增、`CVSPaymentNo` 是 8 碼遞增數字；7-ELEVEN 交貨便
  另回 4 碼 `CVSValidationNo`。同一個特店、同一個 `MerchantTradeNo` 第二次建單回 `0|…`（綠界文件
  沒有公開重複的代碼與訊息，替身自編 `DUPLICATE_MESSAGE`），查詢找得到第一張。
- 查詢：回 `名稱=值&…`（值以百分比編碼）並帶檢查碼；查無資料回 `0|…`（替身自編）。
- 列印：回 HTML（含物流交易編號）。
- 電子地圖：回自動送出的 HTML 表單，以固定門市 POST 回 `ServerReplyURL`（綠界測試環境本來就是固定
  門市；7-ELEVEN、全家、OK 的門市代號取自 /8809.md 的測試門市，萊爾富與門市名稱、地址是自編的）。
- 模式：`ok`；`down`（一律拋 `httpx.ConnectError`，直到改回 `ok`）；`timeout_after_accept`（下一個
  建單照常處理、記下後拋 `httpx.ReadTimeout`，只一次）。`reject_next(message)`：下一個建單以指定
  訊息退回；`reply_raw_next(body)`：下一個請求原樣回 `body`（看不懂的回應）。
- `notify(url, account, code)`：以該特店的金鑰簽好貨態通知（`notify_form`）並 POST 到 `url`
  （`reply_url` 取建單時帶來的 `ServerReplyURL`）；
  `set_status` 只改替身裡的狀態（給「沒有推播、靠查詢補漏」的測試）。
- `received` 依序記下每個請求 `{"path", "form"}`。
"""

import html
import threading
from typing import Any, Literal
from urllib.parse import parse_qsl, quote

import httpx

from src.core import clock
from src.modules.logistics.providers.ecpay import checkmac, codes

STUB_MERCHANT_ID = "STUB0002"
STUB_HASH_KEY = "STUBLOGKEY123456"
STUB_HASH_IV = "STUBLOGIV1234567"
FIRST_ID = 2_000_001
DUPLICATE_MESSAGE = "替身：廠商交易編號重複"
NOT_FOUND_MESSAGE = "替身：查無物流訂單"
CHECKMAC_MESSAGE = "替身：檢查碼錯誤"
# 電子地圖的固定門市（sub type 的品牌 → 門市代號、名稱、地址）
STORES: dict[str, tuple[str, str, str]] = {
    "cvs_711": ("131386", "替身七門市", "臺北市中正區替身路1號"),
    "cvs_family": ("006598", "替身全家門市", "臺北市中正區替身路2號"),
    "cvs_hilife": ("4057", "替身萊爾富門市", "臺北市中正區替身路3號"),
    "cvs_ok": ("1328", "替身OK門市", "臺北市中正區替身路4號"),
}

Mode = Literal["ok", "down", "timeout_after_accept"]
MODES: tuple[str, ...] = ("ok", "down", "timeout_after_accept")
_DATE_FORMAT = "%Y/%m/%d %H:%M:%S"


def _now_text() -> str:
    return clock.utcnow().astimezone(clock.TAIPEI).strftime(_DATE_FORMAT)


def _text(status: int, body: str, media_type: str = "text/html; charset=utf-8") -> httpx.Response:
    headers = {"content-type": media_type}
    return httpx.Response(status, content=body.encode("utf-8"), headers=headers)


class EcpayLogisticsStub:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.merchants: dict[str, tuple[str, str]] = {
                STUB_MERCHANT_ID: (STUB_HASH_KEY, STUB_HASH_IV)
            }
            self.mode: Mode = "ok"
            self.reject_message: str | None = None
            self.raw_next: str | None = None
            self.orders: dict[tuple[str, str], dict[str, str]] = {}
            self.received: list[dict[str, Any]] = []
            self._next = 0

    # --- 測試用的操作 -------------------------------------------------------------------------

    def add_merchant(self, merchant_id: str, hash_key: str, hash_iv: str) -> None:
        with self._lock:
            self.merchants[merchant_id] = (hash_key, hash_iv)

    def set_mode(self, mode: Mode) -> None:
        if mode not in MODES:
            raise ValueError(f"不認得的替身模式：{mode}")
        with self._lock:
            self.mode = mode

    def reject_next(self, message: str) -> None:
        with self._lock:
            self.reject_message = message

    def reply_raw_next(self, body: str) -> None:
        """下一個請求（任何路徑）原樣回 HTTP 200 的 `body`（模擬維護頁、被截斷的本文）。"""
        with self._lock:
            self.raw_next = body

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def forms_of(self, path: str) -> list[dict[str, str]]:
        """某個路徑收到的表單（依序；路徑不分大小寫）。"""
        return [r["form"] for r in self.received if r["path"].casefold() == path.casefold()]

    def reply_url(self, account: str, merchant_trade_no: str | None = None) -> str:
        """建單時帶來的 `ServerReplyURL`（貨態通知要送去的網址）：指定的那張，或該特店最近
        建立的一張。端對端以 `/_stub/notify` 不帶 `url` 時用這個，不必知道系統內部的路由碼。"""
        with self._lock:
            forms = [
                r["form"]
                for r in self.received
                if r["path"].casefold() == "/express/create"
                and r["form"].get("MerchantID") == account
                and merchant_trade_no in (None, r["form"].get("MerchantTradeNo"))
                and (account, r["form"].get("MerchantTradeNo", "")) in self.orders
            ]
        if not forms or not forms[-1].get("ServerReplyURL"):
            raise KeyError("沒有這張物流訂單的通知網址")
        return forms[-1]["ServerReplyURL"]

    def order(self, merchant_trade_no: str, account: str = STUB_MERCHANT_ID) -> dict[str, str]:
        return self.orders[(account, merchant_trade_no)]

    def set_status(
        self, merchant_trade_no: str, code: str, *, account: str = STUB_MERCHANT_ID
    ) -> None:
        with self._lock:
            order = self.orders[(account, merchant_trade_no)]
            order["LogisticsStatus"] = str(code)
            order["UpdateStatusDate"] = _now_text()

    def notify_form(
        self,
        account: str,
        code: str,
        *,
        merchant_trade_no: str | None = None,
        sign_with: str | None = None,
    ) -> dict[str, str]:
        """綠界貨態通知的表單（/7420.md 的欄位，含收件人資料），以 `sign_with`（預設同 `account`）
        特店的金鑰簽檢查碼。沒指定 `merchant_trade_no` 時用該特店最近建立的一張。"""
        with self._lock:
            mine = [k for k in self.orders if k[0] == account]
            key = (account, merchant_trade_no) if merchant_trade_no else mine[-1]
            order = self.orders[key]
            order["LogisticsStatus"] = str(code)
            order["UpdateStatusDate"] = _now_text()
            hash_key, hash_iv = self.merchants[sign_with or account]
        form = {
            "MerchantID": account,
            "MerchantTradeNo": key[1],
            "RtnCode": str(code),
            "RtnMsg": f"替身貨態 {code}",
            "AllPayLogisticsID": order["AllPayLogisticsID"],
            "LogisticsType": "CVS",
            "LogisticsSubType": order["LogisticsSubType"],
            "GoodsAmount": order["GoodsAmount"],
            "UpdateStatusDate": order["UpdateStatusDate"],
            "ReceiverName": order["ReceiverName"],
            "ReceiverPhone": "",
            "ReceiverCellPhone": order["ReceiverCellPhone"],
            "ReceiverEmail": "",
            "ReceiverAddress": "",
            "CVSPaymentNo": order["CVSPaymentNo"],
            "CVSValidationNo": order["CVSValidationNo"],
            "BookingNote": "",
        }
        return checkmac.sign(form, hash_key, hash_iv)

    def notify(
        self,
        url: str,
        account: str,
        code: str,
        *,
        merchant_trade_no: str | None = None,
        client: httpx.Client | None = None,
    ) -> httpx.Response:
        """送出有正確檢查碼的貨態通知（`client` 可以是 FastAPI 的 TestClient）。"""
        form = self.notify_form(account, code, merchant_trade_no=merchant_trade_no)
        if client is not None:
            return client.post(url, data=form)
        with httpx.Client(timeout=10.0) as own:
            return own.post(url, data=form)

    # --- 處理請求 -----------------------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        form = dict(parse_qsl(request.content.decode("utf-8"), keep_blank_values=True))
        with self._lock:
            if self.mode == "down":
                raise httpx.ConnectError("替身：連不上", request=request)
            self.received.append({"path": path, "form": form})
            if self.raw_next is not None:
                body, self.raw_next = self.raw_next, None
                return _text(200, body)
            keys = self.merchants.get(form.get("MerchantID", ""))
            if keys is None or not checkmac.verify(form, *keys):
                return _text(200, f"0|{CHECKMAC_MESSAGE}")
            folded = path.casefold()
            if folded == "/express/map":
                return self._map(form)
            if folded == "/express/create":
                return self._create(request, form, keys)
            if folded == "/helper/querylogisticstradeinfo/v5":
                return self._query(form, keys)
            if folded in {p.casefold() for p in codes.PRINT_PATHS.values()}:
                ids = html.escape(form.get("AllPayLogisticsID", ""))
                return _text(200, f"<html><body><h1>替身託運單</h1><p>{ids}</p></body></html>")
            return _text(404, "0|替身：沒有這個路徑")

    def _map(self, form: dict[str, str]) -> httpx.Response:
        sub_type = form.get("LogisticsSubType", "")
        brand = codes.SUB_TYPES.get(sub_type, ("cvs_family", ""))[0]
        store_id, name, address = STORES[brand]
        reply = {
            "MerchantID": form.get("MerchantID", ""),
            "MerchantTradeNo": form.get("MerchantTradeNo", ""),
            "LogisticsSubType": sub_type,
            "CVSStoreID": store_id,
            "CVSStoreName": name,
            "CVSAddress": address,
            "CVSTelephone": "",
            "CVSOutSide": "0",
            "ExtraData": form.get("ExtraData", ""),
        }
        inputs = "".join(
            f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
            for k, v in reply.items()
        )
        action = html.escape(form.get("ServerReplyURL", ""))
        page = (
            "<!doctype html><html><body>"
            f'<form id="reply" method="post" action="{action}">{inputs}</form>'
            "<script>document.getElementById('reply').submit()</script>"
            "</body></html>"
        )
        return _text(200, page)

    def _create(
        self, request: httpx.Request, form: dict[str, str], keys: tuple[str, str]
    ) -> httpx.Response:
        if self.reject_message is not None:
            message, self.reject_message = self.reject_message, None
            return _text(200, f"0|{message}")
        merchant = form["MerchantID"]
        trade_no = form.get("MerchantTradeNo", "")
        if (merchant, trade_no) in self.orders:
            return _text(200, f"0|{DUPLICATE_MESSAGE}")
        n = self._next
        self._next += 1
        sub_type = form.get("LogisticsSubType", "")
        order = {
            "AllPayLogisticsID": str(FIRST_ID + n),
            "CVSPaymentNo": f"{90000001 + n:08d}",
            "CVSValidationNo": (
                f"{n % 10000:04d}" if sub_type in codes.VALIDATION_NO_SUB_TYPES else ""
            ),
            "LogisticsSubType": sub_type,
            "GoodsAmount": form.get("GoodsAmount", ""),
            "GoodsName": form.get("GoodsName", ""),
            "ReceiverName": form.get("ReceiverName", ""),
            "ReceiverCellPhone": form.get("ReceiverCellPhone", ""),
            "LogisticsStatus": "300",
            "UpdateStatusDate": _now_text(),
            "TradeDate": form.get("MerchantTradeDate", ""),
        }
        self.orders[(merchant, trade_no)] = order
        reply = checkmac.sign(
            {
                "MerchantID": merchant,
                "MerchantTradeNo": trade_no,
                "RtnCode": order["LogisticsStatus"],
                "RtnMsg": "替身：訂單處理中",
                "AllPayLogisticsID": order["AllPayLogisticsID"],
                "LogisticsType": "CVS",
                "LogisticsSubType": sub_type,
                "GoodsAmount": order["GoodsAmount"],
                "UpdateStatusDate": order["UpdateStatusDate"],
                "ReceiverName": order["ReceiverName"],
                "ReceiverPhone": "",
                "ReceiverCellPhone": order["ReceiverCellPhone"],
                "ReceiverEmail": "",
                "ReceiverAddress": "",
                "CVSPaymentNo": order["CVSPaymentNo"],
                "CVSValidationNo": order["CVSValidationNo"],
                "BookingNote": "",
            },
            *keys,
        )
        if self.mode == "timeout_after_accept":
            self.mode = "ok"
            raise httpx.ReadTimeout("替身：處理完但逾時", request=request)
        return _text(200, "1|" + "&".join(f"{k}={v}" for k, v in reply.items()))

    def _query(self, form: dict[str, str], keys: tuple[str, str]) -> httpx.Response:
        merchant = form["MerchantID"]
        trade_no = form.get("MerchantTradeNo", "")
        ref = form.get("AllPayLogisticsID", "")
        found = next(
            (
                (k[1], o)
                for k, o in self.orders.items()
                if k[0] == merchant
                and ((trade_no and k[1] == trade_no) or (ref and o["AllPayLogisticsID"] == ref))
            ),
            None,
        )
        if found is None:
            return _text(200, f"0|{NOT_FOUND_MESSAGE}")
        no, order = found
        b2c = not order["LogisticsSubType"].endswith("C2C")
        reply = checkmac.sign(
            {
                "MerchantID": merchant,
                "MerchantTradeNo": no,
                "AllPayLogisticsID": order["AllPayLogisticsID"],
                "LogisticsType": f"CVS_{order['LogisticsSubType']}",
                "LogisticsStatus": order["LogisticsStatus"],
                "GoodsAmount": order["GoodsAmount"],
                "GoodsName": order["GoodsName"],
                "CVSPaymentNo": "" if b2c else order["CVSPaymentNo"],
                "CVSValidationNo": order["CVSValidationNo"],
                "ShipmentNo": order["CVSPaymentNo"] if b2c else "",
                "TradeDate": order["TradeDate"],
                "BookingNote": "",
            },
            *keys,
        )
        body = "&".join(f"{k}={quote(v, safe='')}" for k, v in reply.items())
        return _text(200, body)
