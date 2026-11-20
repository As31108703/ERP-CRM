"""「需要處理」清單、首頁卡片摘要與記帳士的「發票異常」計數（細部設計 §5.6「時限提醒」、§5.10、
§5.13；Task 13）。全部唯讀。

`items(db, company_id, now) -> list[AttentionItem]`：每一項都寫出原因（`title`）與下一步
（`next_step`），有期限時帶 `deadline_at`（前端算倒數）。`invoice_id` 是要點開的發票（折讓的項目是
原發票，另帶 `allowance_id`；`number` 是原發票號碼），清單層級的項目兩者都是 None。

**發票異常**（`ANOMALY_CODES`；`count` 只算這些，同一張發票或折讓只算一次）：
- `rejected`：被加值中心退回（發票，或退回產生而沒有開出的折讓）：`title` 是錯誤訊息，下一步
  「修改後按『重送』」。已人工確認「沒有開出」的折讓不再列。
- `duplicate_number`：加值中心回傳的號碼已用在另一張發票。
- `send_failed`：還沒開出、送出失敗過（`last_error_code` 有值）：**第一次失敗就列**（SP6 使用者
  決定，原本要失敗 4 次以上）。第一次「送出加值中心失敗：{錯誤}」，之後「已經送出 {n} 次仍然
  失敗：{錯誤}」。可以重新送出時（`manual.may_retry`）下一步「系統會自動重試，你也可以按『重試』
  立刻重新送出」並帶動作 `retry_issue`（`einvoice.retry`，新的世代重新排入；上一次可能已開出時
  先查詢，不會重複開立）；送出結果不確定、正在查詢的（`issuing` + `needs_query`）說明會先查詢、
  不帶動作。暫停中（`held_reason`）的不列（列在 `held_not_live`，恢復後才會送出）。按了重試之後
  錯誤會清掉（`manual.retry`），工作執行前不再列出；再失敗時重新出現。
- `deadline_near`：距離存證期限不到 24 小時、還沒存證；`store_overdue`：過了存證期限仍未存證（
  已開出的：「加值中心還沒把這張發票上傳到財政部，已超過存證期限。請聯絡綠界客服確認」）。
  發票與折讓都看；暫停中（`held_reason`）的發票還沒開立，不看期限（開出時重算）；已確認存證
  （`stored_at`）的不看（作廢或註銷處理中的發票仍是 `void_pending`／`cancel_pending`，T13 I-1）。
- `needs_manual_check`：送出後沒有確定結果（`issuing` + `needs_query`）而送出工作已經停止重試
  （工作 `dead` 或不存在）：系統無法自動復原（T3／T6 交接）。
- `allowance_unconfirmed`、`allowance_void_unconfirmed`：折讓或折讓作廢沒有確定結果，等人到加值
  中心後台確認（Task 5、Task 7 的確認命令）。
- `void_rejected`：使用者的作廢或註銷被加值中心退回（或送出前已過作廢期限），發票回到已開立；
  `void_stuck`：作廢或註銷的送出工作已停止重試（`dead`），發票停在作廢中或註銷中，動作
  `retry_void`；`allowance_void_stuck`：折讓作廢的工作已停止重試，動作 `retry_allowance_void`
  （SP4 最終審查 I-1，見 `_void_anomalies`）。

查詢只取可能有異常的列（條件寫在 SQL 裡，T13 I-3）：已存證、沒有錯誤的折讓與暫停中的發票不載入。

**其他提醒**（不計入發票異常）：
- `reconcile_mismatch`：最近一次每日字軌比對不符（`reconcile`），`title` 是比對的句子。
- `reconcile_failed`：電子發票啟用中，最近一次比對之後有比對工作重試多次仍然失敗（`dead`）；
  `reconcile_stale`：最近一次比對已經是 `STALE_DAYS` 天以前（T13 M-4）。
- `track_low`：本期能開立的字軌少於一成（`tracks.period_stat`），每段字軌一項：「字軌 {track} 本期
  只剩 {remaining} 張，請向國稅局申請增加並在大平台取號」。
- `held_not_live`：暫停送出的發票（設定還沒啟用、電子發票暫停、關閉自動開立），依原因各一項。
- `draft_waiting`：等確認的通路彙總發票草稿（撥款資料已更新的請先更新草稿）。
- `platform_reminder`：要到平台加值中心開立的發票（只列金額大於 0 的，T7 M-4）。
- `return_waiting`：銷貨退回在等原發票開出（裁定 R-13）；`return_stuck`：原發票已開立、退回仍是
  accepted 卻沒有任何作廢或折讓紀錄（T5 複審）。
- `platform_voided`：通路彙總發票已作廢、這個月沒有有效的發票開給平台（T7 RM-3）；
  `settlement_unapplied`：撥款資料已更新，但草稿已撤回、或整筆都是平台加值中心開立而沒有草稿，
  系統無法套用新的撥款資料（T7 M-2）。這兩項帶 `request_id`（通路彙總發票請求）與
  `actions.rebuild_draft`（`einvoice.draft.rebuild`，依目前的撥款資料重建草稿，T13 c1）。
- `store_skipped`：門市銷售單有稅別合計是負數而沒有登錄的發票（T10 M-5）。
- `filed_period_changed`：已申報的營業稅期在申報之後才登錄（外部發票、門市補登）或撤回（門市
  銷售單作廢）的發票（T10 c6、M-4），以及申報之後才記下開立結果（`recorded_at`；送出後沒有確定
  結果、之後才查到已開出）而開立時間落在已申報期別的系統發票與折讓（T13 c3），以及申報之後才
  作廢、開立時間落在已申報期別的折讓（SP4 最終審查 I-2）；記帳士重新開啟並再次申報後（申報
  時間晚於變動）不再列出。

每一項另有 `request_id`（只有通路彙總的兩項有值）與 `actions`（`{動作: 目前角色能不能執行}`，
大部分是空的；`retry_issue`、`rebuild_draft`、`retry_void`、`retry_allowance_void` 見 `ACTIONS`）。

`count(db, company_id)`（記帳士待辦 `extra` 的「發票異常」，裁定 R-2）與 `summary(db, company_id,
now)`（`GET /summary`：`{status, status_label, headline, attention_count, held_count,
current_period, current_period_label}`）。`status_label` 是首頁卡片的狀態（設定中與尚未設定都是
「電子發票尚未開通」、暫停是「電子發票暫停中」）；`headline` 是卡片的標題：`live` 時
「發票異常 N 張」
（沒有異常時「沒有發票異常」），其他狀態同 `status_label`。
"""

import uuid
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta
from typing import Any

from sqlalchemy import and_, or_, text
from sqlmodel import Session, select

from src.core import clock
from src.modules.einvoice import allowances as alw
from src.modules.einvoice import api, drafts, issuing, manual, tracks, voiding
from src.modules.einvoice.entity import (
    TRACK_ABSENT,
    EinvoiceAllowanceRow,
    EinvoiceReconcileRunRow,
    EinvoiceRow,
    EinvoiceSettingRow,
    EinvoiceTrackRow,
    EinvoiceVoidRow,
    track_usable,
)
from src.modules.einvoice.periods import TAIPEI, invoice_period, period_label, taipei_date
from src.modules.einvoice.store_handler import NEGATIVE_SUM

NEAR = timedelta(hours=24)
ANOMALY_CODES = frozenset(
    {
        "rejected",
        "duplicate_number",
        "send_failed",
        "deadline_near",
        "store_overdue",
        "needs_manual_check",
        "allowance_unconfirmed",
        "allowance_void_unconfirmed",
        "void_rejected",
        "void_stuck",
        "allowance_void_stuck",
    }
)
# 會盯存證期限的狀態（還沒存證、也沒有失效）
_DEADLINE_STATUSES = ("queued", "issuing", "issued", "rejected", "void_pending", "cancel_pending")
_ALLOWANCE_DEADLINE = ("queued", "issuing", "issued")
_UNISSUED = ("queued", "issuing")

STATUS_LABELS = {
    "not_configured": "電子發票尚未開通",
    "testing": "電子發票尚未開通",
    "live": "電子發票已啟用",
    "suspended": "電子發票暫停中",
}
HEADLINE_ANOMALIES = "發票異常 {n} 張"
HEADLINE_OK = "沒有發票異常"
NEXT_REJECTED = "修改後按『重送』"
NEXT_DUPLICATE = "請向加值中心確認這張發票的號碼，確認後按『重試』，系統會先查詢再記下結果"
SEND_FAILED_FIRST = "送出加值中心失敗：{message}"
SEND_FAILED_TITLE = "已經送出 {n} 次仍然失敗：{message}"
SEND_FAILED_NEXT = "系統會自動重試，你也可以按『重試』立刻重新送出"
SEND_FAILED_NEXT_QUERY = (
    "上一次送出沒有確定結果，系統會先向加值中心查詢這張發票有沒有開出，再決定是否重送"
)
NEAR_TITLE_UNISSUED = "這張發票還沒開出，距離存證期限不到 24 小時"
NEAR_NEXT_UNISSUED = "加值中心恢復後系統會自動送出，也可以按『重試』；有錯誤的請先修正"
NEAR_TITLE_ISSUED = "這張發票距離存證期限不到 24 小時，加值中心還沒確認上傳到財政部"
NEAR_NEXT_ISSUED = "系統每 30 分鐘向加值中心確認一次；到期前仍未存證請聯絡綠界客服"
OVERDUE_TITLE = "加值中心還沒把這張發票上傳到財政部，已超過存證期限"
OVERDUE_NEXT = "請聯絡綠界客服確認"
OVERDUE_TITLE_UNISSUED = "這張發票還沒開出，已超過存證期限"
OVERDUE_NEXT_UNISSUED = "請盡快修正後送出；逾期開立可能被國稅局處罰"
MANUAL_TITLE = "送出後沒有收到加值中心的回應，系統也無法再自動確認這張發票有沒有開出"
MANUAL_NEXT = "請到加值中心的廠商後台查這張發票；沒有開出的話按『重試』，系統會先查詢再決定是否重送"
ALLOWANCE_PREFIX = "折讓單 {no}："
UNCONFIRMED_NEXT = "到加值中心的廠商後台確認後，在發票明細按『確認是否已開立』"
VOID_UNCONFIRMED_NEXT = "到加值中心的廠商後台確認後，在發票明細按『確認是否已作廢』"
ALLOWANCE_REJECTED_NEXT = "確認折讓內容後重新開立折讓單；由退回產生的可以作廢退回單後重新過帳"
TRACK_LOW = "字軌 {track} 本期只剩 {remaining} 張，請向國稅局申請增加並在大平台取號"
TRACK_LOW_NEXT = "取號後在『字軌』頁新增字軌區間"
RECONCILE_NEXT = "請到綠界廠商後台核對字軌的已用張數，找出系統沒有記錄的發票"
RECONCILE_FAILED = "每日發票比對重試多次仍然失敗，最近的比對結果可能不是最新的"
RECONCILE_FAILED_NEXT = (
    "請確認加值中心的金鑰與連線；系統明天 04:00 會再比對，持續失敗請聯絡系統管理員"
)
RECONCILE_STALE = "最近一次完成的每日發票比對是 {run_on}，之後沒有新的比對結果"
RECONCILE_STALE_NEXT = "請確認電子發票設定與加值中心的連線；持續沒有比對請聯絡系統管理員"
STALE_DAYS = 3
HELD_TITLES = {
    "not_live": "有 {n} 張發票等電子發票啟用後才會送出",
    "suspended": "電子發票已暫停，有 {n} 張發票暫停送出",
    "paused": "已關閉出貨時自動開立，有 {n} 張發票等您確認送出",
}
HELD_NEXT = {
    "not_live": "完成『電子發票設定』並啟用後，在累積待送清單確認送出",
    "suspended": "恢復電子發票後，系統會把暫停的發票排入送出",
    "paused": "在累積待送清單勾選要送出的發票",
}
DRAFT_TITLE = "通路彙總發票草稿 {total:,} 元等待確認"
DRAFT_NEXT = "確認買方統編後按『確認開立』"
DRAFT_NEXT_REFRESH = "撥款資料已經更新，請先按『依最新撥款資料更新』再確認開立"
REMINDER_NEXT = "開完後在『外部發票』登錄號碼"
RETURN_WAITING = "銷貨退回 {doc_no} 在等原發票開出，開出後系統會自動作廢或折讓"
RETURN_WAITING_NEXT = "先處理原發票；原發票開出後不必再做什麼"
RETURN_STUCK = "銷貨退回 {doc_no} 的原發票已開立，但系統沒有建立作廢或折讓"
RETURN_STUCK_NEXT = "請在原發票按『折讓』手動開立，或聯絡系統管理員"
PLATFORM_VOIDED = "通路彙總發票 {number} 已作廢，這個月還沒有開給平台的有效發票"
PLATFORM_VOIDED_NEXT = (
    "按『重建彙總發票草稿』依目前的撥款資料重建草稿後確認開立，並請記帳士確認營業稅的差異說明"
)
SETTLEMENT_WITHDRAWN = (
    "撥款資料已經更新，但這個月的通路彙總發票草稿已撤回，系統無法套用新的撥款資料"
)
SETTLEMENT_NO_DRAFT = (
    "撥款資料已經更新，但這個月沒有彙總發票草稿，平台加值中心的開立提醒仍是舊的金額"
)
SETTLEMENT_NEXT = (
    "按『重建彙總發票草稿』依最新的撥款資料重建草稿與平台加值中心的開立提醒，並請記帳士確認差異"
)
STORE_SKIPPED = "門市銷售單 {doc_no} 的發票 {numbers} 有稅別合計是負數，系統沒有登錄"
STORE_SKIPPED_NEXT = "請記帳士確認這幾張發票要怎麼申報，需要時以『外部發票』單張登錄"
FILED_REGISTERED = "發票 {number} 在營業稅已申報之後才登錄，已申報的 401 沒有包含它"
FILED_WITHDRAWN = "發票 {number} 在營業稅已申報之後才撤回（門市銷售單作廢），已申報的 401 仍包含它"
FILED_CONFIRMED = "發票 {number} 在營業稅已申報之後才確認已開出，已申報的 401 沒有包含它"
FILED_ALLOWANCE = (
    "折讓單 {no}（發票 {number}）在營業稅已申報之後才確認已開出，已申報的 401 的退回及折讓沒有"
    "包含它"
)
FILED_ALLOWANCE_VOIDED = (
    "折讓單 {no}（發票 {number}）在營業稅已申報之後才作廢，已申報的 401 的退回及折讓仍包含它"
)
FILED_NEXT = "請記帳士重新開啟該期營業稅、重新準備並更正申報"
VOID_KIND_NAMES = {"void": "作廢", "cancel": "註銷重開"}
VOID_REJECTED_TITLE = "{kind}沒有完成：{message}"
VOID_REJECTED_NEXT = {
    "void": "確認加值中心的原因後可以再作廢一次；不能作廢的請改開全額折讓單",
    "cancel": "確認加值中心的原因後可以再註銷重開一次；不能作廢的請改開全額折讓單後另開新發票",
}
VOID_DEADLINE_NEXT = {
    "void": "請在發票明細按『折讓』改開全額折讓單",
    "cancel": "請在發票明細按『折讓』改開全額折讓單，再手動開立正確的發票",
}
VOID_STUCK_TITLE = "{kind}送出後沒有收到加值中心的確定結果，系統已經停止重試，發票停在{kind}中"
VOID_STUCK_TITLE_UNSENT = "{kind}一直送不出去，系統已經停止重試，發票停在{kind}中"
VOID_STUCK_NEXT = (
    "確認加值中心的連線與金鑰後按『重新送出作廢』，系統會先向加值中心查詢、確定沒有作廢才重送"
)
ALLOWANCE_VOID_STUCK = "作廢一直沒有確定結果，系統已經停止重試，折讓單停在作廢中"
# 項目上的動作 → 命令（`item_out` 依角色算 True／False）
ACTIONS = {
    "retry_issue": manual.RETRY_ACTION,
    "rebuild_draft": drafts.REBUILD_ACTION,
    "retry_void": voiding.RETRY_ACTION,
    "retry_allowance_void": alw.RETRY_VOID_ACTION,
}


@dataclass
class AttentionItem:
    code: str
    invoice_id: uuid.UUID | None
    allowance_id: uuid.UUID | None
    number: str | None
    source_doc_no: str | None
    title: str
    next_step: str
    deadline_at: datetime | None
    request_id: int | None = None
    actions: tuple[str, ...] = ()


def item_out(item: AttentionItem, may_run: Callable[[str], bool] | None = None) -> dict[str, Any]:
    data = asdict(item)
    for key in ("invoice_id", "allowance_id"):
        data[key] = str(data[key]) if data[key] is not None else None
    data["deadline_at"] = clock.iso(item.deadline_at) if item.deadline_at is not None else None
    data["actions"] = {key: may_run is not None and may_run(ACTIONS[key]) for key in item.actions}
    return data


def _cid(company_id: uuid.UUID | str) -> uuid.UUID:
    return company_id if isinstance(company_id, uuid.UUID) else uuid.UUID(str(company_id))


# --- 發票異常 -------------------------------------------------------------------------------


def _deadline_item(
    inv: EinvoiceRow, deadline: datetime | None, now: datetime, unissued: bool, **ref: Any
) -> AttentionItem | None:
    if deadline is None:
        return None
    if now > deadline:
        code = "store_overdue"
        title, step = (
            (OVERDUE_TITLE_UNISSUED, OVERDUE_NEXT_UNISSUED)
            if unissued
            else (OVERDUE_TITLE, OVERDUE_NEXT)
        )
    elif deadline - now < NEAR:
        code = "deadline_near"
        title, step = (
            (NEAR_TITLE_UNISSUED, NEAR_NEXT_UNISSUED)
            if unissued
            else (NEAR_TITLE_ISSUED, NEAR_NEXT_ISSUED)
        )
    else:
        return None
    prefix = ref.pop("prefix", "")
    return AttentionItem(
        code,
        inv.id,
        ref.get("allowance_id"),
        inv.number,
        inv.source_doc_no,
        prefix + title,
        step,
        deadline,
    )


def _dead_issue_jobs(db: Session, company_id: uuid.UUID, invs: list[EinvoiceRow]) -> set[str]:
    """`issuing` + `needs_query` 的發票中，送出工作已停止重試（dead 或不存在）的 id。"""
    keys = {f"{issuing.ISSUE_KIND}:{inv.id}:{inv.send_generation}": str(inv.id) for inv in invs}
    return {keys[key] for key in issuing.stalled_jobs(db, company_id, keys)}


def _invoice_anomalies(db: Session, company_id: uuid.UUID, now: datetime) -> list[AttentionItem]:
    e = EinvoiceRow
    invs = list(
        db.execute(
            select(EinvoiceRow)
            .where(
                e.company_id == company_id,
                e.origin == "system",
                e.status.in_(_DEADLINE_STATUSES),  # type: ignore[attr-defined]
                or_(
                    e.status == "rejected",
                    e.needs_query.is_(True),  # type: ignore[attr-defined]
                    and_(
                        e.status.in_(_UNISSUED),  # type: ignore[attr-defined]
                        e.number.is_(None),  # type: ignore[union-attr]
                        e.last_error_code.is_not(None),  # type: ignore[union-attr]
                        e.held_reason.is_(None),  # type: ignore[union-attr]
                    ),
                    and_(
                        e.held_reason.is_(None),  # type: ignore[union-attr]
                        e.stored_at.is_(None),  # type: ignore[union-attr]
                        e.store_deadline_at < now + NEAR,  # type: ignore[operator]
                    ),
                ),
            )
            .order_by(EinvoiceRow.created_at, EinvoiceRow.id)  # type: ignore[arg-type]
        ).scalars()
    )
    stuck = _dead_issue_jobs(
        db, company_id, [i for i in invs if i.status == "issuing" and i.needs_query]
    )
    out: list[AttentionItem] = []
    for inv in invs:
        message = inv.last_error_message or ""
        base = (inv.id, None, inv.number, inv.source_doc_no)
        if inv.status == "rejected":
            if inv.last_error_code == "duplicate_number":
                out.append(AttentionItem("duplicate_number", *base, message, NEXT_DUPLICATE, None))
            else:
                deadline = inv.store_deadline_at
                out.append(AttentionItem("rejected", *base, message, NEXT_REJECTED, deadline))
        unissued = inv.number is None
        if (
            inv.status in _UNISSUED
            and unissued
            and inv.last_error_code is not None
            and inv.held_reason is None
        ):
            template = SEND_FAILED_TITLE if inv.attempts > 1 else SEND_FAILED_FIRST
            title = template.format(n=inv.attempts, message=message or "加值中心沒有回應")
            # 只有真的能按『重試』時才這樣寫；正在查詢上一次結果的說明會先查詢
            if manual.may_retry(inv):
                step, actions = SEND_FAILED_NEXT, ("retry_issue",)
            else:
                step, actions = SEND_FAILED_NEXT_QUERY, ()
            out.append(AttentionItem("send_failed", *base, title, step, None, actions=actions))
        if str(inv.id) in stuck:
            out.append(AttentionItem("needs_manual_check", *base, MANUAL_TITLE, MANUAL_NEXT, None))
        if inv.held_reason is None and inv.stored_at is None:
            item = _deadline_item(inv, inv.store_deadline_at, now, unissued)
            if item is not None:
                out.append(item)
    return out


def _void_anomalies(db: Session, company_id: uuid.UUID) -> list[AttentionItem]:
    """發票的作廢或註銷沒有完成（SP4 最終審查 I-1）：
    - `void_rejected`：使用者的作廢或註銷被加值中心退回（或送出前已過作廢期限），發票回到已開立。
      只列這張發票最新的一筆作廢紀錄；之後又作廢、註銷或開了折讓（發票不再是已開立、或有更新的
      紀錄與有效的折讓）就不再列。退回觸發的作廢被退件時已改開全額折讓（紀錄是 `withdrawn`），
      不在這裡。
    - `void_stuck`：還沒有結果（`queued|issuing`）而送出工作已停止重試（`dead`），發票停在
      作廢中或註銷中；動作 `retry_void`（`voiding.retry`）。"""
    v, e = EinvoiceVoidRow, EinvoiceRow
    rows = db.execute(
        text(
            "SELECT v.id FROM einvoice_void v JOIN einvoice e ON e.id = v.invoice_id"
            " WHERE v.company_id = :c AND ("
            "   v.status IN ('queued', 'issuing')"
            "   OR (v.status = 'rejected' AND e.status IN ('issued', 'stored')"
            "     AND NOT EXISTS (SELECT 1 FROM einvoice_void n WHERE n.invoice_id = v.invoice_id"
            "       AND n.id <> v.id AND n.created_at >= v.created_at)"
            "     AND NOT EXISTS (SELECT 1 FROM einvoice_allowance a"
            "       WHERE a.invoice_id = v.invoice_id AND a.created_at >= v.updated_at"
            "       AND a.status NOT IN ('voided', 'withdrawn')"
            "       AND (a.status <> 'rejected' OR a.needs_query)))"
            " ) ORDER BY v.created_at, v.id"
        ),
        {"c": company_id},
    ).scalars()
    ids = [uuid.UUID(str(r)) for r in rows]
    if not ids:
        return []
    pairs = db.execute(
        select(EinvoiceVoidRow, EinvoiceRow)
        .join(EinvoiceRow, e.id == v.invoice_id)  # type: ignore[arg-type]
        .where(v.id.in_(ids))  # type: ignore[attr-defined]
        .order_by(v.created_at, v.id)  # type: ignore[arg-type]
    ).all()
    pending = [row for row, _inv in pairs if row.status in ("queued", "issuing")]
    stuck = issuing.stalled_jobs(db, company_id, [voiding.dedup_key(r) for r in pending])
    out: list[AttentionItem] = []
    for row, inv in pairs:
        kind = VOID_KIND_NAMES.get(row.kind, row.kind)
        base = (inv.id, None, inv.number, inv.source_doc_no)
        if row.status == "rejected":
            message = row.last_error_message or "加值中心退回"
            title = VOID_REJECTED_TITLE.format(kind=kind, message=message)
            nexts = (
                VOID_DEADLINE_NEXT
                if row.last_error_code == voiding.DEADLINE_PASSED
                else VOID_REJECTED_NEXT
            )
            out.append(AttentionItem("void_rejected", *base, title, nexts[row.kind], None))
        elif voiding.dedup_key(row) in stuck:
            template = VOID_STUCK_TITLE if row.needs_query else VOID_STUCK_TITLE_UNSENT
            out.append(
                AttentionItem(
                    "void_stuck",
                    *base,
                    template.format(kind=kind),
                    VOID_STUCK_NEXT,
                    None,
                    actions=("retry_void",),
                )
            )
    return out


def _allowance_anomalies(db: Session, company_id: uuid.UUID, now: datetime) -> list[AttentionItem]:
    a = EinvoiceAllowanceRow
    rows = db.execute(
        select(EinvoiceAllowanceRow, EinvoiceRow)
        .join(EinvoiceRow, EinvoiceRow.id == EinvoiceAllowanceRow.invoice_id)  # type: ignore[arg-type]
        .where(
            a.company_id == company_id,
            or_(
                and_(
                    a.status == "rejected",
                    a.last_error_code.is_distinct_from(alw.NOT_ISSUED),  # type: ignore[union-attr]
                ),
                and_(
                    a.status.in_(_ALLOWANCE_DEADLINE),  # type: ignore[attr-defined]
                    a.stored_at.is_(None),  # type: ignore[union-attr]
                    a.store_deadline_at < now + NEAR,  # type: ignore[operator]
                ),
                and_(
                    a.status.in_(alw.ISSUED_STATUSES),  # type: ignore[attr-defined]
                    a.last_error_code == alw.VOID_UNCONFIRMED,
                ),
                a.status == "void_pending",
            ),
        )
        .order_by(EinvoiceAllowanceRow.created_at, EinvoiceAllowanceRow.id)  # type: ignore[arg-type]
    ).all()
    voiding_rows = [row for row, _inv in rows if row.status == "void_pending"]
    void_stuck = issuing.stalled_jobs(db, company_id, [alw.void_dedup_key(r) for r in voiding_rows])
    out: list[AttentionItem] = []
    for row, inv in rows:
        prefix = ALLOWANCE_PREFIX.format(no=row.allowance_number)
        ref = (inv.id, row.id, inv.number, inv.source_doc_no)
        message = prefix + (row.last_error_message or "")
        if alw.unconfirmed(row):
            out.append(
                AttentionItem("allowance_unconfirmed", *ref, message, UNCONFIRMED_NEXT, None)
            )
        elif alw.void_unconfirmed(row):
            out.append(
                AttentionItem(
                    "allowance_void_unconfirmed", *ref, message, VOID_UNCONFIRMED_NEXT, None
                )
            )
        elif row.status == "rejected" and row.last_error_code != alw.NOT_ISSUED:
            out.append(AttentionItem("rejected", *ref, message, ALLOWANCE_REJECTED_NEXT, None))
        elif row.status == "void_pending" and alw.void_dedup_key(row) in void_stuck:
            out.append(
                AttentionItem(
                    "allowance_void_stuck",
                    *ref,
                    prefix + ALLOWANCE_VOID_STUCK,
                    VOID_STUCK_NEXT,
                    None,
                    actions=("retry_allowance_void",),
                )
            )
        if row.status in _ALLOWANCE_DEADLINE and row.stored_at is None:
            item = _deadline_item(
                inv,
                row.store_deadline_at,
                now,
                row.status != "issued",
                allowance_id=row.id,
                prefix=prefix,
            )
            if item is not None:
                out.append(item)
    return out


def anomalies(db: Session, company_id: uuid.UUID | str, now: datetime) -> list[AttentionItem]:
    cid = _cid(company_id)
    return [
        *_invoice_anomalies(db, cid, now),
        *_void_anomalies(db, cid),
        *_allowance_anomalies(db, cid, now),
    ]


def distinct_count(found: Iterable[AttentionItem]) -> int:
    keys = {
        ("allowance", item.allowance_id)
        if item.allowance_id is not None
        else ("invoice", item.invoice_id)
        for item in found
        if item.code in ANOMALY_CODES
    }
    return len(keys)


def count(db: Session, company_id: uuid.UUID | str) -> int:
    """「發票異常」張數（不重複的發票與折讓；記帳士待辦與首頁卡片）。"""
    return distinct_count(anomalies(db, company_id, clock.utcnow()))


# --- 其他提醒 -------------------------------------------------------------------------------


def _reconcile_health(
    db: Session, company_id: uuid.UUID, latest: EinvoiceReconcileRunRow | None, now: datetime
) -> list[AttentionItem]:
    """比對工作失敗（dead）或比對結果太舊（T13 M-4）：只看啟用中的公司。"""
    from src.modules.einvoice.reconcile import RECONCILE_KIND

    setting = db.get(EinvoiceSettingRow, company_id)
    if setting is None or setting.status != "live":
        return []
    since = latest.created_at if latest is not None else None
    dead = db.execute(
        text(
            "SELECT 1 FROM bg_job WHERE company_id = :c AND kind = :k AND status = 'dead'"
            " AND (CAST(:since AS timestamptz) IS NULL OR finished_at > :since) LIMIT 1"
        ),
        {"c": company_id, "k": RECONCILE_KIND, "since": since},
    ).first()
    if dead is not None:
        return [
            AttentionItem(
                "reconcile_failed",
                None,
                None,
                None,
                None,
                RECONCILE_FAILED,
                RECONCILE_FAILED_NEXT,
                None,
            )
        ]
    if latest is not None and (taipei_date(now) - latest.run_on).days >= STALE_DAYS:
        return [
            AttentionItem(
                "reconcile_stale",
                None,
                None,
                None,
                None,
                RECONCILE_STALE.format(run_on=latest.run_on.isoformat()),
                RECONCILE_STALE_NEXT,
                None,
            )
        ]
    return []


def _reconcile(db: Session, company_id: uuid.UUID, now: datetime) -> list[AttentionItem]:
    latest = db.execute(
        select(EinvoiceReconcileRunRow)
        .where(EinvoiceReconcileRunRow.company_id == company_id)
        .order_by(EinvoiceReconcileRunRow.run_on.desc())  # type: ignore[attr-defined]
        .limit(1)
    ).scalar_one_or_none()
    out = _reconcile_health(db, company_id, latest, now)
    if latest is None or latest.ok:
        return out
    sentences = [str(s) for s in (latest.detail or {}).get("mismatches") or []]
    title = "；".join(sentences) or "最近一次每日發票比對不符"
    return [
        AttentionItem("reconcile_mismatch", None, None, None, None, title, RECONCILE_NEXT, None),
        *out,
    ]


def _track_low(db: Session, company_id: uuid.UUID, now: datetime) -> list[AttentionItem]:
    period = invoice_period(taipei_date(now))
    rows = list(
        db.execute(
            select(EinvoiceTrackRow)
            .where(
                EinvoiceTrackRow.company_id == company_id,
                EinvoiceTrackRow.period == period,
                EinvoiceTrackRow.provider_status.is_distinct_from(TRACK_ABSENT),  # type: ignore[union-attr]
            )
            .order_by(EinvoiceTrackRow.track, EinvoiceTrackRow.start_no)  # type: ignore[arg-type]
        ).scalars()
    )
    stat = tracks.period_stat(period, rows, 0, taipei_date(now))
    if not stat.low:
        return []
    return [
        AttentionItem(
            "track_low",
            None,
            None,
            None,
            None,
            TRACK_LOW.format(track=row.track, remaining=tracks.remaining_of(row)),
            TRACK_LOW_NEXT,
            None,
        )
        for row in rows
        if track_usable(row.provider_status)
    ]


def _held(db: Session, company_id: uuid.UUID) -> list[AttentionItem]:
    rows = db.execute(
        text(
            "SELECT held_reason, count(*) FROM einvoice WHERE company_id = :c"
            " AND status = 'queued' AND held_reason IS NOT NULL GROUP BY held_reason"
            " ORDER BY held_reason"
        ),
        {"c": company_id},
    ).all()
    return [
        AttentionItem(
            "held_not_live",
            None,
            None,
            None,
            None,
            HELD_TITLES[reason].format(n=int(n)),
            HELD_NEXT[reason],
            None,
        )
        for reason, n in rows
        if reason in HELD_TITLES
    ]


def _settlement_newer(db: Session, company_id: uuid.UUID, source_id: uuid.UUID | None) -> bool:
    from src.modules.erp.accounting.recon import channel_settlement

    if source_id is None:
        return False
    row = channel_settlement.get(db, company_id, source_id)
    return row is not None and channel_settlement.newer_statement(db, row) is not None


def _accounting(db: Session, company_id: uuid.UUID) -> bool:
    from src.platform.context import WorkspaceRow

    company = db.get(WorkspaceRow, company_id)
    return company is not None and "accounting" in (company.modules or [])


def _platform(db: Session, company_id: uuid.UUID) -> list[AttentionItem]:
    out: list[AttentionItem] = []
    accounting = _accounting(db, company_id)
    drafts_rows = db.execute(
        select(EinvoiceRow)
        .where(
            EinvoiceRow.company_id == company_id,
            EinvoiceRow.status == "draft",
            EinvoiceRow.request_kind == drafts.KIND,
        )
        .order_by(EinvoiceRow.created_at, EinvoiceRow.id)  # type: ignore[arg-type]
    ).scalars()
    for inv in drafts_rows:
        stale = accounting and _settlement_newer(db, company_id, inv.source_id)
        out.append(
            AttentionItem(
                "draft_waiting",
                inv.id,
                None,
                None,
                inv.source_doc_no,
                DRAFT_TITLE.format(total=inv.total_amount),
                DRAFT_NEXT_REFRESH if stale else DRAFT_NEXT,
                None,
            )
        )
    for reminder in drafts.reminders(db, company_id, "open"):
        out.append(
            AttentionItem(
                "platform_reminder",
                None,
                None,
                None,
                reminder.get("source_doc_no"),
                str(reminder["text"]),
                REMINDER_NEXT,
                None,
            )
        )
    # 通路彙總請求：已作廢沒有重開（T7 RM-3）、撥款資料更新卻套用不了（T7 M-2）
    # 已接手的請求，以及重建後全部由平台加值中心開立而標為完成（沒有號碼）的請求（RR-M2）
    requests = db.execute(
        text(
            "SELECT r.id, r.source_id, r.source_doc_no, r.status FROM evt_invoice_request r"
            " WHERE r.company_id = :c AND r.kind = 'platform_periodic'"
            " AND (r.status = 'accepted' OR (r.status = 'done' AND r.invoice_no IS NULL))"
            " ORDER BY r.id"
        ),
        {"c": company_id},
    ).all()
    for request_id, source_id, doc_no, request_status in requests:
        invs = list(
            db.execute(
                select(EinvoiceRow)
                .where(EinvoiceRow.company_id == company_id, EinvoiceRow.request_id == request_id)
                .order_by(EinvoiceRow.created_at, EinvoiceRow.id)  # type: ignore[arg-type]
            ).scalars()
        )
        live = [i for i in invs if i.status not in ("voided", "withdrawn", "cancelled")]
        voided = [i for i in invs if i.status == "voided"]
        if voided and not live and request_status == "accepted":
            last = voided[-1]
            out.append(
                AttentionItem(
                    "platform_voided",
                    last.id,
                    None,
                    last.number,
                    doc_no,
                    PLATFORM_VOIDED.format(number=last.number or ""),
                    PLATFORM_VOIDED_NEXT,
                    None,
                    request_id=int(request_id),
                    actions=("rebuild_draft",),
                )
            )
            continue
        if live or not accounting or not _settlement_newer(db, company_id, source_id):
            continue
        withdrawn = [i for i in invs if i.status == "withdrawn"]
        out.append(
            AttentionItem(
                "settlement_unapplied",
                withdrawn[-1].id if withdrawn else None,
                None,
                None,
                doc_no,
                SETTLEMENT_WITHDRAWN if withdrawn else SETTLEMENT_NO_DRAFT,
                SETTLEMENT_NEXT,
                None,
                request_id=int(request_id),
                actions=("rebuild_draft",),
            )
        )
    return out


_GONE = ("withdrawn", "cancelled")
_WAITING = ("draft", "queued", "issuing", "rejected", "cancel_pending", "void_pending")


def _latest(db: Session, company_id: uuid.UUID, request_id: int) -> EinvoiceRow | None:
    return db.execute(
        select(EinvoiceRow)
        .where(
            EinvoiceRow.company_id == company_id,
            EinvoiceRow.request_id == request_id,
            EinvoiceRow.status.not_in(_GONE),  # type: ignore[attr-defined]
        )
        .order_by(EinvoiceRow.created_at.desc(), EinvoiceRow.id.desc())  # type: ignore[attr-defined]
        .limit(1)
    ).scalar_one_or_none()


def _returns(db: Session, company_id: uuid.UUID) -> list[AttentionItem]:
    """還是 accepted、沒有任何有效作廢或折讓紀錄的退回（調整請求；被退件的作廢不算有效，與
    `adjustments.has_records` 相同）。"""
    from src.modules.erp.invoice_requests import InvoiceRequestRow

    rows = db.execute(
        text(
            "SELECT r.id FROM evt_invoice_request r"
            " WHERE r.company_id = :c AND r.kind = 'adjustment' AND r.status = 'accepted'"
            " AND NOT EXISTS (SELECT 1 FROM einvoice_void v WHERE v.company_id = r.company_id"
            "   AND v.request_id = r.id AND v.status NOT IN ('withdrawn', 'rejected'))"
            " AND NOT EXISTS (SELECT 1 FROM einvoice_allowance a WHERE a.company_id = r.company_id"
            "   AND a.request_id = r.id AND a.status <> 'withdrawn')"
            " ORDER BY r.id"
        ),
        {"c": company_id},
    ).scalars()
    out: list[AttentionItem] = []
    for request_id in rows:
        request = db.get(InvoiceRequestRow, int(request_id))
        if request is None or request.original_request_id is None:
            continue
        original = db.get(InvoiceRequestRow, request.original_request_id)
        if original is None:
            continue
        sale = _latest(db, company_id, original.id)
        relevant: list[EinvoiceRow | None] = []
        if sale is not None or not api.covered(original):
            relevant.append(sale)
        for dep in request.content.get("deposit_applied") or []:
            if int(dep["net"]) + int(dep["tax"]) > 0:
                relevant.append(_latest(db, company_id, int(dep["request_id"])))
        waiting = [
            inv for inv in relevant if inv is None or inv.number is None or inv.status in _WAITING
        ]
        shown = waiting[0] if waiting else sale
        doc_no = request.source_doc_no
        if waiting:
            code, title, step = "return_waiting", RETURN_WAITING, RETURN_WAITING_NEXT
        else:
            code, title, step = "return_stuck", RETURN_STUCK, RETURN_STUCK_NEXT
        out.append(
            AttentionItem(
                code,
                shown.id if shown is not None else None,
                None,
                shown.number if shown is not None else None,
                doc_no,
                title.format(doc_no=doc_no),
                step,
                None,
            )
        )
    return out


def _store_skipped(db: Session, company_id: uuid.UUID) -> list[AttentionItem]:
    rows = db.execute(
        text(
            "SELECT doc_no, skipped_invoice_reasons FROM rtl_store_sale"
            " WHERE workspace_id = :c AND status = 'posted'"
            " AND skipped_invoice_reasons <> '{}'::jsonb ORDER BY doc_date, doc_no"
        ),
        {"c": company_id},
    ).all()
    out: list[AttentionItem] = []
    for doc_no, reasons in rows:
        numbers = sorted(no for no, reason in (reasons or {}).items() if reason == NEGATIVE_SUM)
        if numbers:
            out.append(
                AttentionItem(
                    "store_skipped",
                    None,
                    None,
                    None,
                    doc_no,
                    STORE_SKIPPED.format(doc_no=doc_no, numbers="、".join(numbers)),
                    STORE_SKIPPED_NEXT,
                    None,
                )
            )
    return out


def _filed_changes(db: Session, company_id: uuid.UUID) -> list[AttentionItem]:
    """已申報的營業稅期在申報之後才登錄或撤回的外部發票（T10 c6、M-4），以及申報之後才記下
    開立結果的系統發票與折讓（T13 c3）。"""
    if not _accounting(db, company_id):
        return []
    from src.modules.einvoice import adjust
    from src.modules.erp.accounting.vat import periods as vat_periods

    filed = {
        period: filed_at
        for period, filed_at in db.execute(
            text(
                "SELECT period, filed_at FROM acc_vat_period"
                " WHERE company_id = :c AND status = 'filed'"
            ),
            {"c": company_id},
        ).all()
    }
    if not filed:
        return []
    cycle = adjust.vat_cycle(db, company_id)
    since = min(filed.values())
    invs = db.execute(
        select(EinvoiceRow)
        .where(
            EinvoiceRow.company_id == company_id,
            EinvoiceRow.origin == "external",
            EinvoiceRow.issued_at.is_not(None),  # type: ignore[union-attr]
            (EinvoiceRow.created_at > since) | (EinvoiceRow.updated_at > since),  # type: ignore[operator]
        )
        .order_by(EinvoiceRow.issued_at, EinvoiceRow.number)  # type: ignore[arg-type]
    ).scalars()
    out: list[AttentionItem] = []
    for inv in invs:
        assert inv.issued_at is not None
        filed_at = filed.get(vat_periods.period_of(taipei_date(inv.issued_at), cycle))
        if filed_at is None:
            continue
        if inv.status == "withdrawn":
            # 申報前登錄、申報後才撤回的才影響已申報的 401
            if inv.updated_at <= filed_at or inv.created_at > filed_at:
                continue
            title = FILED_WITHDRAWN
        elif inv.created_at > filed_at:
            title = FILED_REGISTERED
        else:
            continue
        out.append(
            AttentionItem(
                "filed_period_changed",
                inv.id,
                None,
                inv.number,
                inv.source_doc_no,
                title.format(number=inv.number or ""),
                FILED_NEXT,
                None,
            )
        )
    out.extend(_filed_late_records(db, company_id))
    return out


_LATE_INVOICES = text(
    "SELECT id, number, source_doc_no FROM einvoice WHERE company_id = :c AND origin = 'system'"
    " AND issued_at >= :start AND issued_at < :end AND recorded_at > :filed"
    " AND status <> 'withdrawn' ORDER BY issued_at, number"
)
_LATE_ALLOWANCES = text(
    "SELECT a.id, a.allowance_number, e.id AS invoice_id, e.number, e.source_doc_no"
    " FROM einvoice_allowance a JOIN einvoice e ON e.id = a.invoice_id"
    " WHERE a.company_id = :c AND a.issued_at >= :start AND a.issued_at < :end"
    " AND a.recorded_at > :filed AND a.status IN ('issued', 'stored')"
    " ORDER BY a.issued_at, a.allowance_number"
)
# 申報前已記下開立結果（已計入申報）、申報之後才作廢的折讓（SP4 最終審查 I-2）：作廢的折讓不再
# 計入 401，作廢後不會再更新，`updated_at` 就是記下作廢的時間
_VOIDED_ALLOWANCES = text(
    "SELECT a.id, a.allowance_number, e.id AS invoice_id, e.number, e.source_doc_no"
    " FROM einvoice_allowance a JOIN einvoice e ON e.id = a.invoice_id"
    " WHERE a.company_id = :c AND a.issued_at >= :start AND a.issued_at < :end"
    " AND a.status = 'voided' AND a.updated_at > :filed"
    " AND (a.recorded_at IS NULL OR a.recorded_at <= :filed)"
    " ORDER BY a.issued_at, a.allowance_number"
)


def _filed_late_records(db: Session, company_id: uuid.UUID) -> list[AttentionItem]:
    """申報之後才記下開立結果、開立時間落在已申報期別的系統發票與折讓（T13 c3）。每個已申報期
    各查一次：開立時間在期內（`einvoice_issued_at_idx`、`einvoice_allowance_issued_at_idx`）而且
    `recorded_at` 晚於該期的申報時間，條件都在 SQL 裡（T13 RR-I2）。期別的起訖依該期申報時的
    週期（`acc_vat_period.cycle`）。"""
    from src.modules.erp.accounting.vat import periods as vat_periods

    filed = db.execute(
        text(
            "SELECT period, cycle, filed_at FROM acc_vat_period"
            " WHERE company_id = :c AND status = 'filed' ORDER BY period"
        ),
        {"c": company_id},
    ).all()
    out: list[AttentionItem] = []
    for period, cycle, filed_at in filed:
        first, last = vat_periods.bounds(period, cycle)
        params = {
            "c": company_id,
            "start": datetime.combine(first, time(), tzinfo=TAIPEI),
            "end": datetime.combine(last + timedelta(days=1), time(), tzinfo=TAIPEI),
            "filed": filed_at,
        }
        for row in db.execute(_LATE_INVOICES, params).all():
            out.append(
                AttentionItem(
                    "filed_period_changed",
                    row.id,
                    None,
                    row.number,
                    row.source_doc_no,
                    FILED_CONFIRMED.format(number=row.number or ""),
                    FILED_NEXT,
                    None,
                )
            )
        for query, template in (
            (_LATE_ALLOWANCES, FILED_ALLOWANCE),
            (_VOIDED_ALLOWANCES, FILED_ALLOWANCE_VOIDED),
        ):
            for row in db.execute(query, params).all():
                out.append(
                    AttentionItem(
                        "filed_period_changed",
                        row.invoice_id,
                        row.id,
                        row.number,
                        row.source_doc_no,
                        template.format(no=row.allowance_number, number=row.number or ""),
                        FILED_NEXT,
                        None,
                    )
                )
    return out


def items(db: Session, company_id: uuid.UUID | str, now: datetime) -> list[AttentionItem]:
    cid = _cid(company_id)
    return [
        *anomalies(db, cid, now),
        *_reconcile(db, cid, now),
        *_track_low(db, cid, now),
        *_returns(db, cid),
        *_platform(db, cid),
        *_store_skipped(db, cid),
        *_filed_changes(db, cid),
        *_held(db, cid),
    ]


# --- 首頁卡片 -------------------------------------------------------------------------------


def held_count(db: Session, company_id: uuid.UUID) -> int:
    """累積待送：暫停中的發票＋還在等處理器的發票請求。"""
    held = db.execute(
        text(
            "SELECT (SELECT count(*) FROM einvoice WHERE company_id = :c AND status = 'queued'"
            " AND held_reason IS NOT NULL)"
            " + (SELECT count(*) FROM evt_invoice_request WHERE company_id = :c"
            " AND status = 'pending' AND kind IN ('sale', 'deposit', 'platform_periodic'))"
        ),
        {"c": company_id},
    ).scalar_one()
    return int(held)


def summary(db: Session, company_id: uuid.UUID, now: datetime) -> dict[str, Any]:
    setting = db.get(EinvoiceSettingRow, company_id)
    status = setting.status if setting is not None else "not_configured"
    period = invoice_period(taipei_date(now))
    found = distinct_count(anomalies(db, company_id, now))
    label = STATUS_LABELS.get(status, status)
    if status == "live":
        headline = HEADLINE_ANOMALIES.format(n=found) if found else HEADLINE_OK
    else:
        headline = label
    return {
        "status": status,
        "status_label": label,
        "headline": headline,
        "attention_count": found,
        "held_count": held_count(db, company_id),
        "current_period": period,
        "current_period_label": period_label(period),
    }
