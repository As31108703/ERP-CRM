"""模擬加值中心（細部設計 §5.12）：完全在程序內運作，不發任何網路請求，結果可重現。

- 每家公司每期一段模擬字軌 `ZZ00000000`–`ZZ00000999`，號碼依公司、期別依序配發（真實字軌也是
  每期重新分配，號碼在公司＋期別內唯一，裁定 T7-c1）；
- 隨機碼由 RelateNumber 雜湊產生（同一張發票每次算出來都一樣）；
- 開立時間是 `clock.utcnow()`（測試以 monkeypatch 固定時間，裁定 R-9）；
- 同一個 RelateNumber 第二次開立回 `rejected`（`duplicate_relate_number`），與真的加值中心以
  RelateNumber 擋重複相同；
- 教學情境：買方統編 `00000000` 回 `rejected`（示範修正流程）；載具 `/SIMFAIL` 的第一次開立
  先記下發票再回 `ambiguous`（示範「先查詢再決定重送」）；捐贈碼 `000` 驗證為不存在；
- `query` 找到發票時，第一次回「還沒上傳大平台」，之後回「已上傳」（示範存證確認）。

狀態放在模組層級（以 `threading.Lock` 保護），同一個程序內的每個 `SimulatedProvider` 共用；
程序重啟就清空。測試以 `reset_for_tests()` 清空。
"""

import hashlib
import re
import threading
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime

from src.core import clock
from src.modules.einvoice.periods import invoice_period, taipei_date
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

CODE = "simulated"
TRACK = "ZZ"
TRACK_START = 0
TRACK_END = 999
# 教學情境
REJECT_TAX_ID = "00000000"
AMBIGUOUS_CARRIER = "/SIMFAIL"
INVALID_LOVE_CODE = "000"

_MOBILE_BARCODE_RE = re.compile(r"/[0-9A-Z.+-]{7}", re.ASCII)
_LOVE_CODE_RE = re.compile(r"[0-9]{3,7}", re.ASCII)


@dataclass
class _Invoice:
    number: str
    random_number: str
    issued_at: datetime
    queries: int = 0
    voided: bool = False


@dataclass
class _Allowance:
    provider_allowance_no: str
    issued_at: datetime
    queries: int = 0
    voided: bool = False


@dataclass
class _State:
    # (公司, 期別) → 下一個號碼
    next_no: dict[tuple[uuid.UUID, str], int] = field(default_factory=dict)
    # (公司, RelateNumber) → 已開立的發票
    invoices: dict[tuple[uuid.UUID, str], _Invoice] = field(default_factory=dict)
    # (公司, 折讓單號) → 折讓
    allowances: dict[tuple[uuid.UUID, str], _Allowance] = field(default_factory=dict)
    # 已經回過一次 ambiguous 的 (公司, RelateNumber)
    ambiguous_once: set[tuple[uuid.UUID, str]] = field(default_factory=set)
    # 新增的字軌區間（模擬平台只記下來給 list_tracks 顯示）
    extra_tracks: dict[uuid.UUID, list[TrackRange]] = field(default_factory=dict)


_LOCK = threading.Lock()
_STATE = _State()


def reset_for_tests() -> None:
    """清空模擬平台的所有狀態（只給測試用）。"""
    global _STATE
    with _LOCK:
        _STATE = _State()


def random_number_of(relate_number: str) -> str:
    """隨機碼：RelateNumber 的 sha256 取餘數，4 碼（可重現）。"""
    return f"{int(hashlib.sha256(relate_number.encode()).hexdigest(), 16) % 10000:04d}"


def _not_found(what: str) -> ProviderError:
    return ProviderError("rejected", "SIM_NOT_FOUND", f"模擬情境：加值中心找不到這張{what}。")


class SimulatedProvider:
    code = CODE

    def __init__(self, company_id: uuid.UUID) -> None:
        self.company_id = company_id

    def _find(self, relate_number: str | None, number: str | None = None) -> _Invoice | None:
        """以 RelateNumber 找發票；找不到且有號碼時以號碼找（呼叫端須持有 `_LOCK`）。"""
        found = (
            _STATE.invoices.get((self.company_id, relate_number))
            if relate_number is not None
            else None
        )
        if found is None and number is not None:
            found = next(
                (
                    inv
                    for (cid, _rn), inv in _STATE.invoices.items()
                    if cid == self.company_id and inv.number == number
                ),
                None,
            )
        return found

    def _allowance_count(self) -> int:
        """這家公司已開立的折讓張數（呼叫端須持有 `_LOCK`）；不受其他公司影響。"""
        return sum(1 for cid, _no in _STATE.allowances if cid == self.company_id)

    def issue(self, req: IssueRequest) -> IssueResult:
        key = (self.company_id, req.relate_number)
        with _LOCK:
            if key in _STATE.invoices:
                raise ProviderError(
                    "rejected",
                    "duplicate_relate_number",
                    "模擬情境：這張發票已經開立過（RelateNumber 重複），請先查詢。",
                )
            if req.buyer_tax_id == REJECT_TAX_ID:
                raise ProviderError(
                    "rejected",
                    "SIM_TAX_ID",
                    "模擬情境：買方統編 00000000 被加值中心退回。請修改統編再重送。",
                )
            issued_at = clock.utcnow()
            period = invoice_period(taipei_date(issued_at))
            n = _STATE.next_no.get((self.company_id, period), TRACK_START)
            if n > TRACK_END:
                raise ProviderError(
                    "rejected", "SIM_TRACK_EXHAUSTED", "模擬情境：本期的模擬字軌號碼已經用完。"
                )
            _STATE.next_no[(self.company_id, period)] = n + 1
            invoice = _Invoice(
                number=f"{TRACK}{n:08d}",
                random_number=random_number_of(req.relate_number),
                issued_at=issued_at,
            )
            _STATE.invoices[key] = invoice
            carrier = req.carrier_id.get_secret_value() if req.carrier_id is not None else None
            if carrier == AMBIGUOUS_CARRIER and key not in _STATE.ambiguous_once:
                _STATE.ambiguous_once.add(key)
                raise ProviderError(
                    "ambiguous",
                    "SIM_TIMEOUT",
                    "模擬情境：送出後沒有收到加值中心的回應，系統會先查詢再決定是否重送。",
                )
        return IssueResult(invoice.number, invoice.random_number, invoice.issued_at, None)

    def _void_invoice(self, req: VoidRequest) -> ProviderAck:
        with _LOCK:
            invoice = self._find(req.relate_number, req.number)
            if invoice is None:
                raise _not_found("發票")
            invoice.voided = True
        return ProviderAck(None)

    def void(self, req: VoidRequest) -> ProviderAck:
        return self._void_invoice(req)

    def cancel_for_reissue(self, req: VoidRequest) -> ProviderAck:
        return self._void_invoice(req)

    def allowance(self, req: AllowanceRequest) -> AllowanceResult:
        key = (self.company_id, req.allowance_number)
        with _LOCK:
            if key in _STATE.allowances:
                raise ProviderError(
                    "rejected",
                    "duplicate_allowance_number",
                    "模擬情境：這張折讓單已經開立過（折讓單號重複），請先查詢。",
                )
            if self._find(None, req.invoice_number) is None:
                raise _not_found("發票")
            allowance = _Allowance(
                provider_allowance_no=f"SIM{self._allowance_count() + 1:013d}",
                issued_at=clock.utcnow(),
            )
            _STATE.allowances[key] = allowance
        return AllowanceResult(allowance.provider_allowance_no, allowance.issued_at)

    def void_allowance(self, req: VoidAllowanceRequest) -> ProviderAck:
        with _LOCK:
            allowance = _STATE.allowances.get((self.company_id, req.allowance_number))
            if allowance is None:
                raise _not_found("折讓單")
            allowance.voided = True
        return ProviderAck(None)

    def query(self, ref: ProviderRef) -> ProviderStatus:
        with _LOCK:
            if ref.allowance_number is not None:
                allowance = _STATE.allowances.get((self.company_id, ref.allowance_number))
                if allowance is None:
                    return ProviderStatus(found=False)
                allowance.queries += 1
                return ProviderStatus(
                    found=True,
                    issued_at=allowance.issued_at,
                    uploaded=allowance.queries > 1,
                    voided=allowance.voided,
                )
            invoice = self._find(ref.relate_number)
            if invoice is None:
                return ProviderStatus(found=False)
            invoice.queries += 1
            return ProviderStatus(
                found=True,
                number=invoice.number,
                random_number=invoice.random_number,
                issued_at=invoice.issued_at,
                uploaded=invoice.queries > 1,
                voided=invoice.voided,
            )

    def list_tracks(self, period: str) -> list[TrackRange]:
        with _LOCK:
            used = _STATE.next_no.get((self.company_id, period), TRACK_START) - TRACK_START
            extra = [r for r in _STATE.extra_tracks.get(self.company_id, []) if r.period == period]
        return [
            TrackRange(period, TRACK, TRACK_START, TRACK_END, status="in_use", used_count=used),
            *extra,
        ]

    def add_track(self, rng: TrackRange) -> ProviderAck:
        """與綠界相同：可以安全重送（同一段已設定就不再新增），新增後即為使用中。"""
        added = replace(rng, status="in_use", used_count=0)
        with _LOCK:
            extra = _STATE.extra_tracks.setdefault(self.company_id, [])
            key = (rng.period, rng.track, rng.start_no)
            if all((r.period, r.track, r.start_no) != key for r in extra):
                extra.append(added)
        return ProviderAck(None)

    def verify_mobile_barcode(self, code: str) -> bool | None:
        return _MOBILE_BARCODE_RE.fullmatch(code) is not None

    def verify_love_code(self, code: str) -> bool | None:
        return code != INVALID_LOVE_CODE and _LOVE_CODE_RE.fullmatch(code) is not None

    def capabilities(self) -> Capabilities:
        return Capabilities(
            exchange_mode=False,
            cancel_for_reissue=True,
            vendor_member_carrier=True,
            verify_mobile_barcode=True,
            verify_love_code=True,
        )
