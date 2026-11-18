"""綠界物流轉接器（細部設計 §5.10；查證結果見 `client.py`、`codes.py`、`checkmac.py`）。

- **只在正式模式建構**：`settings.app.mode != "production"` 時拋 `RuntimeError`。模組匯入時登記的是
  `EcpayLogisticsSpec`（只有 provider、能力與憑證種類，畫面與命令用來判斷能力）；真的要呼叫綠界時
  （Task 15 的背景工作與路由）以 `EcpayLogisticsAdapter(settings)` 建立。
- 方法的 `account` 是 `EcpayAccount`（物流帳號的欄位加上解開的憑證，`EcpayAccount.load` 在呼叫前
  一刻從憑證保管庫讀出）；`verify_status_push` 照介面另收 `creds`（`credentials.load` 的結果）。
- 每個呼叫都經 `http.request(settings, …, secrets=[hash_key, hash_iv, …])`；綠界回的錯誤以
  `EcpayLogisticsError` 拋出（白話、已遮蔽金鑰與收件人個資、最多 512 字），不寫日誌。
- 貨態通知（`ServerReplyURL`）：`{APP__PUBLIC_URL}/api/hooks/ecpay_logistics/{route_token}`
  （`status_reply_url`）；電子地圖的回傳網址由呼叫端給（選店與貨態一定要是不同網址，官方 GitHub
  guides/06）。
- 建單時 `MerchantTradeNo` 由呼叫端決定（Task 15 以託運單 id 產生，`merchant_trade_no_for`），重送
  永遠用同一個；綠界以它去重。

已知限制（列入報告）：
- 電子地圖的回傳（/8795.md）沒有檢查碼：`parse_map_reply` 只檢查欄位，呼叫端要以自己的一次性
  工作階段網址（Task 15 的 `cvs_map_session.token`）確認來源。
- 查詢 API 沒有貨態時間：`poll_status` 的 `occurred_at` 是查詢當下；呼叫端遇到與最新一筆相同的
  代碼要略過，否則每次查詢都多一筆貨態。
- B2C 的寄貨編號要以查詢 API 的 `ShipmentNo` 取得（/8809.md 第 6 點）：`create` 回的
  `cvs_payment_no` 可能是空的，`query` 的 `tracking_number` 才有。
"""

import hmac
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar

from pydantic import SecretStr
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem
from src.modules.logistics.adapters.base import (
    BaseLogisticsAdapter,
    ConsignmentCreated,
    ConsignmentIn,
    LabelDoc,
    StatusEvent,
)
from src.modules.logistics.providers.ecpay import checkmac, codes
from src.modules.logistics.providers.ecpay.client import (
    CREATE,
    MAP,
    QUERY,
    EcpayLogisticsClient,
    EcpayLogisticsError,
)
from src.platform import credentials
from src.platform.integrations.inbound import HookRejected

PROVIDER = "ecpay"
CREDENTIAL_KIND = "ecpay_logistics"
CREDENTIAL_FIELDS = ("merchant_id", "hash_key", "hash_iv")
CREDENTIAL_LABELS = {
    "merchant_id": "特店編號（MerchantID）",
    "hash_key": "HashKey",
    "hash_iv": "HashIV",
}
CREDENTIAL_HINTS = {
    "merchant_id": "綠界廠商後台「廠商專區 → 廠商基本資料」的特店編號",
    "hash_key": "綠界廠商後台「系統開發管理 → 系統介接設定」的 HashKey",
    "hash_iv": "綠界廠商後台「系統開發管理 → 系統介接設定」的 HashIV",
}
# 這一版只開放超商取貨（綠界宅配沒有開放，見 MSG_SERVICE）
SERVICES = ("cvs_c2c", "cvs_b2c")
CAPABILITIES = frozenset({"create", "print", "cvs_map", "status_push", "status_poll"})
# 進站通知的來源名稱（Task 15 以這個名稱 `register_source`）
HOOK_SOURCE = "ecpay_logistics"

MSG_B2C = "綠界的 B2C 超商寄件要先完成測標驗證，完成後請在物流帳號勾選『已完成 B2C 測標』"
MSG_SERVICE = "綠界物流目前只開放超商取貨的寄件單。"
MSG_SUB_TYPE = "超商的物流子類型與寄送方式不符。"
MSG_STORE = "超商寄件單要有取件門市。"
MSG_AMOUNT = "超商寄件的商品金額要在 1 到 20000 元之間。"
MSG_PUBLIC_URL = "系統沒有設定對外網址（APP__PUBLIC_URL），綠界無法通知貨態。請聯絡系統管理員。"
MSG_LABEL_MIXED = "不同超商或不同寄送方式的託運單要分開列印。"
MSG_LABEL_COUNT = "一次最多列印 100 張託運單。"
MSG_LABEL_MISSING = "託運單還沒有綠界的物流交易編號，不能列印。"
MSG_STORE_REPLY = "選店結果的欄位不正確。"
MSG_GOODS_NAME = "這種超商寄件要有商品名稱（不能只有符號）。請修改商品名稱後再建立。"
MSG_SENDER_CELL = (
    "這種超商寄件要有寄件人手機（09 開頭 10 碼）。請在物流帳號的寄件人資料填入手機號碼。"
)
MSG_NO_ID = "綠界物流回覆成功但沒有物流交易編號；系統會先查詢再決定。"
MSG_SPEC = "綠界物流轉接器要以 EcpayLogisticsAdapter(settings) 建立後才能呼叫綠界。"

# 官方：商品金額 1～20000 元（/8809.md GoodsAmount）
GOODS_AMOUNT_MAX = 20000
# 批次列印建議不超過 100 筆（/7406.md 等）
LABEL_MAX = 100
# MerchantTradeNo String(20)、英數字（/8795.md、/7418.md）；ExtraData String(20)（/8795.md）
TRADE_NO_MAX = 20
EXTRA_MAX = 20
# 商品名稱 String(50)：不得含這些符號，中文與全形佔 2 字元（/8809.md GoodsName）；`<`、`>` 另外
# 去掉（綠界的列印頁是 HTML，T13 審查 M-6）
GOODS_NAME_WIDTH = 50
_GOODS_NAME_FORBIDDEN = frozenset("^'`!@#%&*+\"|_[]‘’“”<>")
_CELL_PHONE = re.compile(r"09\d{8}", re.ASCII)
_DATE_FORMAT = "%Y/%m/%d %H:%M:%S"
# 貨態通知原樣存進 `inbound_event.body` 的欄位（不含檢查碼與收件人個資）
PUSH_BODY_FIELDS = (
    "MerchantID",
    "MerchantTradeNo",
    "RtnCode",
    "RtnMsg",
    "AllPayLogisticsID",
    "LogisticsType",
    "LogisticsSubType",
    "GoodsAmount",
    "UpdateStatusDate",
    "CVSPaymentNo",
    "BookingNote",
)
MESSAGE_MAX = 200


@dataclass(frozen=True)
class EcpayAccount:
    """呼叫綠界時需要的物流帳號資料（含解開的憑證；只在呼叫前一刻建立，不保存）。"""

    id: uuid.UUID
    environment: str
    merchant_id: str
    hash_key: SecretStr
    hash_iv: SecretStr
    route_token: str = field(default="", repr=False)
    b2c_verified: bool = False
    sender: dict[str, str] = field(default_factory=dict, repr=False)

    @classmethod
    def of(cls, row: Any, creds: Mapping[str, Any]) -> "EcpayAccount":
        return cls(
            id=row.id,
            environment=row.environment,
            merchant_id=_plain(creds["merchant_id"]),
            hash_key=SecretStr(_plain(creds["hash_key"])),
            hash_iv=SecretStr(_plain(creds["hash_iv"])),
            route_token=row.route_token,
            b2c_verified=bool(row.b2c_verified),
            sender=dict(row.sender or {}),
        )

    @classmethod
    def load(cls, db: Session, settings: Settings, row: Any) -> "EcpayAccount":
        """從憑證保管庫解開這個物流帳號的憑證（沒有設定 409 `credential_missing`）。"""
        creds = credentials.load(db, settings, row.workspace_id, CREDENTIAL_KIND, ref=str(row.id))
        return cls.of(row, creds)


@dataclass(frozen=True)
class AutoPostForm:
    """瀏覽器自動送出的表單（整頁導向，不可放在 iframe）。"""

    action: str
    fields: dict[str, str]


@dataclass(frozen=True)
class CvsStore:
    """電子地圖選好的門市。`brand` 是物流業者代碼（`cvs_*`）。"""

    brand: str
    sub_type: str
    store_id: str
    store_name: str | None
    address: str | None
    telephone: str | None = None
    outside: bool | None = None
    extra: str | None = None


def _plain(value: Any) -> str:
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    return str(value)


def merchant_trade_no_for(consignment_id: uuid.UUID) -> str:
    """託運單 id → `MerchantTradeNo`（20 個大寫英數字，同一張託運單永遠相同）。"""
    return consignment_id.hex[:TRADE_NO_MAX].upper()


def status_reply_url(settings: Settings, route_token: str) -> str:
    """貨態通知網址（`ServerReplyURL`）。沒有設定 `APP__PUBLIC_URL` 時 409。"""
    base = settings.app.public_url
    if not base:
        raise Problem(409, "public_url_missing", MSG_PUBLIC_URL)
    return f"{base.rstrip('/')}/api/hooks/{HOOK_SOURCE}/{route_token}"


def push_dedup_key(form: Mapping[str, str]) -> str:
    """同一則貨態通知的去重鍵。"""
    return ":".join(
        str(form.get(k, "")).strip() for k in ("AllPayLogisticsID", "RtnCode", "UpdateStatusDate")
    )


def push_body(form: Mapping[str, str]) -> dict[str, str]:
    """要保存的通知內容：只留 `PUSH_BODY_FIELDS`（去掉 CheckMacValue 與收件人個資）。"""
    return {k: str(form[k]) for k in PUSH_BODY_FIELDS if k in form}


def push_event(form: Mapping[str, str]) -> StatusEvent | None:
    """貨態通知（或 `push_body` 存下的內容）→ 一筆貨態；欄位不完整時 None。不驗檢查碼
    （`verify_status_push` 先驗過才呼叫；處理工作讀的是驗過後存下的內容）。"""
    ref = str(form.get("AllPayLogisticsID", "")).strip()
    code = str(form.get("RtnCode", "")).strip()
    occurred = _parse_time(str(form.get("UpdateStatusDate", "")))
    if not ref or not code or occurred is None:
        return None
    message = str(form.get("RtnMsg") or "").strip()[:MESSAGE_MAX] or None
    return StatusEvent(
        provider_ref=ref,
        provider_status_code=code,
        status=codes.status_of(str(form.get("LogisticsType", "")), code),
        occurred_at=occurred,
        message=message,
    )


def _goods_name(text: str) -> str:
    """去掉綠界不接受的符號與控制字元，依「中文與全形佔 2 字元」截到 50。"""
    out: list[str] = []
    width = 0
    for ch in text:
        if ch in _GOODS_NAME_FORBIDDEN or not ch.isprintable():
            continue
        w = 1 if ch.isascii() else 2
        if width + w > GOODS_NAME_WIDTH:
            break
        out.append(ch)
        width += w
    return "".join(out).strip()


def _taipei_now() -> str:
    return clock.utcnow().astimezone(clock.TAIPEI).strftime(_DATE_FORMAT)


def _parse_time(text: str) -> datetime | None:
    try:
        return datetime.strptime(text.strip(), _DATE_FORMAT).replace(tzinfo=clock.TAIPEI)
    except ValueError:
        return None


class EcpayLogisticsSpec(BaseLogisticsAdapter):
    """登記用：provider、能力與憑證種類（任何模式都能匯入）。"""

    provider: ClassVar[str] = PROVIDER
    capabilities: ClassVar[frozenset[str]] = CAPABILITIES
    credential_kind: ClassVar[str | None] = CREDENTIAL_KIND
    services: ClassVar[tuple[str, ...]] = SERVICES
    credential_hints: ClassVar[dict[str, str]] = CREDENTIAL_HINTS

    def create(self, account: Any, c: ConsignmentIn) -> ConsignmentCreated:
        raise RuntimeError(MSG_SPEC)

    def query(self, account: Any, merchant_trade_no: str) -> ConsignmentCreated | None:
        raise RuntimeError(MSG_SPEC)

    def print_labels(self, account: Any, consignments: Sequence[Any]) -> LabelDoc:
        raise RuntimeError(MSG_SPEC)

    def poll_status(self, account: Any, consignments: Sequence[Any]) -> list[StatusEvent]:
        raise RuntimeError(MSG_SPEC)


class EcpayLogisticsAdapter(EcpayLogisticsSpec):
    def __init__(self, settings: Settings) -> None:
        if settings.app.mode != "production":
            raise RuntimeError("綠界物流轉接器只在正式模式提供")
        self.settings = settings

    def client(self, account: EcpayAccount) -> EcpayLogisticsClient:
        environment = "test" if account.environment == "test" else "live"
        return EcpayLogisticsClient(
            self.settings, environment, account.merchant_id, account.hash_key, account.hash_iv
        )

    # --- 建單與查詢 ---------------------------------------------------------------------------

    def create(self, account: Any, c: ConsignmentIn) -> ConsignmentCreated:
        """建立超商寄件單（`/Express/Create`）。綠界拒絕 → `EcpayLogisticsError("rejected")`；
        送出後沒有確定結果 → `ambiguous`（下一次先 `query`）。"""
        if c.service not in ("cvs_c2c", "cvs_b2c"):
            raise Problem(422, "service_unsupported", MSG_SERVICE)
        if c.service == "cvs_b2c" and not account.b2c_verified:
            raise Problem(409, "cvs_b2c_not_verified", MSG_B2C)
        sub_type = c.sub_type or ""
        if codes.SUB_TYPES.get(sub_type, ("", ""))[1] != c.service:
            raise Problem(422, "sub_type_invalid", MSG_SUB_TYPE)
        if not c.cvs_store_id:
            raise Problem(422, "cvs_store_missing", MSG_STORE)
        # 7-ELEVEN 的代收金額要與商品金額一致（/8809.md CollectionAmount）
        if c.cod_amount and sub_type in codes.COLLECTION_EQUALS_GOODS:
            amount = c.cod_amount
        else:
            amount = c.goods_amount
        if not 1 <= amount <= GOODS_AMOUNT_MAX or (c.cod_amount or 0) > GOODS_AMOUNT_MAX:
            raise Problem(422, "goods_amount_invalid", MSG_AMOUNT)
        sender = {**account.sender, **c.sender}
        params: dict[str, str] = {
            "MerchantTradeNo": c.merchant_trade_no,
            "MerchantTradeDate": _taipei_now(),
            "LogisticsType": "CVS",
            "LogisticsSubType": sub_type,
            "GoodsAmount": str(amount),
            "GoodsName": _goods_name(c.goods_name),
            "SenderName": str(sender.get("name") or ""),
            "ReceiverName": c.receiver_name,
            "ReceiverCellPhone": c.receiver_phone,
            "ReceiverStoreID": c.cvs_store_id,
            "ServerReplyURL": status_reply_url(self.settings, account.route_token),
        }
        phone = str(sender.get("phone") or "")
        if _CELL_PHONE.fullmatch(phone):
            params["SenderCellPhone"] = phone
        elif phone:
            params["SenderPhone"] = phone
        # 7-ELEVEN、萊爾富、OK 的 C2C：商品名稱與寄件人手機不可空白（/8809.md），先擋下
        if sub_type in codes.NEEDS_GOODS_NAME:
            if not params["GoodsName"]:
                raise Problem(422, "goods_name_missing", MSG_GOODS_NAME)
            if "SenderCellPhone" not in params:
                raise Problem(422, "sender_cell_phone_missing", MSG_SENDER_CELL)
        if c.cod_amount:
            params["IsCollection"] = "Y"
            params["CollectionAmount"] = str(c.cod_amount)
        else:
            params["IsCollection"] = "N"
        pii = [c.receiver_name, c.receiver_phone, phone, params["SenderName"]]
        client = self.client(account)
        text = client.post(CREATE, params, write=True, pii=pii)
        data = client.pipe(text, pii=pii)
        ref = data.get("AllPayLogisticsID") or ""
        if not ref:
            raise EcpayLogisticsError("ambiguous", "ecpay_no_id", MSG_NO_ID)
        return _created(sub_type, data)

    def _query_pairs(self, account: EcpayAccount, ident: dict[str, str]) -> dict[str, str] | None:
        client = self.client(account)
        text = client.post(
            QUERY, {**ident, "TimeStamp": str(int(clock.utcnow().timestamp()))}, write=False
        )
        try:
            pairs = client.verified_pairs(text)
        except EcpayLogisticsError as exc:
            if exc.code == "ecpay_rejected":
                return None
            raise
        return pairs if pairs.get("AllPayLogisticsID") else None

    def query(self, account: Any, merchant_trade_no: str) -> ConsignmentCreated | None:
        """以 `MerchantTradeNo` 查詢；綠界回 `0|…` 時視為查無資料回 None（其他看不懂的回應拋
        `retryable`，不當成查無資料）。"""
        pairs = self._query_pairs(account, {"MerchantTradeNo": merchant_trade_no})
        if pairs is None:
            return None
        return _created(pairs.get("LogisticsSubType") or _sub_of_type(pairs), pairs)

    # --- 列印 --------------------------------------------------------------------------------

    def print_labels(self, account: Any, consignments: Sequence[Any]) -> LabelDoc:
        """列印託運單（回綠界的 HTML）。同一次只能是同一種物流子類型（綠界規定不同超商不可混印），
        最多 100 張。"""
        if not consignments:
            raise Problem(422, "payload_invalid", MSG_LABEL_MISSING)
        if len(consignments) > LABEL_MAX:
            raise Problem(422, "label_too_many", MSG_LABEL_COUNT)
        sub_types = {codes.sub_type_for(c.carrier, c.service) for c in consignments}
        if len(sub_types) != 1 or None in sub_types:
            raise Problem(422, "label_mixed", MSG_LABEL_MIXED)
        sub_type = sub_types.pop()
        assert sub_type is not None
        if any(not c.provider_ref for c in consignments):
            raise Problem(422, "label_not_created", MSG_LABEL_MISSING)
        params = {"AllPayLogisticsID": ",".join(c.provider_ref for c in consignments)}
        if sub_type.endswith("C2C"):
            params["CVSPaymentNo"] = ",".join(c.cvs_payment_no or "" for c in consignments)
        if sub_type in codes.VALIDATION_NO_SUB_TYPES:
            params["CVSValidationNo"] = ",".join(
                (c.tracking_number or "")[len(c.cvs_payment_no or "") :] for c in consignments
            )
        client = self.client(account)
        text = client.post(codes.PRINT_PATHS[sub_type], params, write=False)
        head, sep, rest = text.strip().partition("|")
        if sep and head.strip() == "0":
            raise client.rejected(rest)
        return LabelDoc(media_type="text/html; charset=utf-8", body=text.encode("utf-8"))

    # --- 貨態 --------------------------------------------------------------------------------

    def poll_status(self, account: Any, consignments: Sequence[Any]) -> list[StatusEvent]:
        """逐張以物流交易編號查詢目前的貨態。連不上綠界時拋出（整批稍後重試）；個別託運單查不到
        或被拒時略過。`occurred_at` 是查詢當下（查詢 API 沒有貨態時間）。"""
        now = clock.utcnow()
        events: list[StatusEvent] = []
        for c in consignments:
            if not c.provider_ref:
                continue
            try:
                pairs = self._query_pairs(account, {"AllPayLogisticsID": c.provider_ref})
            except EcpayLogisticsError as exc:
                if exc.kind == "rejected":
                    continue
                raise
            code = (pairs or {}).get("LogisticsStatus", "")
            if pairs is None or not code:
                continue
            events.append(
                StatusEvent(
                    provider_ref=pairs["AllPayLogisticsID"],
                    provider_status_code=code,
                    status=codes.status_of(pairs.get("LogisticsType", ""), code),
                    occurred_at=now,
                )
            )
        return events

    def verify_status_push(
        self, account: Any, creds: Mapping[str, Any], form: Mapping[str, str]
    ) -> list[StatusEvent]:
        """驗證綠界的貨態通知（/7420.md）：特店編號與檢查碼都要相符（常數時間比較），否則拋
        `HookRejected`（不帶任何通知內容）。`account` 是通知網址對應的物流帳號（介面一致，
        這裡不讀）。"""
        merchant_id = _plain(creds["merchant_id"]).encode("utf-8")
        given = str(form.get("MerchantID", "")).encode("utf-8")
        same_merchant = hmac.compare_digest(merchant_id, given)
        valid = checkmac.verify(form, _plain(creds["hash_key"]), _plain(creds["hash_iv"]))
        if not (same_merchant and valid):
            raise HookRejected("檢查碼不符")
        event = push_event(form)
        if event is None:
            raise HookRejected("通知欄位不完整")
        return [event]

    # --- 電子地圖 ----------------------------------------------------------------------------

    def map_form(
        self,
        account: Any,
        sub_type: str,
        server_reply_url: str,
        extra: str,
        *,
        collection: bool = False,
    ) -> AutoPostForm:
        """門市電子地圖（`/Express/map`，/8795.md）的自動送出表單。測試環境是固定門市，不會跳出
        地圖。比照官方 SDK（`AutoSubmitFormWithCmvService`）帶檢查碼。"""
        if sub_type not in codes.SUB_TYPES:
            raise Problem(422, "sub_type_invalid", MSG_SUB_TYPE)
        if len(extra) > EXTRA_MAX:
            raise ValueError("ExtraData 最多 20 字")
        client = self.client(account)
        fields = client.sign(
            {
                "LogisticsType": "CVS",
                "LogisticsSubType": sub_type,
                "IsCollection": "Y" if collection else "N",
                "ServerReplyURL": server_reply_url,
                "ExtraData": extra,
            }
        )
        return AutoPostForm(action=client.url(MAP), fields=fields)

    def parse_map_reply(self, form: Mapping[str, str]) -> CvsStore:
        """電子地圖回傳的門市（欄位見 /8795.md「綠界 Response 參數」；沒有檢查碼）。"""
        sub_type = str(form.get("LogisticsSubType", "")).strip()
        store_id = str(form.get("CVSStoreID", "")).strip()
        if sub_type not in codes.SUB_TYPES or not store_id:
            raise Problem(422, "cvs_store_invalid", MSG_STORE_REPLY)

        def text(name: str) -> str | None:
            value = str(form.get(name, "")).strip()
            return value or None

        outside = text("CVSOutSide")
        return CvsStore(
            brand=codes.SUB_TYPES[sub_type][0],
            sub_type=sub_type,
            store_id=store_id,
            store_name=text("CVSStoreName"),
            address=text("CVSAddress"),
            telephone=text("CVSTelephone"),
            outside=None if outside is None else outside == "1",
            extra=text("ExtraData"),
        )


def _sub_of_type(pairs: Mapping[str, str]) -> str:
    """查詢回傳的 `LogisticsType`（例如 `CVS_UNIMART`）→ 物流子類型。"""
    value = str(pairs.get("LogisticsType", ""))
    return value.split("_", 1)[1] if "_" in value else ""


def _created(sub_type: str, data: Mapping[str, str]) -> ConsignmentCreated:
    """建單或查詢的回傳 → `ConsignmentCreated`。7-ELEVEN 交貨便的代碼是寄貨編號加驗證碼；B2C 的
    寄貨編號是查詢回傳的 `ShipmentNo`。"""
    payment = (data.get("CVSPaymentNo") or "").strip()
    validation = (data.get("CVSValidationNo") or "").strip()
    shipment = (data.get("ShipmentNo") or "").strip()
    if sub_type in codes.VALIDATION_NO_SUB_TYPES and payment and validation:
        tracking = payment + validation
    else:
        tracking = payment or shipment
    return ConsignmentCreated(
        provider_ref=(data.get("AllPayLogisticsID") or "").strip() or None,
        tracking_number=tracking or None,
        cvs_payment_no=payment or None,
    )
