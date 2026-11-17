"""綠界轉接器（細部設計 §5.2、§5.12）：B2C 的開立、作廢、折讓、折讓作廢、查詢、手機條碼與
捐贈碼驗證（Task 4）；B2B 與字軌在 Task 6 加入。

- **只在正式模式建構**：`settings.app.mode != "production"` 時拋 `RuntimeError`（Review
  Focus 4），模擬模式在任何情況下都不會連到綠界。
- `from_db` 在建構時就讀出特店編號與金鑰（送出工作在呼叫加值中心前會關掉讀取的資料庫連線）。
- 欄位對應只在 `b2c.py`；這裡只決定呼叫哪支 API、是不是寫入類、要遮蔽哪些值。
- 開立被退回（`rejected`）時以 RelateNumber 再查一次：查得到代表先前那次其實開好了
  （例如逾時後重送），改回 `duplicate_relate_number`，送出工作會改走查詢記下結果；補查本身
  因逾時、連不上或缺開立時間而失敗時回 `ambiguous`（不知道開了沒，下一次先查詢）；查無資料
  才維持 `rejected`。
  這不依賴綠界「RelateNumber 重複」的代碼（文件沒有公開）。
- 驗證手機條碼與捐贈碼時，查詢的號碼也當成要遮蔽的值（個資）。
"""

import uuid
from typing import Literal

from pydantic import SecretStr
from sqlmodel import Session

from src.config.settings import Settings
from src.modules.einvoice.entity import EinvoiceSettingRow
from src.modules.einvoice.providers.base import (
    AllowanceRequest,
    AllowanceResult,
    Capabilities,
    IssueRequest,
    IssueResult,
    ProviderAck,
    ProviderError,
    ProviderRef,
    ProviderStatus,
    TrackRange,
    VoidAllowanceRequest,
    VoidRequest,
)
from src.modules.einvoice.providers.ecpay import b2c, errors
from src.modules.einvoice.providers.ecpay.client import EcpayClient, Environment
from src.platform import credentials

CODE = "ecpay"
CREDENTIAL_KINDS: dict[str, str] = {"test": "ecpay_einvoice_test", "live": "ecpay_einvoice_live"}
CREDENTIAL_FIELDS = ("hash_key", "hash_iv")
CREDENTIAL_LABELS = {"hash_key": "HashKey", "hash_iv": "HashIV"}

MSG_B2B = "綠界的 B2B 發票還沒有接上。"
MSG_TRACKS = "綠界的字軌查詢與新增還沒有接上。"
MSG_CANCEL = "綠界的註銷重開會沿用原發票的自訂編號，和本系統的流程不同；請改用作廢再重開。"
MSG_MERCHANT = "尚未填寫綠界的特店編號（{environment}）。"
MSG_UNCONFIRMED = (
    "綠界退回這張發票（代碼 {code}），但無法確認先前是否已經開立；系統會先查詢再決定。"
)
_ENV_LABELS = {"test": "測試環境", "live": "正式環境"}


class EcpayProvider:
    code = CODE

    def __init__(
        self,
        settings: Settings,
        *,
        environment: Environment,
        merchant_id: str,
        hash_key: SecretStr,
        hash_iv: SecretStr,
    ) -> None:
        if settings.app.mode != "production":
            raise RuntimeError("模擬模式不能建立綠界轉接器")
        self.environment = environment
        self._client = EcpayClient(settings, environment, merchant_id, hash_key, hash_iv)

    def __repr__(self) -> str:
        return f"EcpayProvider(environment={self.environment!r})"

    @classmethod
    def from_db(
        cls,
        settings: Settings,
        db: Session,
        company_id: uuid.UUID,
        environment: Literal["test", "live"],
    ) -> "EcpayProvider":
        if settings.app.mode != "production":
            raise RuntimeError("模擬模式不能建立綠界轉接器")
        row = db.get(EinvoiceSettingRow, company_id)
        if row is None:
            raise RuntimeError("公司沒有電子發票設定（einvoice_setting）")
        merchant_id = row.merchant_id_test if environment == "test" else row.merchant_id_live
        if not merchant_id:
            raise RuntimeError(MSG_MERCHANT.format(environment=_ENV_LABELS[environment]))
        keys = credentials.load(db, settings, company_id, CREDENTIAL_KINDS[environment])
        return cls(
            settings,
            environment=environment,
            merchant_id=merchant_id,
            hash_key=keys["hash_key"],
            hash_iv=keys["hash_iv"],
        )

    @staticmethod
    def _b2c_only(kind: str) -> None:
        if kind != "b2c":
            raise ProviderError("unsupported", "b2b_not_ready", MSG_B2B)

    # --- 發票 -------------------------------------------------------------------------------

    def issue(self, req: IssueRequest) -> IssueResult:
        self._b2c_only(req.kind)
        carrier = b2c.carrier_num(req)
        secrets = [carrier] if carrier else []
        try:
            result = self._client.call(b2c.ISSUE, b2c.issue_data(req), write=True, secrets=secrets)
        except ProviderError as err:
            # 傳輸層的退回（trans_*）代表綠界沒有受理，不必補查
            if (
                err.kind == "rejected"
                and err.code != errors.DUPLICATE_RELATE_NUMBER
                and not err.code.startswith(errors.TRANSPORT_PREFIX)
            ):
                self._check_after_rejection(req.relate_number, req.kind, err)
            raise
        return b2c.parse_issue(result)

    def _check_after_rejection(self, relate_number: str, kind: str, err: ProviderError) -> None:
        """開立被退回後以 RelateNumber 補查：查得到 → `duplicate_relate_number`；補查本身失敗
        （逾時、連不上、查到但沒有開立時間：`ambiguous`／`retryable`）→ `ambiguous`，下一次先
        查詢；補查明確查無資料、或補查也被退回（例如金鑰錯誤，重查也不會有結果）時，讓原本的
        `rejected` 拋出。"""
        try:
            status = self.query(
                ProviderRef(relate_number=relate_number, kind=kind, number=None, issued_on=None)  # type: ignore[arg-type]
            )
        except ProviderError as query_err:
            if query_err.kind in ("ambiguous", "retryable"):
                raise ProviderError(
                    "ambiguous", err.code, MSG_UNCONFIRMED.format(code=err.code)
                ) from None
            return
        if status.found:
            raise ProviderError("rejected", errors.DUPLICATE_RELATE_NUMBER, errors.MSG_DUPLICATE)

    def void(self, req: VoidRequest) -> ProviderAck:
        self._b2c_only(req.kind)
        self._client.call(b2c.INVALID, b2c.void_data(req), write=True)
        return ProviderAck(None)

    def cancel_for_reissue(self, req: VoidRequest) -> ProviderAck:
        raise ProviderError("unsupported", "cancel_for_reissue_unsupported", MSG_CANCEL)

    # --- 折讓 -------------------------------------------------------------------------------

    def allowance(self, req: AllowanceRequest) -> AllowanceResult:
        self._b2c_only(req.kind)
        result = self._client.call(b2c.ALLOWANCE, b2c.allowance_data(req), write=True)
        return b2c.parse_allowance(result)

    def void_allowance(self, req: VoidAllowanceRequest) -> ProviderAck:
        self._b2c_only(req.kind)
        self._client.call(b2c.ALLOWANCE_INVALID, b2c.void_allowance_data(req), write=True)
        return ProviderAck(None)

    # --- 查詢 -------------------------------------------------------------------------------

    def _lookup(self, path: str, data: dict) -> dict | None:
        """讀取類的呼叫；`RtnCode != 1` 且不是可重試的代碼時視為查無資料，回 None。"""
        result = self._client.call_raw(path, data, write=False)
        if str(result.get("RtnCode")).strip() == "1":
            return result
        err = self._client.classify(path, result)
        if err.kind == "retryable":
            raise err
        return None

    def query(self, ref: ProviderRef) -> ProviderStatus:
        self._b2c_only(ref.kind)
        if ref.allowance_number is not None:
            data = b2c.query_allowance_data(ref)
            result = self._lookup(b2c.GET_ALLOWANCE_LIST, data)
            if result is None:
                return ProviderStatus(found=False)
            return b2c.parse_allowance_status(result, str(ref.provider_allowance_no))
        result = self._lookup(b2c.GET_ISSUE, b2c.query_invoice_data(ref))
        if result is None:
            return ProviderStatus(found=False)
        return b2c.parse_invoice_status(result)

    # --- 字軌（Task 6）-----------------------------------------------------------------------

    def list_tracks(self, period: str) -> list[TrackRange]:
        raise ProviderError("unsupported", "tracks_not_ready", MSG_TRACKS)

    def add_track(self, rng: TrackRange) -> ProviderAck:
        raise ProviderError("unsupported", "tracks_not_ready", MSG_TRACKS)

    # --- 驗證 -------------------------------------------------------------------------------

    def verify_mobile_barcode(self, code: str) -> bool | None:
        result = self._client.call(
            b2c.CHECK_BARCODE, b2c.barcode_data(code), write=False, secrets=[code]
        )
        return b2c.exists(result)

    def verify_love_code(self, code: str) -> bool | None:
        result = self._client.call(
            b2c.CHECK_LOVE_CODE, b2c.love_code_data(code), write=False, secrets=[code]
        )
        return b2c.exists(result)

    def capabilities(self) -> Capabilities:
        return Capabilities(
            exchange_mode=False,
            cancel_for_reissue=False,
            vendor_member_carrier=True,
            verify_mobile_barcode=True,
            verify_love_code=True,
        )
