"""個資事故紀錄與通知工具（細部設計 §5.6.6，admin；流程見 `deploy/runbooks/privacy-incident.md`）。

這主要是**流程**，系統只提供工具：

- 事故紀錄（`incident`）：發現時間、知悉時間、發現方式、資料類別、估計筆數、處理措施、狀態
  （`open` 處理中／`notified` 已通知／`closed` 已結案）與時間線（`incident_event`，只能新增）。
  截止時間 `deadline_at = aware_at + 72 小時`，清單與明細回 `hours_left`（無條件進位的剩餘小時，
  逾時為負數；已結案的不計算）。
- 受影響公司（`incident_company`）：我們是受託者，通知各公司的 owner（委託機關），由公司決定並
  執行對當事人的通知；`notice-drafts` 產生每家公司一封的通知信草稿（由人確認後自行寄出）。
- 我們自己是蒐集者的資料（帳號 email 等）外洩時，`notify-accounts` 直接寄信給受影響的帳號
  （內容依個資法施行細則第 22 條：事故事實與已採取的因應措施）。
- `export`：事故紀錄的 JSON（填主管機關表單用），只有事故本身、受影響公司的名稱與統一編號、
  時間線，**沒有任何公司的業務資料**。

每個動作由路由寫一筆平台稽核（只有 id 與計數，不記事故內容與 email）；寫入同時在時間線記一筆。
"""

import math
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem, ensure
from src.platform import permissions

DEADLINE = timedelta(hours=72)
OPEN = "open"
NOTIFIED = "notified"
CLOSED = "closed"
STATUSES = (OPEN, NOTIFIED, CLOSED)
STATUS_LABELS = {OPEN: "處理中", NOTIFIED: "已通知", CLOSED: "已結案"}
TEXT_MAX = 5_000
NOTE_MAX = 2_000
CATEGORY_MAX = 100
CATEGORIES_MAX = 30
COMPANIES_MAX = 500
ACCOUNTS_MAX = 1_000
NOTICE_SUBJECT = "【星軌 ERP】個資事故通知"
_FIELDS = (
    "detected_at",
    "aware_at",
    "discovery",
    "data_categories",
    "estimated_records",
    "measures",
)


def missing() -> Problem:
    return Problem(404, "incident_missing", "找不到這筆事故紀錄")


def _invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


def _time(value: object, label: str) -> datetime:
    if not isinstance(value, str):
        raise _invalid(f"{label}請填含時區的日期時間")
    try:
        return clock.parse_instant(value)
    except Problem:
        raise _invalid(f"{label}請填含時區的日期時間") from None


def _text(value: object, label: str, limit: int, *, required: bool) -> str:
    ok = isinstance(value, str) and len(value) <= limit and (not required or value.strip() != "")
    if not ok:
        raise _invalid(f"請填{label}，{limit} 字以內" if required else f"{label}最多 {limit} 字")
    assert isinstance(value, str)
    return value.strip()


def _categories(value: object) -> list[str]:
    if (
        not isinstance(value, list)
        or len(value) > CATEGORIES_MAX
        or not all(isinstance(v, str) and 0 < len(v.strip()) <= CATEGORY_MAX for v in value)
    ):
        raise _invalid(f"資料類別請填 {CATEGORIES_MAX} 項以內，每項 {CATEGORY_MAX} 字以內")
    return list(dict.fromkeys(v.strip() for v in value))


def _records(value: object) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 2_000_000_000:
        raise _invalid("估計筆數請填 0 以上的整數")
    return value


def _parse(body: dict[str, Any], now: datetime, *, partial: bool) -> dict[str, Any]:
    out: dict[str, Any] = {}
    parsers = {
        "detected_at": lambda v: _time(v, "發現時間"),
        "aware_at": lambda v: _time(v, "知悉時間"),
        "discovery": lambda v: _text(v, "發現方式與事故經過", TEXT_MAX, required=True),
        "data_categories": _categories,
        "estimated_records": _records,
        "measures": lambda v: _text(v, "已採取的因應措施", TEXT_MAX, required=False),
    }
    for name in _FIELDS:
        if name in body:
            out[name] = parsers[name](body[name])
        elif not partial and name in ("detected_at", "aware_at", "discovery"):
            raise _invalid("請填發現時間、知悉時間與發現方式")
    for name in ("detected_at", "aware_at"):
        if name in out:
            ensure(
                out[name] <= now + timedelta(minutes=5), 422, "payload_invalid", "時間不能晚於現在"
            )
    return out


def _parse_id(raw: str) -> int:
    if not raw.isascii() or not raw.isdigit() or len(raw) > 18:
        raise missing()
    return int(raw)


_SELECT = (
    "SELECT id, detected_at, aware_at, discovery, data_categories, estimated_records, measures, "
    "status, created_by, created_at FROM incident"
)
LIST_LIMIT = 200


def _load(db: Session, raw_id: str, *, lock: bool = False) -> Any:
    sql = _SELECT + " WHERE id = :id" + (" FOR UPDATE" if lock else "")
    row = db.execute(text(sql), {"id": _parse_id(raw_id)}).first()
    if row is None:
        raise missing()
    return row


def _event(db: Session, incident_id: int, note: str, operator_id: uuid.UUID, now: datetime) -> None:
    db.execute(
        text('INSERT INTO incident_event (incident_id, at, note, "by") VALUES (:i, :at, :n, :b)'),
        {"i": incident_id, "at": now, "n": note, "b": operator_id},
    )


def hours_left(aware_at: datetime, now: datetime) -> int:
    """距離 72 小時截止還剩幾小時（無條件進位；逾時為負數）。"""
    return math.ceil((aware_at + DEADLINE - now) / timedelta(hours=1))


def deadline_text(aware_at: datetime, now: datetime) -> tuple[str, bool]:
    """72 小時期限的白話說明與是否已逾期：還剩 N 小時（無條件進位）；過了期限是「已逾期 N 小時」
    （逾期的整小時數，未滿 1 小時是「已逾期不到 1 小時」）。"""
    left = aware_at + DEADLINE - now
    if left > timedelta(0):
        return f"還剩 {hours_left(aware_at, now)} 小時", False
    over = int((-left) // timedelta(hours=1))
    return ("已逾期不到 1 小時" if over == 0 else f"已逾期 {over} 小時"), True


def _out(row: Any, now: datetime) -> dict[str, Any]:
    closed = row.status == CLOSED
    text, overdue = deadline_text(row.aware_at, now)
    return {
        "id": row.id,
        "detected_at": clock.iso(row.detected_at),
        "aware_at": clock.iso(row.aware_at),
        "deadline_at": clock.iso(row.aware_at + DEADLINE),
        "hours_left": hours_left(row.aware_at, now) if not closed else None,
        # 畫面照登的倒數文字與是否逾期（已結案不計算）
        "deadline_text": text if not closed else None,
        "overdue": overdue and not closed,
        "discovery": row.discovery,
        "data_categories": list(row.data_categories),
        "estimated_records": row.estimated_records,
        "measures": row.measures,
        "status": row.status,
        "status_label": STATUS_LABELS[row.status],
        "created_at": clock.iso(row.created_at),
    }


def _status_options() -> list[dict[str, str]]:
    return [{"value": s, "label": STATUS_LABELS[s]} for s in STATUSES]


def list_incidents(db: Session, now: datetime) -> dict[str, Any]:
    rows = db.execute(
        text(_SELECT + " ORDER BY created_at DESC, id DESC LIMIT :limit"), {"limit": LIST_LIMIT}
    )
    counts = {
        r.incident_id: int(r.n)
        for r in db.execute(
            text("SELECT incident_id, count(*) AS n FROM incident_company GROUP BY incident_id")
        )
    }
    items = [{**_out(r, now), "companies": counts.get(r.id, 0)} for r in rows]
    return {
        "items": items,
        "status_options": _status_options(),
    }


_COMPANIES = text(
    "SELECT w.id, w.company_name, w.tax_id FROM incident_company ic "
    "JOIN workspace w ON w.id = ic.company_id WHERE ic.incident_id = :i "
    "ORDER BY w.company_name, w.id"
)
_EVENTS = text(
    "SELECT e.at, e.note, o.display_name AS by_name FROM incident_event e "
    'LEFT JOIN platform_operator o ON o.id = e."by" WHERE e.incident_id = :i ORDER BY e.at, e.id'
)


def _companies(db: Session, incident_id: int) -> list[Any]:
    return list(db.execute(_COMPANIES, {"i": incident_id}))


def get_incident(db: Session, raw_id: str, now: datetime) -> dict[str, Any]:
    row = _load(db, raw_id)
    return {
        **_out(row, now),
        "companies": [
            {"id": str(c.id), "name": c.company_name, "tax_id": c.tax_id}
            for c in _companies(db, row.id)
        ],
        "events": [
            {"at": clock.iso(e.at), "note": e.note, "by": e.by_name}
            for e in db.execute(_EVENTS, {"i": row.id})
        ],  # 狀態的選項（畫面照登，不另記狀態名稱）
        "status_options": _status_options(),
    }


def create(db: Session, operator_id: uuid.UUID, body: dict[str, Any], now: datetime) -> int:
    """`POST /incidents {detected_at, aware_at, discovery, data_categories?, estimated_records?,
    measures?}`：建立事故紀錄（狀態 open），時間線記一筆。"""
    ensure(set(body) <= set(_FIELDS), 422, "payload_invalid", "參數不符")
    fields = _parse(body, now, partial=False)
    incident_id = db.execute(
        text(
            "INSERT INTO incident (detected_at, aware_at, discovery, data_categories, "
            "estimated_records, measures, status, created_by, created_at) VALUES "
            "(:detected_at, :aware_at, :discovery, CAST(:data_categories AS text[]), "
            ":estimated_records, "
            ":measures, 'open', :by, :now) RETURNING id"
        ),
        {
            "data_categories": [],
            "estimated_records": None,
            "measures": "",
            **fields,
            "by": operator_id,
            "now": now,
        },
    ).scalar_one()
    _event(db, incident_id, "建立事故紀錄", operator_id, now)
    return int(incident_id)


def update(
    db: Session, operator_id: uuid.UUID, raw_id: str, body: dict[str, Any], now: datetime
) -> dict[str, Any]:
    """`PATCH /incidents/{id}`：修改欄位或狀態，時間線記下改了哪些欄位（不記內容）。"""
    ensure(body and set(body) <= {*_FIELDS, "status"}, 422, "payload_invalid", "參數不符")
    row = _load(db, raw_id, lock=True)
    fields = _parse(body, now, partial=True)
    if "status" in body:
        ensure(body["status"] in STATUSES, 422, "payload_invalid", "狀態不正確")
        fields["status"] = body["status"]
    sets = ", ".join(
        f"{name} = CAST(:{name} AS text[])" if name == "data_categories" else f"{name} = :{name}"
        for name in fields
    )
    db.execute(text(f"UPDATE incident SET {sets} WHERE id = :id"), {**fields, "id": row.id})
    changed = sorted(fields)
    note = "更新：" + "、".join(changed)
    if "status" in fields and fields["status"] != row.status:
        note += f"（狀態：{STATUS_LABELS[row.status]} → {STATUS_LABELS[fields['status']]}）"
    _event(db, row.id, note, operator_id, now)
    return {"incident_id": row.id, "fields": changed}


def add_event(
    db: Session, operator_id: uuid.UUID, raw_id: str, body: dict[str, Any], now: datetime
) -> int:
    ensure(set(body) == {"note"}, 422, "payload_invalid", "請填處理經過")
    note = _text(body["note"], "處理經過", NOTE_MAX, required=True)
    row = _load(db, raw_id)
    _event(db, row.id, note, operator_id, now)
    return int(row.id)


def add_companies(
    db: Session, operator_id: uuid.UUID, raw_id: str, body: dict[str, Any], now: datetime
) -> dict[str, Any]:
    """`POST /incidents/{id}/companies {company_ids}`：加入受影響的公司（已加入的略過）。"""
    ensure(set(body) == {"company_ids"}, 422, "payload_invalid", "請選擇受影響的公司")
    raw = body["company_ids"]
    ensure(
        isinstance(raw, list) and 0 < len(raw) <= COMPANIES_MAX,
        422,
        "payload_invalid",
        f"請選擇 1 到 {COMPANIES_MAX} 家公司",
    )
    ids: list[uuid.UUID] = []
    for value in raw:
        try:
            ids.append(uuid.UUID(str(value)))
        except ValueError:
            raise Problem(404, "company_missing", "找不到這家公司") from None
    ids = list(dict.fromkeys(ids))
    found = db.execute(
        text("SELECT count(*) FROM workspace WHERE id = ANY(:ids) AND tax_id IS NOT NULL"),
        {"ids": ids},
    ).scalar_one()
    ensure(found == len(ids), 404, "company_missing", "找不到這家公司")
    row = _load(db, raw_id, lock=True)
    added = db.execute(
        text(
            "INSERT INTO incident_company (incident_id, company_id) "
            "SELECT :i, unnest(CAST(:ids AS uuid[])) ON CONFLICT DO NOTHING"
        ),
        {"i": row.id, "ids": ids},
    ).rowcount
    _event(db, row.id, f"加入受影響公司 {added} 家", operator_id, now)
    return {"incident_id": row.id, "added": int(added)}


def _taipei(value: datetime) -> str:
    # 通知信給臺灣的收件人看：一律以臺北時間顯示（不是 UTC 的 ISO 字串）
    return value.astimezone(clock.TAIPEI).strftime("%Y/%m/%d %H:%M") + "（臺北時間）"


def _facts(row: Any) -> str:
    categories = "、".join(row.data_categories) if row.data_categories else "（尚待確認）"
    records = (
        f"約 {row.estimated_records} 筆" if row.estimated_records is not None else "（尚待確認）"
    )
    measures = row.measures or "（處理中，後續會再通知）"
    return (
        f"一、事故事實\n發現時間：{_taipei(row.detected_at)}\n知悉時間：{_taipei(row.aware_at)}\n"
        f"經過：{row.discovery}\n\n二、涉及的資料類別：{categories}\n估計筆數：{records}\n\n"
        f"三、已採取的因應措施\n{measures}\n"
    )


def notice_drafts(db: Session, raw_id: str) -> dict[str, Any]:
    """`GET /incidents/{id}/notice-drafts`：每家受影響公司一封給 owner 的通知信草稿（由人確認後
    寄出）。我們是受託者，公司是委託機關：建議公司評估是否需要通知當事人。"""
    row = _load(db, raw_id)
    drafts = []
    for company in _companies(db, row.id):
        body = (
            "你好：\n\n"
            f"我們發生一起可能涉及「{company.company_name}」（統一編號 {company.tax_id}）"
            "委託我們處理之個人資料的事故，說明如下。\n\n"
            f"{_facts(row)}\n"
            "四、建議\n你們公司是這些個人資料的蒐集者（委託機關）。請評估是否需要通知當事人，"
            "以及是否需要通報主管機關；需要我們提供更多資料時，請直接回覆這封信。\n"
        )
        drafts.append(
            {
                "company_id": str(company.id),
                "company_name": company.company_name,
                "to": permissions.owner_emails(db, company.id),
                "subject": NOTICE_SUBJECT,
                "body": body,
            }
        )
    return {"incident_id": row.id, "drafts": drafts}


def notify_accounts(
    db: Session,
    operator_id: uuid.UUID,
    raw_id: str,
    body: dict[str, Any],
    now: datetime,
    mails: list[tuple[str, str, str]],
) -> dict[str, Any]:
    """`POST /incidents/{id}/notify-accounts {account_ids}`（reauth）：我們是蒐集者的資料外洩時，
    寄信給受影響的帳號（內容依個資法施行細則第 22 條：事故事實與已採取的因應措施）。提交後寄出；
    時間線記下寄出幾封（不記 email）。"""
    ensure(set(body) == {"account_ids"}, 422, "payload_invalid", "請選擇受影響的帳號")
    raw = body["account_ids"]
    ensure(
        isinstance(raw, list) and 0 < len(raw) <= ACCOUNTS_MAX,
        422,
        "payload_invalid",
        f"請選擇 1 到 {ACCOUNTS_MAX} 個帳號",
    )
    ids: list[uuid.UUID] = []
    for value in raw:
        try:
            ids.append(uuid.UUID(str(value)))
        except ValueError:
            raise Problem(404, "account_missing", "找不到這個帳號") from None
    ids = list(dict.fromkeys(ids))
    emails = list(
        db.execute(
            text("SELECT email FROM account WHERE id = ANY(:ids) ORDER BY email"), {"ids": ids}
        ).scalars()
    )
    ensure(len(emails) == len(ids), 404, "account_missing", "找不到這個帳號")
    row = _load(db, raw_id, lock=True)
    content = (
        "你好：\n\n我們發生一起可能涉及你在星軌 ERP 帳號資料的個資事故，"
        "依個人資料保護法通知你。\n\n"
        f"{_facts(row)}\n"
        "建議你留意可疑的來信與登入通知，並更改密碼、開啟兩步驟驗證。"
        "如有疑問，請直接回覆這封信與我們聯絡。\n"
    )
    for email in emails:
        mails.append((email, NOTICE_SUBJECT, content))
    _event(db, row.id, f"寄出事故通知給 {len(emails)} 個帳號", operator_id, now)
    return {"incident_id": row.id, "accounts": len(emails)}


def export(db: Session, raw_id: str, now: datetime) -> dict[str, Any]:
    """`GET /incidents/{id}/export`：填主管機關表單用的事故紀錄（沒有任何公司的業務資料）。"""
    detail = get_incident(db, raw_id, now)
    detail.pop("status_options")
    return {"incident": detail, "exported_at": clock.iso(now)}
