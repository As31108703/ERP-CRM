"""綠界字軌（配號區間）的欄位對應：查詢財政部配號結果、查詢已設定的字軌與使用狀況、新增字軌並啟用。

開工查證（2026-11-17 查閱綠界開發者文件 developers.ecpay.com.tw，各頁的 `.md` 版本）：
- B2C 查詢財政部配號結果 https://developers.ecpay.com.tw/7859/ →
  `/B2CInvoice/GetGovInvoiceWordSetting`（B2B 同名 /25200/ →
  `/B2BInvoice/GetGovInvoiceWordSetting`）：InvoiceYear（民國年 3 碼，只能查去年、今年、明年）；
  回應 InvoiceInfo[] 有 InvoiceTerm（`1`＝1–2 月 … `6`＝11–12 月）、InvType、
  InvoiceHeader（字軌）、InvoiceStart、InvoiceEnd（8 碼，尾數 00／50 起、49／99 止，一本 50 號）、
  Number（本數）。這是大平台授權給綠界的號碼，不分 B2C／B2B。
- B2C 字軌與配號設定 /7870/ → `/B2CInvoice/AddInvoiceWordSetting`（B2B /24206/ →
  `/B2BInvoice/AddInvoiceWordSetting`）：InvoiceTerm、InvoiceYear（只能今年、明年；不可小於當年的
  期別）、InvType、**InvoiceCategory（B2C 固定 `1`、B2B 固定 `2`：字軌分 B2C 與 B2B 各自設定）**、
  InvoiceHeader、InvoiceStart、InvoiceEnd；回應 TrackID。新增後狀態是「已審核、未啟用」，要再呼叫
  設定字軌號碼狀態才能開立。不可在多個發票系統設定相同區間。
- B2C 設定字軌號碼狀態 /7875/ → `/B2CInvoice/UpdateInvoiceWordStatus`（B2B /24211/）：TrackID、
  InvoiceStatus（`0` 停用、`1` 暫停、`2` 啟用；停用後不能再啟用）。
- B2C 查詢字軌 /7881/ → `/B2CInvoice/GetInvoiceWordSetting`（B2B /24219/）：InvoiceYear、
  InvoiceTerm（`0` 全部）、UseStatus（`0` 全部）、InvoiceCategory 必填；回應 InvoiceInfo[] 有
  TrackID、InvoiceTerm、InvType、InvoiceHeader、InvoiceStart、InvoiceEnd、**InvoiceNo（目前已使用
  號碼）**、UseStatus（`1` 未啟用、`2` 使用中、`3` 已停用、`4` 暫停中、`5` 待審核、
  `6` 審核不通過）。
  **沒有「已使用張數」欄位**：以 InvoiceNo − InvoiceStart + 1 換算（InvoiceNo 空白或小於起號為 0）。
- 空白未使用字軌（E0402，細部設計待查證 8）：B2C 文件有「設定空白發票是否自動上傳」
  /64122/ → `/B2CInvoice/BlankInvAutoUploadSetting`（IsAutoUpload）、「查詢空白未使用發票」
  /64106/、「下載空白發票清單」/64133/。**綠界可以代為上傳空白發票，但要營業人在大平台授權綠界代
  上傳，並設定自動上傳**；B2B 文件沒有對應的 API。本 Task 不接這三支（介面沒有對應的方法）。

與本計畫不同之處（文件為準）：
- 字軌分 B2C（InvoiceCategory 1）與 B2B（2）兩組設定，`TrackRange` 沒有類別欄位。有統編的
  發票也走 B2C API（`provider.py`），所以只需要 B2C 字軌：
  - `list_tracks` 列 B2C 那組（B2B 存證開啟時加上 B2B 那組），再加上大平台已授權但還沒設定到
    綠界的區間（`status="authorized"`、`used_count=0`）。授權配號或字軌查詢回非 1 代碼（查無
    資料，例如新公司還沒授權或還沒設定）時當成沒有（fix round 1，I-1）；
  - `add_track` 只新增到 B2C；同一段已在 B2B 那組、或已停用、待審核、審核不通過時退回
    （`track_unusable`，fix round 1，M-3）。B2B 也有新增與啟用 API（/24206/、/24211/），
    B2B 存證開啟時才需要。
- 已使用張數以 InvoiceNo 換算（見上）；`status` 以英文代碼表示 UseStatus（`STATUSES`）。
- `add_track` 先查有沒有同一段已設定：有就只做啟用（重送不會重複新增），沒有才新增再啟用。

文件沒寫、待以綠界測試帳號確認：
- InvoiceNo 是「最後一張已用的號碼」還是「下一張要用的號碼」，還沒用過時回空白、`0` 或起號前一號。
- 同一段重複新增時的回應代碼；InvoiceInfo 的實際格式（文件範例寫成物件，型別寫 Array；兩種都接受）。
- 沒有開通 B2B 的特店查 B2B 字軌會回什麼。
"""

from dataclasses import dataclass
from typing import Any, Literal

from src.modules.einvoice.periods import ROC_OFFSET, period_range
from src.modules.einvoice.providers.base import ProviderError, TrackRange

Category = Literal["b2c", "b2b"]
CATEGORY_CODES: dict[str, int] = {"b2c": 1, "b2b": 2}
_PREFIX: dict[str, str] = {"b2c": "/B2CInvoice", "b2b": "/B2BInvoice"}


def path(category: str, action: str) -> str:
    return f"{_PREFIX[category]}/{action}"


GOV = "GetGovInvoiceWordSetting"
SETTINGS = "GetInvoiceWordSetting"
ADD = "AddInvoiceWordSetting"
UPDATE_STATUS = "UpdateInvoiceWordStatus"
WRITE_ACTIONS = frozenset({ADD, UPDATE_STATUS})

# 查詢字軌的 UseStatus → `TrackRange.status`（外部規格的翻譯）
STATUSES: dict[str, str] = {
    "1": "not_enabled",
    "2": "in_use",
    "3": "disabled",
    "4": "paused",
    "5": "pending_review",
    "6": "review_rejected",
}
STATUS_AUTHORIZED = "authorized"
# 不認得的 UseStatus：不當成可以開立（`entity.track_usable` 只認使用中與沒有狀態，T9 RM-1）
STATUS_UNKNOWN = "unknown"
ENABLE = 2


def _status(raw: object) -> str | None:
    """沒有 UseStatus（缺欄位或空字串）時 None（可開立，與以前相同）；只有不認得的非空值才是
    `unknown`（T13 M-7）。"""
    value = str(raw if raw is not None else "").strip()
    if not value:
        return None
    return STATUSES.get(value, STATUS_UNKNOWN)


ALL = 0
BOOK = 50

# 已設定但不能再啟用的狀態（停用後不能再啟用；待審核、審核不通過要到綠界後台處理）
UNUSABLE = frozenset({"disabled", "pending_review", "review_rejected"})
MSG_UNUSABLE = "這段字軌在綠界已停用、待審核或審核不通過，不能從這裡啟用。請到綠界廠商後台處理。"
MSG_IN_B2B = "這段字軌已設定在綠界的 B2B 字軌，不能再設定到 B2C。請到綠界廠商後台確認。"
MSG_RANGE = "起始號碼尾數要是 00 或 50，結束號碼尾數要是 49 或 99（綠界以 50 張為一組）。"
MSG_NO_TRACK_ID = "綠界沒有回傳字軌的編號，無法啟用這段字軌。請到綠界廠商後台確認並啟用。"


@dataclass(frozen=True)
class Setting:
    track_id: str
    header: str
    start: int
    end: int
    invoice_type: str
    status: str | None
    used_count: int


def year_term(period: str) -> tuple[str, int]:
    """期別（民國年＋雙數月，如 `11512`）→ 綠界的 InvoiceYear（`115`）與 InvoiceTerm（`6`）。"""
    first, _last = period_range(period)
    return f"{first.year - ROC_OFFSET:03d}", (first.month + 1) // 2


def _infos(result: dict[str, Any]) -> list[dict[str, Any]]:
    raw = result.get("InvoiceInfo")
    if isinstance(raw, dict):
        raw = [raw]
    return [i for i in raw if isinstance(i, dict)] if isinstance(raw, list) else []


def _int(value: Any) -> int | None:
    text = str(value if value is not None else "").strip()
    return int(text) if text.isdigit() else None


# --- 查詢 ---------------------------------------------------------------------------------


def gov_data(year: str) -> dict[str, Any]:
    return {"InvoiceYear": year}


def parse_gov(result: dict[str, Any], term: int) -> list[tuple[str, int, int, str]]:
    """當期大平台授權給綠界的號碼（字軌、起、迄、字軌類別），相鄰的本數合併成一段。"""
    books = []
    for info in _infos(result):
        start, end = _int(info.get("InvoiceStart")), _int(info.get("InvoiceEnd"))
        header = str(info.get("InvoiceHeader") or "").strip().upper()
        if _int(info.get("InvoiceTerm")) != term or start is None or end is None or not header:
            continue
        books.append((header, start, end, str(info.get("InvType") or "07").strip() or "07"))
    merged: list[tuple[str, int, int, str]] = []
    for header, start, end, inv_type in sorted(books):
        if merged and merged[-1][0] == header and merged[-1][3] == inv_type:
            last = merged[-1]
            if start <= last[2] + 1:
                merged[-1] = (header, last[1], max(last[2], end), inv_type)
                continue
        merged.append((header, start, end, inv_type))
    return merged


def settings_data(year: str, term: int, category: str) -> dict[str, Any]:
    return {
        "InvoiceYear": year,
        "InvoiceTerm": term,
        "UseStatus": ALL,
        "InvoiceCategory": CATEGORY_CODES[category],
    }


def parse_settings(result: dict[str, Any], term: int) -> list[Setting]:
    out = []
    for info in _infos(result):
        start, end = _int(info.get("InvoiceStart")), _int(info.get("InvoiceEnd"))
        header = str(info.get("InvoiceHeader") or "").strip().upper()
        if _int(info.get("InvoiceTerm")) != term or start is None or end is None or not header:
            continue
        last = _int(info.get("InvoiceNo"))
        used = 0 if last is None or last < start else min(last, end) - start + 1
        out.append(
            Setting(
                track_id=str(info.get("TrackID") or "").strip(),
                header=header,
                start=start,
                end=end,
                invoice_type=str(info.get("InvType") or "07").strip() or "07",
                status=_status(info.get("UseStatus")),
                used_count=used,
            )
        )
    return out


def _subtract(start: int, end: int, taken: list[tuple[int, int]]) -> list[tuple[int, int]]:
    pieces = [(start, end)]
    for t_start, t_end in taken:
        nxt = []
        for p_start, p_end in pieces:
            if t_end < p_start or t_start > p_end:
                nxt.append((p_start, p_end))
                continue
            if p_start < t_start:
                nxt.append((p_start, t_start - 1))
            if t_end < p_end:
                nxt.append((t_end + 1, p_end))
        pieces = nxt
    return pieces


def merge(
    period: str, gov: list[tuple[str, int, int, str]], settings: list[Setting]
) -> list[TrackRange]:
    """已設定的字軌（含使用張數）＋大平台已授權但還沒設定的區間（`authorized`）。"""
    out = [
        TrackRange(
            period=period,
            track=s.header,
            start_no=s.start,
            end_no=s.end,
            invoice_type=s.invoice_type,
            status=s.status,
            used_count=s.used_count,
        )
        for s in settings
    ]
    for header, start, end, inv_type in gov:
        taken = [(s.start, s.end) for s in settings if s.header == header]
        for p_start, p_end in _subtract(start, end, taken):
            out.append(
                TrackRange(
                    period=period,
                    track=header,
                    start_no=p_start,
                    end_no=p_end,
                    invoice_type=inv_type,
                    status=STATUS_AUTHORIZED,
                    used_count=0,
                )
            )
    return sorted(out, key=lambda r: (r.track, r.start_no))


# --- 新增與啟用 -----------------------------------------------------------------------------


def check_range(rng: TrackRange) -> None:
    if (
        rng.start_no % BOOK != 0
        or rng.end_no % BOOK != BOOK - 1
        or rng.end_no <= rng.start_no
        or rng.end_no > 99_999_999
    ):
        raise ProviderError("rejected", "track_range_invalid", MSG_RANGE)


def add_data(rng: TrackRange, category: str) -> dict[str, Any]:
    year, term = year_term(rng.period)
    return {
        "InvoiceTerm": term,
        "InvoiceYear": year,
        "InvType": rng.invoice_type,
        "InvoiceCategory": str(CATEGORY_CODES[category]),
        "InvoiceHeader": rng.track.upper(),
        "InvoiceStart": f"{rng.start_no:08d}",
        "InvoiceEnd": f"{rng.end_no:08d}",
    }


def parse_track_id(result: dict[str, Any]) -> str:
    track_id = str(result.get("TrackID") or "").strip()
    if not track_id:
        raise ProviderError("rejected", "track_id_missing", MSG_NO_TRACK_ID)
    return track_id


def enable_data(track_id: str) -> dict[str, Any]:
    return {"TrackID": track_id, "InvoiceStatus": ENABLE}


def find(settings: list[Setting], rng: TrackRange) -> Setting | None:
    track = rng.track.upper()
    return next(
        (s for s in settings if (s.header, s.start, s.end) == (track, rng.start_no, rng.end_no)),
        None,
    )


def overlaps(settings: list[Setting], rng: TrackRange) -> bool:
    track = rng.track.upper()
    return any(
        s.header == track and not (rng.end_no < s.start or rng.start_no > s.end) for s in settings
    )
