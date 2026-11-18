"""綠界轉接器（細部設計 §5.2、§5.12）：B2C 的開立、作廢、折讓、折讓作廢、查詢、手機條碼與
捐贈碼驗證（Task 4）；B2B 存證與字軌（Task 6，查證結果見 `b2b.py`、`tracks.py`）。

- **只在正式模式建構**：`settings.app.mode != "production"` 時拋 `RuntimeError`（Review
  Focus 4），模擬模式在任何情況下都不會連到綠界。
- `from_db` 在建構時就讀出特店編號與金鑰（送出工作在呼叫加值中心前會關掉讀取的資料庫連線）。
- 欄位對應只在 `b2c.py`、`b2b.py`、`tracks.py`；這裡只決定呼叫哪支 API、是不是寫入類、要遮蔽
  哪些值。
- **買方有統編的發票（我方 `kind="b2b"`）走綠界的 B2C API**（裁定 T6-b2b-route REVISED）：帶
  CustomerIdentifier 與我方的稅額（`b2c.py`「有統編的發票」）。這是綠界文件的建議（B2B 首頁
  /24139/、開立頁 /24230/），不必先維護交易對象、可以用 RelateNumber 查詢補救、可以開混合稅別、
  只需要一組 B2C 字軌。我方資料仍是 `kind="b2b"`（7 天存證期限、A4 證明聯不變）；作廢、折讓、
  查詢也都走 B2C 端點。
- B2B 存證 API（`b2b.py`）保留為能力，預設不使用；建構時 `b2b_storage=True` 才改走
  `/B2BInvoice/*`（交易對象維護沒有接、查詢一定要發票號碼，見 `b2b.py`）。
- 開立被退回（`rejected`）時以 RelateNumber 再查一次：查得到代表先前那次其實開好了
  （例如逾時後重送），改回 `duplicate_relate_number`，送出工作會改走查詢記下結果；補查本身
  因逾時、連不上或缺開立時間而失敗時回 `ambiguous`（不知道開了沒，下一次先查詢）；查無資料
  才維持 `rejected`。
  這不依賴綠界「RelateNumber 重複」的代碼（文件沒有公開）。
  B2B 存證（`b2b_storage=True`）的查詢一定要發票號碼與日期：開立被退回時不補查（只有重複代碼
  會轉成 `duplicate_relate_number`），沒有號碼的查詢回 `unsupported`；開立與折讓的時間由我方
  帶入（見 `b2b.py`）。
- **作廢、折讓、查詢依發票開立時用的 API 選端點**（Task 13，T5／T6 RM-3）：開立與查詢結果帶
  `api`（`b2c` 或 `b2b_storage`），發票記在 `issue_api`；之後的請求以 `issued_via` 帶回，轉接器
  依它選端點，不看建構時的 `b2b_storage`。`issued_via` 為 None（還沒開出）時才依 `kind` 與旗標。
- 驗證手機條碼與捐贈碼時，查詢的號碼也當成要遮蔽的值（個資）。
"""

import uuid
from dataclasses import replace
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
    ProviderUnavailable,
    TrackRange,
    VoidAllowanceRequest,
    VoidRequest,
)
from src.modules.einvoice.providers.ecpay import b2b, b2c, errors, tracks
from src.modules.einvoice.providers.ecpay.client import EcpayClient, Environment
from src.platform import credentials

CODE = "ecpay"
API_B2C = "b2c"
API_B2B_STORAGE = "b2b_storage"
CREDENTIAL_KINDS: dict[str, str] = {"test": "ecpay_einvoice_test", "live": "ecpay_einvoice_live"}
CREDENTIAL_FIELDS = ("hash_key", "hash_iv")
CREDENTIAL_LABELS = {"hash_key": "HashKey", "hash_iv": "HashIV"}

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
        b2b_storage: bool = False,
    ) -> None:
        if settings.app.mode != "production":
            raise RuntimeError("模擬模式不能建立綠界轉接器")
        self.environment = environment
        self.b2b_storage = b2b_storage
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
            raise ProviderUnavailable("公司沒有電子發票設定（einvoice_setting）")
        merchant_id = row.merchant_id_test if environment == "test" else row.merchant_id_live
        if not merchant_id:
            raise ProviderUnavailable(MSG_MERCHANT.format(environment=_ENV_LABELS[environment]))
        keys = credentials.load(db, settings, company_id, CREDENTIAL_KINDS[environment])
        return cls(
            settings,
            environment=environment,
            merchant_id=merchant_id,
            hash_key=keys["hash_key"],
            hash_iv=keys["hash_iv"],
        )

    # --- 發票 -------------------------------------------------------------------------------

    def _storage(self, kind: str, issued_via: str | None = None) -> bool:
        """這張要走 B2B 存證 API。已開出的發票依開立時用的 API（`issued_via`）；還沒開出的依
        `kind` 與 `b2b_storage`（預設不走：有統編的發票也用 B2C API）。"""
        if issued_via is not None:
            return issued_via == API_B2B_STORAGE
        return kind == "b2b" and self.b2b_storage

    def _api(self, kind: str, issued_via: str | None = None) -> str:
        return API_B2B_STORAGE if self._storage(kind, issued_via) else API_B2C

    def issue(self, req: IssueRequest) -> IssueResult:
        if self._storage(req.kind):
            invoice_time = b2b.send_time()
            result = self._client.call(b2b.ISSUE, b2b.issue_data(req, invoice_time), write=True)
            return replace(b2b.parse_issue(result, invoice_time), api=API_B2B_STORAGE)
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
        return replace(b2c.parse_issue(result), api=API_B2C)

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
        if self._storage(req.kind, req.issued_via):
            self._client.call(b2b.INVALID, b2b.void_data(req), write=True)
            return ProviderAck(None)
        self._client.call(b2c.INVALID, b2c.void_data(req), write=True)
        return ProviderAck(None)

    def cancel_for_reissue(self, req: VoidRequest) -> ProviderAck:
        raise ProviderError("unsupported", "cancel_for_reissue_unsupported", MSG_CANCEL)

    # --- 折讓 -------------------------------------------------------------------------------

    def allowance(self, req: AllowanceRequest) -> AllowanceResult:
        if self._storage(req.kind, req.issued_via):
            allowance_time = b2b.send_time()
            result = self._client.call(
                b2b.ALLOWANCE, b2b.allowance_data(req, allowance_time), write=True
            )
            return b2b.parse_allowance(result, allowance_time)
        result = self._client.call(b2c.ALLOWANCE, b2c.allowance_data(req), write=True)
        return b2c.parse_allowance(result)

    def void_allowance(self, req: VoidAllowanceRequest) -> ProviderAck:
        if self._storage(req.kind, req.issued_via):
            self._client.call(b2b.CANCEL_ALLOWANCE, b2b.void_allowance_data(req), write=True)
            return ProviderAck(None)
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
        status = self._query(ref)
        return replace(status, api=self._api(ref.kind, ref.issued_via)) if status.found else status

    def _query(self, ref: ProviderRef) -> ProviderStatus:
        if self._storage(ref.kind, ref.issued_via):
            return self._query_b2b(ref)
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

    def _query_b2b(self, ref: ProviderRef) -> ProviderStatus:
        if ref.allowance_number is not None:
            result = self._lookup(b2b.GET_ALLOWANCE, b2b.query_allowance_data(ref))
            if result is None:
                return ProviderStatus(found=False)
            return b2b.parse_allowance_status(result, str(ref.provider_allowance_no))
        result = self._lookup(b2b.GET_ISSUE, b2b.query_invoice_data(ref))
        if result is None:
            return ProviderStatus(found=False)
        return b2b.parse_invoice_status(result)

    # --- 字軌（Task 6）-----------------------------------------------------------------------

    def _settings(self, year: str, term: int, category: str) -> list[tracks.Setting]:
        """已設定的字軌；綠界回「查無資料」等非 1 代碼時當成沒有（新公司還沒設定任何字軌、
        沒有開通 B2B）。連線、HTTP 與 TransCode（金鑰或特店編號錯誤）的錯誤照常拋出。"""
        result = self._lookup(
            tracks.path(category, tracks.SETTINGS), tracks.settings_data(year, term, category)
        )
        return [] if result is None else tracks.parse_settings(result, term)

    def list_tracks(self, period: str) -> list[TrackRange]:
        """已設定到綠界的 B2C 字軌（含使用張數；`b2b_storage` 時加上 B2B 字軌）＋大平台已授權但
        還沒設定的區間。授權配號「查無資料」（還沒授權給綠界或還沒配號）時當成沒有。"""
        year, term = tracks.year_term(period)
        gov = self._lookup(tracks.path("b2c", tracks.GOV), tracks.gov_data(year))
        settings = self._settings(year, term, "b2c")
        if self.b2b_storage:
            settings += self._settings(year, term, "b2b")
        return tracks.merge(period, [] if gov is None else tracks.parse_gov(gov, term), settings)

    def add_track(self, rng: TrackRange) -> ProviderAck:
        """新增到 B2C 字軌後啟用；同一段已經設定過時只啟用（重送不會重複新增）。已停用、待審核
        或審核不通過的同一段、或同一段已設定在 B2B 時退回（`track_unusable`）。"""
        tracks.check_range(rng)
        year, term = tracks.year_term(rng.period)
        if tracks.overlaps(self._settings(year, term, "b2b"), rng):
            raise ProviderError("rejected", "track_unusable", tracks.MSG_IN_B2B)
        existing = tracks.find(self._settings(year, term, "b2c"), rng)
        if existing is not None and existing.track_id:
            track_id = existing.track_id
            if existing.status == "in_use":
                return ProviderAck(track_id)
            if existing.status in tracks.UNUSABLE:
                raise ProviderError("rejected", "track_unusable", tracks.MSG_UNUSABLE)
        else:
            result = self._client.call(
                tracks.path("b2c", tracks.ADD), tracks.add_data(rng, "b2c"), write=True
            )
            track_id = tracks.parse_track_id(result)
        self._client.call(
            tracks.path("b2c", tracks.UPDATE_STATUS), tracks.enable_data(track_id), write=True
        )
        return ProviderAck(track_id)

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
