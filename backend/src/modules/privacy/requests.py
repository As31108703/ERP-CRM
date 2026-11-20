"""當事人的個資請求（子專案 6 Task 20；模組 `privacy`，權限 `privacy:manage`：老闆、會計）。

- `privacy.request_create {kind, received_on, verification_note, key_kind, key_value}`（「建立個資
  請求」）：`due_on = received_on + 30 天`；查找鍵只存種類與 HMAC（`subject_hash`），不存原文。
- `privacy.request_close {status, result_note}`（「結案個資請求」）：`done` 或 `rejected`。
- `GET /api/v1/privacy/requests`：`[{id, kind, kind_label, received_on, due_on, days_left, status,
  status_label, result_note}]`，未結案的在前、依期限排序；`days_left` 以台北日期計算，逾期為負數。
- `POST /api/v1/privacy/lookup {key_kind, key_value}`（讀取，不是命令，查找鍵放在 body，不進網址
  與存取日誌）：`{hits, plan}`；`plan.erase` 是停止利用時
  立即覆寫的客戶關係資料，`plan.restrict` 是依法保留的帳務單據與清除日（`clear_after`）與畫面用的
  「依法保留至」（`retained_until`）。查找也寫稽核 `privacy.lookup`（只記鍵的種類與筆數，不記值），
  每個帳號在每家公司每小時最多 `LOOKUP_LIMIT` 次（`auth.throttle.hit_window`，超過 429）。
全部 `allowed_when_read_only=True`（唯讀的公司照樣要回應當事人）。
"""

import hashlib
import hmac
import re
import uuid
from datetime import date, timedelta
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem, ensure
from src.modules.auth import throttle
from src.modules.privacy import retention, sources
from src.modules.privacy.entity import PrivacyRequestRow
from src.platform import audit, secretbox
from src.platform.context import CommandContext

PERMISSION = "privacy:manage"
CREATE = "privacy.request_create"
CLOSE = "privacy.request_close"
LOOKUP = "privacy.lookup"
TARGET = "privacy_request"
DUE_DAYS = 30
NOTE_MAX = 2000
LIST_MAX = 200
LOOKUP_LIMIT = 60
LOOKUP_WINDOW = timedelta(hours=1)
LOOKUP_SCOPE = "privacy_lookup"
LOOKUP_KEYS = frozenset({"key_kind", "key_value"})
KINDS: dict[str, str] = {
    "access": "查詢或請求閱覽、複製",
    "correction": "更正或補充",
    "stop_use": "停止蒐集、處理或利用",
    "erasure": "刪除",
}
STATUSES: dict[str, str] = {"open": "處理中", "done": "已完成", "rejected": "已拒絕"}
CLOSE_STATUSES = ("done", "rejected")
CREATE_KEYS = frozenset({"kind", "received_on", "verification_note", "key_kind", "key_value"})
CLOSE_KEYS = frozenset({"status", "result_note"})
_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)
_HASH_PURPOSE = b"erpcrm privacy subject"


def payload_invalid() -> Problem:
    return Problem(422, "payload_invalid", "參數不符")


def request_missing() -> Problem:
    return Problem(404, "privacy_request_missing", "找不到這筆個資請求")


def _hmac(secret: bytes, company_id: uuid.UUID, key: sources.SubjectKey) -> str:
    message = f"{company_id}:{key.kind}:{key.value}".encode()
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def subject_hash(settings: Settings, company_id: uuid.UUID, key: sources.SubjectKey) -> str:
    """查找鍵的 HMAC（以目前的 `APP__SECRET_KEY` 衍生的金鑰；不能由雜湊反推手機或 Email）。
    訊息含公司 id：同一個人在不同公司的請求雜湊不同，讀得到資料庫的人也不能跨公司串連。"""
    return _hmac(secretbox.derive_key(settings, _HASH_PURPOSE), company_id, key)


def _hash_matches(ctx: CommandContext, row: PrivacyRequestRow, key: sources.SubjectKey) -> bool:
    """比對請求的雜湊：先用目前的金鑰，再逐把試 `APP__SECRET_KEYS_PREVIOUS`。以舊金鑰比對成功時
    改存目前金鑰的雜湊（換過金鑰之後，未結案的請求照樣能匯出與停止利用）。"""
    if key.kind != row.subject_key_kind:
        return False
    current, *previous = secretbox.derive_keys(ctx.settings, _HASH_PURPOSE)
    if hmac.compare_digest(_hmac(current, row.company_id, key), row.subject_key_hash):
        return True
    for secret in previous:
        if hmac.compare_digest(_hmac(secret, row.company_id, key), row.subject_key_hash):
            row.subject_key_hash = _hmac(current, row.company_id, key)
            ctx.db.add(row)
            ctx.db.flush()
            return True
    return False


def today(ctx: CommandContext) -> date:
    return ctx.now.astimezone(clock.TAIPEI).date()


def _date(value: object) -> date:
    if not isinstance(value, str) or _DATE_RE.fullmatch(value) is None:
        raise Problem(422, "date_invalid", "收件日期格式不正確")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise Problem(422, "date_invalid", "收件日期格式不正確") from None


def _note(value: object, *, required: bool) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise Problem(422, "verification_note_required", "請寫下怎麼確認是當事人本人")
        return None
    if not isinstance(value, str) or len(value) > NOTE_MAX or "\x00" in value:
        raise Problem(422, "note_invalid", f"說明最多 {NOTE_MAX} 個字")
    return value.strip()


def create_request(ctx: CommandContext, body: dict[str, Any]) -> str:
    ensure(set(body) == CREATE_KEYS, 422, "payload_invalid", "參數不符")
    kind = body["kind"]
    if kind not in KINDS:
        raise Problem(422, "privacy_kind_invalid", "請求種類不正確")
    received = _date(body["received_on"])
    if received > today(ctx):
        raise Problem(422, "date_invalid", "收件日期不能晚於今天")
    note = _note(body["verification_note"], required=True)
    key = sources.parse_key(body["key_kind"], body["key_value"])
    row = PrivacyRequestRow(
        company_id=ctx.require_workspace().id,
        kind=kind,
        received_on=received,
        verification_note=note or "",
        due_on=received + timedelta(days=DUE_DAYS),
        subject_key_kind=key.kind,
        subject_key_hash=subject_hash(ctx.settings, ctx.require_workspace().id, key),
        created_by=ctx.account.id if ctx.account is not None else None,
        created_at=ctx.now,
    )
    ctx.db.add(row)
    ctx.db.flush()
    audit.note(ctx, target_kind=TARGET, target_id=str(row.id), changes={"kind": kind})
    return str(row.id)


def load_request(
    ctx: CommandContext, request_id: object, *, lock: bool = False
) -> PrivacyRequestRow:
    if isinstance(request_id, str) and request_id.isascii() and request_id.isdigit():
        request_id = int(request_id)
    if (
        not isinstance(request_id, int)
        or isinstance(request_id, bool)
        or not 0 < request_id < 2**63
    ):
        raise request_missing()
    row = ctx.db.get(PrivacyRequestRow, request_id, with_for_update=lock or None)
    if row is None or row.company_id != ctx.require_workspace().id:
        raise request_missing()
    return row


def require_open(row: PrivacyRequestRow) -> None:
    if row.status != "open":
        raise Problem(409, "privacy_request_closed", "這筆個資請求已經結案")


def subject_of(
    ctx: CommandContext, body: dict[str, Any]
) -> tuple[PrivacyRequestRow, sources.SubjectKey]:
    """`{request_id, key_kind, key_value}`：未結案的請求，而且查找鍵就是建立請求時的當事人
    （雜湊相同），否則 422 `privacy_key_mismatch`。"""
    ensure(set(body) == {"request_id", "key_kind", "key_value"}, 422, "payload_invalid", "參數不符")
    row = load_request(ctx, body["request_id"], lock=True)
    require_open(row)
    key = sources.parse_key(body["key_kind"], body["key_value"])
    if not _hash_matches(ctx, row, key):
        raise Problem(422, "privacy_key_mismatch", "查找鍵與這筆請求的當事人不同")
    return row, key


def close_request(ctx: CommandContext, request_id: str, body: dict[str, Any]) -> str:
    ensure(set(body) <= CLOSE_KEYS and "status" in body, 422, "payload_invalid", "參數不符")
    status = body["status"]
    if status not in CLOSE_STATUSES:
        raise Problem(422, "privacy_status_invalid", "結案狀態只能是已完成或已拒絕")
    row = load_request(ctx, request_id, lock=True)
    require_open(row)
    note = _note(body.get("result_note"), required=False)
    if note is not None:
        row.result_note = note
    row.status = status
    row.closed_at = ctx.now
    row.row_version += 1
    ctx.db.add(row)
    ctx.db.flush()
    audit.note(ctx, target_kind=TARGET, target_id=str(row.id), changes={"status": status})
    return str(row.id)


def request_out(row: PrivacyRequestRow, day: date) -> dict[str, Any]:
    return {
        "id": row.id,
        "kind": row.kind,
        "kind_label": KINDS.get(row.kind, row.kind),
        "received_on": row.received_on.isoformat(),
        "due_on": row.due_on.isoformat(),
        "days_left": (row.due_on - day).days if row.status == "open" else None,
        "status": row.status,
        "status_label": STATUSES.get(row.status, row.status),
        "result_note": row.result_note,
        "row_version": row.row_version,
    }


def list_requests(ctx: CommandContext) -> list[dict[str, Any]]:
    ids = ctx.db.execute(
        text(
            "SELECT id FROM privacy_request WHERE company_id = :c "
            "ORDER BY (status = 'open') DESC, due_on, id LIMIT :n"
        ),
        {"c": ctx.require_workspace().id, "n": LIST_MAX},
    ).scalars()
    day = today(ctx)
    out = []
    for request_id in ids:
        row = ctx.db.get(PrivacyRequestRow, request_id)
        assert row is not None
        out.append(request_out(row, day))
    return out


def plan_summary(erased: int, restrict: list[date]) -> str:
    """停止利用之前給老闆確認的一句話（畫面照登）：立即遮蔽幾筆、幾張單據依法保留到哪一天。"""
    if erased == 0 and not restrict:
        return "沒有找到這個人的資料"
    head = f"會立即遮蔽 {erased} 筆客戶關係資料"
    if not restrict:
        return f"{head}；沒有需要依法保留的帳務單據"
    return (
        f"{head}；{len(restrict)} 張帳務單據{retention.retained_label(max(restrict))}，"
        "期間只有老闆、會計、記帳士查帳時看得到，保存期滿自動清除"
    )


def plan(hits: list[sources.Hit], day: date) -> dict[str, Any]:
    """停止利用並遮蔽會怎麼處理每個命中；`summary` 與每張單據的 `retained_label` 是畫面照登的
    句子（「依法保留至 2036/12/31」，preflight R-31）。"""
    erase = [h.out() for h in hits if h.record_class == "crm"]
    restrict = []
    clears: list[date] = []
    for hit in hits:
        if hit.record_class == "crm":
            continue
        when = retention.clear_after(hit.doc_date or day)
        clears.append(when)
        restrict.append(
            {
                "hit": hit.out(),
                "clear_after": when.isoformat(),
                "retained_until": retention.retained_until(when).isoformat(),
                "retained_label": retention.retained_label(when),
            }
        )
    return {"erase": erase, "restrict": restrict, "summary": plan_summary(len(erase), clears)}


def lookup(ctx: CommandContext, body: dict[str, Any]) -> dict[str, Any]:
    ensure(set(body) == LOOKUP_KEYS, 422, "payload_invalid", "參數不符")
    key = sources.parse_key(body["key_kind"], body["key_value"])
    hits = sources.find_subject(ctx.db, ctx.require_workspace().id, key)
    return {"hits": [h.out() for h in hits], "plan": plan(hits, today(ctx))}


def throttle_lookup(engine: Any, ctx: CommandContext) -> None:
    """查找的次數上限（另開短交易提交計數；超過的那次不計數）。鍵是帳號與公司。"""
    assert ctx.account is not None
    with Session(engine) as db:
        try:
            throttle.hit_window(
                db,
                LOOKUP_SCOPE,
                f"{ctx.account.id}|{ctx.require_workspace().id}",
                clock.utcnow(),
                LOOKUP_WINDOW,
                LOOKUP_LIMIT,
            )
            db.commit()
        except BaseException:
            db.rollback()
            raise


def record_lookup(engine: Any, ctx: CommandContext, key_kind: str, hits: int, request: Any) -> None:
    """查找寫一筆公司稽核（讀取用的交易不能寫入，另開一個短交易）；不記鍵的值。"""
    with Session(engine) as db:
        audit.track(db, request)
        writer = CommandContext(
            db=db,
            session_row=None,
            workspace=ctx.workspace,
            now=clock.utcnow(),
            settings=ctx.settings,
            mode="production",
            account=ctx.account,
            firm_id=ctx.firm_id,
        )
        audit.record(writer, LOOKUP, TARGET, None, {"key_kind": key_kind, "hits": hits})
        db.commit()
