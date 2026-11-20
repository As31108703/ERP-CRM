"""條款版本與同意紀錄（細部設計 §5.6.7，只在雲端正式模式；自架版沒有這些路由與檢查）。

- **目前版本**：同一種文件中 `effective_at <= 現在` 的最新版本。沒有生效的文件時不要求同意
  （計畫裁定 25）。
- **註冊**：有生效的服務條款與隱私權政策時，`POST /api/v1/auth/register` 必須帶
  `accept: {terms: 版本, privacy: 版本}`，缺少或不是目前版本 409 `legal_acceptance_required`
  （`detail.documents` 列出要同意的文件與版本）。同意的版本、時間與 IP 跟著驗證信的連結存，
  **驗證 email 時**才替帳號寫同意紀錄（證明是信箱的主人；別人對未驗證的帳號重新註冊不會留下
  記在那個帳號名下的同意紀錄）。
- **建立公司**：有生效的個資委託處理條款時，`POST /api/v1/company` 必須帶 `accept_dpa: 版本`，
  老闆代表公司同意（`legal_acceptance.company_id`，同時記下代表同意的帳號）。
- **重新同意**：從沒同意過某種文件（例如條款發布前就註冊、公司建立在個資委託處理條款發布前），
  或重大變更（`material_change`）的版本生效後同意過的版本比它舊的帳號，在
  `GET /api/v1/auth/me` 的 `pending_legal` 看到 `{kind, label, version, summary}`；老闆另外看到
  自己公司待同意的個資委託處理條款（多 `company_id`、`company_name`）。以命令
  `legal.accept {kind, version, company_id?}`（帳號層級的路由，不經公司的命令管線）同意。
  **沒有同意的人照樣可以登入、查詢與匯出**：不鎖資料，只由畫面先顯示差異摘要。
- **發布**（平台管理後台，`platform_admin.legal_admin`）：版本依種類自動加 1，發布後不能修改
  （資料庫 trigger 拒絕；平台 API 改舊版 409 `legal_document_published`），只能發新版。

同意紀錄只記最少的資料：種類、版本、時間與來源 IP（`throttle.client_ip`，經信任的代理解析）。
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlmodel import Session, col, select

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem, ensure
from src.modules.legal.entity import (
    ACCOUNT_KINDS,
    COMPANY_KINDS,
    DPA,
    KIND_LABELS,
    KINDS,
    LegalAcceptanceRow,
    LegalDocumentRow,
)
from src.platform import permissions

MODULE = "legal"
ACCEPT = "legal.accept"
CONTENT_MAX = 200_000
SUMMARY_MAX = 2_000
# 發布時鎖住同一種文件（版本加 1 依序進行）
_PUBLISH_LOCK = 7315


def enabled(settings: Settings) -> bool:
    """條款只在雲端正式模式（自架版以授權檔附帶的文件處理，模擬模式沒有帳號）。"""
    return settings.app.mode == "production" and settings.app.deployment == "cloud"


def missing() -> Problem:
    return Problem(404, "legal_missing", "目前沒有這份文件")


def _label(kind: str) -> str:
    return KIND_LABELS.get(kind, kind)


def current(db: Session, kind: str, now: datetime) -> LegalDocumentRow | None:
    """目前生效的版本：`effective_at <= now` 的最新版本。"""
    return db.exec(
        select(LegalDocumentRow)
        .where(LegalDocumentRow.kind == kind, LegalDocumentRow.effective_at <= now)  # type: ignore[arg-type,operator]
        .order_by(col(LegalDocumentRow.version).desc())
        .limit(1)
    ).first()


SCOPE_ACCOUNT = "account"
SCOPE_COMPANY = "company"
# 同意這份文件時請求要帶的欄位：帳號的文件放在註冊的 `accept: {種類: 版本}`，
# 公司的文件是建立公司的 `accept_dpa: 版本`
FIELD_ACCOUNT = "accept"
FIELD_COMPANY = "accept_dpa"


def _scope(kind: str) -> str:
    return SCOPE_COMPANY if kind in COMPANY_KINDS else SCOPE_ACCOUNT


def _brief(doc: LegalDocumentRow) -> dict[str, Any]:
    """文件摘要。`scope` 說明在哪裡同意（`account`：註冊時帳號同意；`company`：建立公司時老闆代表
    公司同意），`request_field` 是同意時請求要帶的欄位（畫面照用，不另記哪份文件對應哪個欄位）。"""
    scope = _scope(doc.kind)
    return {
        "kind": doc.kind,
        "label": _label(doc.kind),
        "version": doc.version,
        "effective_at": clock.iso(doc.effective_at),
        "scope": scope,
        "request_field": FIELD_COMPANY if scope == SCOPE_COMPANY else FIELD_ACCOUNT,
    }


def public(db: Session, kind: str, now: datetime) -> dict[str, Any]:
    """`GET /api/v1/legal/{kind}`：目前生效的版本；種類不對或還沒有生效的版本時 404。"""
    doc = current(db, kind, now) if kind in KINDS else None
    if doc is None:
        raise missing()
    return {**_brief(doc), "content_md": doc.content_md}


def summary(db: Session, now: datetime) -> dict[str, Any]:
    """`GET /api/v1/legal`：每種文件目前生效的版本（沒有的不列），給註冊與建立公司的畫面。
    畫面依 `scope` 與 `request_field`（見 `_brief`）顯示勾選框與送出，
    不另外記哪些文件屬於哪個畫面。"""
    docs = [doc for kind in KINDS if (doc := current(db, kind, now)) is not None]
    return {"documents": [_brief(d) for d in docs]}


# --- 註冊與建立公司 ---------------------------------------------------------------------


def acceptance_required(docs: list[LegalDocumentRow]) -> Problem:
    names = "、".join(f"「{_label(d.kind)}」" for d in docs)
    return Problem(
        409,
        "legal_acceptance_required",
        f"請先閱讀並同意{names}目前的版本",
        detail={"documents": [_brief(d) for d in docs]},
    )


def _version(value: object) -> int | None:
    # bool 是 int 的子類別，不接受 true／false 當版本
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _required(db: Session, kinds: tuple[str, ...], now: datetime) -> list[LegalDocumentRow]:
    return [doc for kind in kinds if (doc := current(db, kind, now)) is not None]


def check_register(db: Session, accept: object, now: datetime) -> list[LegalDocumentRow]:
    """註冊時要同意的文件（目前生效的服務條款與隱私權政策）；`accept` 缺少或版本不是目前版本時
    409 `legal_acceptance_required`。沒有生效的文件時回空清單（不檢查）。"""
    docs = _required(db, ACCOUNT_KINDS, now)
    given = accept if isinstance(accept, dict) else {}
    if any(_version(given.get(d.kind)) != d.version for d in docs):
        raise acceptance_required(docs)
    return docs


def check_company(db: Session, accept_dpa: object, now: datetime) -> list[LegalDocumentRow]:
    """建立公司時要同意的個資委託處理條款；`accept_dpa` 不是目前版本時 409
    `legal_acceptance_required`。沒有生效的版本時回空清單。"""
    docs = _required(db, COMPANY_KINDS, now)
    if any(_version(accept_dpa) != d.version for d in docs):
        raise acceptance_required(docs)
    return docs


def record(
    db: Session,
    docs: list[LegalDocumentRow],
    now: datetime,
    ip: str | None,
    *,
    account_id: uuid.UUID | None,
    company_id: uuid.UUID | None = None,
) -> None:
    """寫同意紀錄（帳號的同意：`company_id` 為 None；公司的同意：同時記下代表同意的帳號）。"""
    for doc in docs:
        db.add(
            LegalAcceptanceRow(
                account_id=account_id,
                company_id=company_id,
                document_kind=doc.kind,
                version=doc.version,
                accepted_at=now,
                ip=ip,
            )
        )
    db.flush()


def pack(docs: list[LegalDocumentRow], now: datetime, ip: str | None) -> dict[str, Any] | None:
    """註冊時同意的版本、時間與 IP，跟著驗證信的連結存（`auth_token.legal_accept`）；沒有要同意的
    文件時 None。"""
    if not docs:
        return None
    return {"documents": [[d.kind, d.version] for d in docs], "at": clock.iso(now), "ip": ip}


def record_packed(db: Session, packed: object, account_id: uuid.UUID) -> None:
    """驗證 email 時替帳號寫註冊那次的同意紀錄（時間與 IP 是註冊時的）。"""
    if not isinstance(packed, dict):
        return
    at = clock.parse_instant(packed["at"])
    for kind, version in packed["documents"]:
        db.add(
            LegalAcceptanceRow(
                account_id=account_id,
                company_id=None,
                document_kind=kind,
                version=version,
                accepted_at=at,
                ip=packed.get("ip"),
            )
        )
    db.flush()


# --- 重新同意 ---------------------------------------------------------------------------

# 每種文件已生效的最新重大變更版本
_LATEST_MATERIAL = text(
    "SELECT DISTINCT ON (kind) kind, version, summary FROM legal_document "
    "WHERE material_change AND effective_at <= :now ORDER BY kind, version DESC"
)
_ACCOUNT_ACCEPTED = text(
    "SELECT document_kind, max(version) AS version FROM legal_acceptance "
    "WHERE account_id = :account AND company_id IS NULL GROUP BY document_kind"
)
# 帳號是 owner 的公司（有效成員、未封存）與公司同意過的個資委託處理條款最新版本
_OWNED_COMPANIES = text(
    "SELECT w.id, w.company_name, "
    "  (SELECT max(a.version) FROM legal_acceptance a "
    "   WHERE a.company_id = w.id AND a.document_kind = :dpa) AS version "
    "FROM membership m "
    "JOIN membership_role r ON r.company_id = m.company_id AND r.account_id = m.account_id "
    "JOIN workspace w ON w.id = m.company_id "
    "WHERE m.account_id = :account AND m.status = 'active' AND r.role = :owner "
    "  AND w.archived_at IS NULL AND w.tax_id IS NOT NULL "
    "ORDER BY w.company_name, w.id"
)


def _need(change: Any, mine: int | None) -> bool:
    """要不要（重新）同意：從沒同意過這種文件（不論目前版本是不是重大變更，例如條款發布前就
    註冊的帳號、發布前就建立的公司），或同意過的版本比最新的重大變更舊。"""
    return mine is None or (change is not None and mine < change.version)


def _summary(change: Any, mine: int | None, doc: LegalDocumentRow) -> str | None:
    # 有比同意過的版本新的重大變更時顯示那次的差異摘要；從沒同意過時顯示目前版本的摘要（可能沒有）
    if change is not None and (mine is None or mine < change.version):
        return change.summary
    return doc.summary


def pending(db: Session, account_id: uuid.UUID, now: datetime) -> list[dict[str, Any]]:
    """待同意的文件：有目前生效的版本，而且帳號（或老闆的公司）從沒同意過這種文件，或同意過的
    版本比已生效的最新重大變更舊（修正回合 1 m-1）。`version` 是目前生效的版本（要同意的版本），
    `summary` 是最新那次重大變更的差異摘要（從沒同意過而且沒有重大變更時是目前版本的摘要或
    null）。"""
    docs = {kind: doc for kind in KINDS if (doc := current(db, kind, now)) is not None}
    if not docs:
        return []
    material = {r.kind: r for r in db.execute(_LATEST_MATERIAL, {"now": now})}
    accepted = {
        r.document_kind: r.version for r in db.execute(_ACCOUNT_ACCEPTED, {"account": account_id})
    }
    out: list[dict[str, Any]] = []
    for kind in ACCOUNT_KINDS:
        doc = docs.get(kind)
        mine = accepted.get(kind)
        if doc is None or not _need(material.get(kind), mine):
            continue
        out.append({**_brief(doc), "summary": _summary(material.get(kind), mine, doc)})
    doc = docs.get(DPA)
    if doc is not None:
        change = material.get(DPA)
        rows = db.execute(
            _OWNED_COMPANIES, {"account": account_id, "dpa": DPA, "owner": permissions.OWNER}
        )
        for row in rows:
            if not _need(change, row.version):
                continue
            out.append(
                {
                    **_brief(doc),
                    "summary": _summary(change, row.version, doc),
                    "company_id": str(row.id),
                    "company_name": row.company_name,
                }
            )
    return out


def _only_keys(body: dict[str, Any], allowed: set[str], required: set[str]) -> None:
    ensure(set(body) <= allowed and required <= set(body), 422, "payload_invalid", "參數不符")


def _parse_company(value: object) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        raise permissions.company_missing() from None


_ALREADY = text(
    "SELECT 1 FROM legal_acceptance WHERE document_kind = :kind AND version = :version "
    "AND account_id = :account AND company_id IS NOT DISTINCT FROM :company LIMIT 1"
)


def accept(
    db: Session,
    account_id: uuid.UUID,
    body: dict[str, Any],
    now: datetime,
    ip: str | None,
    deployment: str,
) -> dict[str, Any]:
    """命令 `legal.accept {kind, version, company_id?}`：同意目前生效的版本（個資委託處理條款由
    老闆代表公司同意，要帶 `company_id`）。版本不是目前版本 409 `legal_acceptance_required`；
    不是那家公司的 owner 404 `company_missing`。同一個版本已同意過時不重複記。回傳更新後的
    `pending_legal`。"""
    _only_keys(body, {"kind", "version", "company_id"}, {"kind", "version"})
    kind = body["kind"]
    ensure(kind in KINDS, 422, "payload_invalid", "文件種類不正確")
    doc = current(db, kind, now)
    if doc is None:
        raise missing()
    if _version(body["version"]) != doc.version:
        raise acceptance_required([doc])
    company_id: uuid.UUID | None = None
    if kind in COMPANY_KINDS:
        ensure("company_id" in body, 422, "payload_invalid", "請指定代表同意的公司")
        company_id = _parse_company(body["company_id"])
        roles = permissions.member_roles(db, account_id, company_id, deployment=deployment)
        if permissions.OWNER not in roles:
            raise permissions.company_missing()
    else:
        ensure("company_id" not in body, 422, "payload_invalid", "參數不符")
    params = {"kind": kind, "version": doc.version, "account": account_id, "company": company_id}
    if db.execute(_ALREADY, params).first() is None:
        record(db, [doc], now, ip, account_id=account_id, company_id=company_id)
    return {"pending_legal": pending(db, account_id, now)}


# --- 平台管理後台 ------------------------------------------------------------------------


def _parse_time(value: object) -> datetime:
    if not isinstance(value, str):
        raise Problem(422, "payload_invalid", "生效時間請填含時區的日期時間")
    try:
        return clock.parse_instant(value)
    except Problem:
        raise Problem(422, "payload_invalid", "生效時間請填含時區的日期時間") from None


def publish(
    db: Session, operator_id: uuid.UUID, body: dict[str, Any], now: datetime
) -> LegalDocumentRow:
    """`POST /api/v1/platform/legal {kind, content_md, effective_at?, material_change?, summary?}`：
    發布新版本（版本自動加 1）。生效時間沒給時是現在；不能早於現在，也不能早於同一種文件最新
    版本的生效時間。重大變更要附差異摘要。"""
    _only_keys(
        body,
        {"kind", "content_md", "effective_at", "material_change", "summary"},
        {"kind", "content_md"},
    )
    kind = body["kind"]
    ensure(kind in KINDS, 422, "payload_invalid", "文件種類不正確")
    content = body["content_md"]
    ensure(
        isinstance(content, str) and 0 < len(content.strip()) and len(content) <= CONTENT_MAX,
        422,
        "payload_invalid",
        f"請填文件內容，{CONTENT_MAX} 字以內",
    )
    material = body.get("material_change", False)
    ensure(isinstance(material, bool), 422, "payload_invalid", "請選擇是否為重大變更")
    raw_summary = body.get("summary")
    ensure(
        raw_summary is None
        or (isinstance(raw_summary, str) and len(raw_summary.strip()) <= SUMMARY_MAX),
        422,
        "payload_invalid",
        f"差異摘要最多 {SUMMARY_MAX} 字",
    )
    text_summary = raw_summary.strip() if isinstance(raw_summary, str) else ""
    ensure(
        not material or text_summary != "",
        422,
        "summary_required",
        "重大變更要附差異摘要，讓使用者重新同意前先看到改了什麼",
    )
    effective_at = now if body.get("effective_at") is None else _parse_time(body["effective_at"])
    ensure(effective_at >= now, 422, "payload_invalid", "生效時間不能早於現在")
    db.execute(
        text("SELECT pg_advisory_xact_lock(:k, hashtext(:kind))"),
        {"k": _PUBLISH_LOCK, "kind": kind},
    )
    latest = db.exec(
        select(LegalDocumentRow)
        .where(LegalDocumentRow.kind == kind)
        .order_by(col(LegalDocumentRow.version).desc())
        .limit(1)
    ).first()
    if latest is not None:
        ensure(
            effective_at >= latest.effective_at,
            422,
            "payload_invalid",
            "生效時間不能早於上一個版本的生效時間",
        )
    row = LegalDocumentRow(
        kind=kind,
        version=(latest.version if latest is not None else 0) + 1,
        effective_at=effective_at,
        content_md=content,
        material_change=material,
        summary=text_summary or None,
        published_by=operator_id,
        published_at=now,
    )
    db.add(row)
    db.flush()
    return row


def _find(db: Session, kind: str, version: str) -> LegalDocumentRow | None:
    if kind not in KINDS or not version.isascii() or not version.isdigit() or len(version) > 9:
        return None
    return db.exec(
        select(LegalDocumentRow).where(
            LegalDocumentRow.kind == kind, LegalDocumentRow.version == int(version)
        )
    ).first()


def refuse_change(db: Session, kind: str, version: str) -> None:
    """改已發布的版本：一律 409 `legal_document_published`（沒有這個版本時 404）。"""
    if _find(db, kind, version) is None:
        raise missing()
    raise Problem(
        409,
        "legal_document_published",
        "已發布的條款不能修改，請發布新版本（重大變更會請使用者重新同意）",
    )


def admin_list(db: Session, now: datetime) -> dict[str, Any]:
    """平台後台的版本清單（不含內容）：每個版本的種類、版本、生效時間、是否重大變更、是否為目前
    版本與同意人數。"""
    counts = {
        (r.document_kind, r.version): int(r.n)
        for r in db.execute(
            text(
                "SELECT document_kind, version, count(*) AS n FROM legal_acceptance "
                "GROUP BY document_kind, version"
            )
        )
    }
    current_versions = {
        kind: doc.version for kind in KINDS if (doc := current(db, kind, now)) is not None
    }
    rows = db.exec(
        select(LegalDocumentRow).order_by(
            col(LegalDocumentRow.kind), col(LegalDocumentRow.version).desc()
        )
    ).all()
    return {
        "documents": [
            {
                **_brief(r),
                "material_change": r.material_change,
                "summary": r.summary,
                "published_at": clock.iso(r.published_at),
                "current": current_versions.get(r.kind) == r.version,
                "acceptances": counts.get((r.kind, r.version), 0),
            }
            for r in rows
        ],
        "kinds": [{"value": k, "label": _label(k)} for k in KINDS],
    }


def admin_get(db: Session, kind: str, version: str) -> dict[str, Any]:
    row = _find(db, kind, version)
    if row is None:
        raise missing()
    return {
        **_brief(row),
        "content_md": row.content_md,
        "material_change": row.material_change,
        "summary": row.summary,
        "published_at": clock.iso(row.published_at),
    }
