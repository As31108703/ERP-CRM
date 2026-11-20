"""當事人的個資請求（子專案 6 Task 20；模組 `privacy`，權限 `privacy:manage`：老闆、會計）。

- `privacy.request_create {kind, received_on, verification_note, key_kind, key_value}`（「建立個資
  請求」）：`due_on = received_on + 30 天`；查找鍵只存種類與 HMAC（`subject_hash`），不存原文。
- `privacy.request_close {status, result_note}`（「結案個資請求」）：`done` 或 `rejected`。
- `GET /api/v1/privacy/requests`：`[{id, kind, kind_label, received_on, due_on, days_left, status,
  status_label, result_note}]`，未結案的在前、依期限排序；`days_left` 以台北日期計算，逾期為負數。
- `GET /api/v1/privacy/lookup?key_kind=&key_value=`：`{hits, plan}`；`plan.erase` 是停止利用時
  立即覆寫的客戶關係資料，`plan.restrict` 是依法保留的帳務單據與清除日（`clear_after`）與畫面用的
  「依法保留至」（`retained_until`）。查找也寫稽核 `privacy.lookup`（只記鍵的種類與筆數，不記值）。
全部 `allowed_when_read_only=True`（唯讀的公司照樣要回應當事人）。
"""

import hashlib
import hmac
import re
from datetime import date, timedelta
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem, ensure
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


def subject_hash(settings: Settings, key: sources.SubjectKey) -> str:
    """查找鍵的 HMAC（以 `APP__SECRET_KEY` 衍生的金鑰；不能由雜湊反推手機或 Email）。"""
    secret = secretbox.derive_key(settings, _HASH_PURPOSE)
    message = f"{key.kind}:{key.value}".encode()
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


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
        subject_key_hash=subject_hash(ctx.settings, key),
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
    if key.kind != row.subject_key_kind or not hmac.compare_digest(
        subject_hash(ctx.settings, key), row.subject_key_hash
    ):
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


def plan(hits: list[sources.Hit], day: date) -> dict[str, Any]:
    """停止利用並遮蔽會怎麼處理每個命中。"""
    erase = [h.out() for h in hits if h.record_class == "crm"]
    restrict = []
    for hit in hits:
        if hit.record_class == "crm":
            continue
        when = retention.clear_after(hit.doc_date or day)
        restrict.append(
            {
                "hit": hit.out(),
                "clear_after": when.isoformat(),
                "retained_until": retention.retained_until(when).isoformat(),
            }
        )
    return {"erase": erase, "restrict": restrict}


def lookup(ctx: CommandContext, key_kind: str, key_value: str) -> dict[str, Any]:
    key = sources.parse_key(key_kind, key_value)
    hits = sources.find_subject(ctx.db, ctx.require_workspace().id, key)
    return {"hits": [h.out() for h in hits], "plan": plan(hits, today(ctx))}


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
