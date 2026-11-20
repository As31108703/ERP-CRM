"""平台管理後台的路由（前綴 `/api/v1/platform`，只在雲端正式模式掛上）。

每個路由先經過 `guard.platform_guard`（不符一律 404 `not_found`），再檢查營運人員的身分與角色
（`entity.CAPABILITIES`）。平台路由不屬於任何公司，不走命令管線：

- 讀取（`_read`）：一個交易內更新工作階段的最後存取時間、查詢，並寫一筆平台稽核紀錄；
- 支援授權（子專案 6 Task 12）：`GET /support/grants` 列出目前可以進入的授權；
  `POST /support/grants/{id}/enter` 產生一次性入口（不走 `_write`：權杖只能出現在回應，不能存進
  平台稽核的冪等結果），寫平台稽核 `support.entered`，失敗寫 `support.enter.failed`；
- 寫入（`_write`）：Origin → 工作階段 → 角色（不符 403 `platform_forbidden`，並寫一筆
  `platform.forbidden`）→ CSRF → 敏感操作的重新驗證（401 `platform_reauth_required`）→
  `Idempotency-Key`（必填；同一位營運人員 24 小時內同一把 key 回放原本的結果，內容不同 409
  `idempotency_conflict`；key、請求摘要與結果存在平台稽核紀錄的 `detail`）→ body → 業務邏輯 →
  平台稽核，全部在單一交易內提交。業務邏輯失敗時回滾，另外記一筆 `{動作}.failed`（只有錯誤碼）。
  信件在提交之後才寄出。
回應：讀取直接回資料；寫入回 `{"result": {...}, "replayed": bool}`（`result` 只有 id 與代碼，
畫面再重新讀取）。
"""

import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from sqlalchemy import text
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.core.canonical import digest
from src.core.problem import Problem, ensure
from src.modules.auth import service as auth_service
from src.modules.platform_admin import (
    auth,
    bills,
    companies,
    health,
    incidents,
    legal_admin,
    operators,
    plans,
    tax_id_claims,
)
from src.modules.platform_admin.entity import (
    BILLS_MANAGE,
    COMPANIES_MANAGE,
    COMPANIES_READ,
    HEALTH_READ,
    INCIDENTS_MANAGE,
    LEGAL_MANAGE,
    OPERATORS_MANAGE,
    PLANS_MANAGE,
    SUPPORT_VIEW,
    TAX_ID_CLAIMS_MANAGE,
    roles_for,
)
from src.modules.platform_admin.guard import check_platform_origin, platform_guard
from src.modules.support import identity as support_identity
from src.platform import platform_audit
from src.platform.pipeline import parse_body, raw_body, retry_on_lock_conflict

PREFIX = "/api/v1/platform"
router = APIRouter(prefix=PREFIX, dependencies=[Depends(platform_guard)])
Raw = Depends(raw_body)

FORBIDDEN = "platform.forbidden"
REPLAYED_HEADER = "Idempotent-Replayed"
# 與公司端相同的 Idempotency-Key 格式（`pipeline._KEY_RE`）
_KEY_RE = re.compile(r"[A-Za-z0-9_-]{8,100}", re.ASCII)
_LIMIT_RE = re.compile(r"[0-9]{1,4}", re.ASCII)
# 平台寫入冪等的交易鎖（與其他交易鎖不同號）
_IDEMPOTENCY_LOCK = 7314
_PRIOR = text(
    "SELECT detail FROM platform_audit_log "
    "WHERE operator_id = :op AND detail ? 'key' AND detail ->> 'key' = :key "
    "AND detail ? 'result' AND at > :since ORDER BY at DESC, id DESC LIMIT 1"
)
IDEMPOTENCY_TTL = timedelta(hours=24)


@dataclass
class Effect:
    """寫入的結果：回應的 `result`（只放 id 與代碼）、平台稽核的公司與 detail、提交後寄出的信。"""

    result: dict[str, Any]
    company_id: uuid.UUID | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    mails: list[tuple[str, str, str]] = field(default_factory=list)


Handler = Callable[[Session, auth.OperatorContext, dict[str, Any]], Effect]


def _settings(request: Request) -> Settings:
    return request.app.state.settings


def _check_role(db: Session, ctx: auth.OperatorContext, capability: str, action: str) -> None:
    """角色不符：記一筆 `platform.forbidden`（連同最後存取時間）後 403 `platform_forbidden`。"""
    if ctx.role in roles_for(capability):
        return
    platform_audit.record(
        db, action=FORBIDDEN, operator_id=ctx.operator_id, detail={"action": action}, at=ctx.now
    )
    db.commit()
    raise auth.forbidden()


def _read(
    request: Request,
    capability: str,
    action: str,
    fn: Callable[[Session, auth.OperatorContext], tuple[Any, dict[str, Any] | None]],
    *,
    company_id: uuid.UUID | None = None,
) -> Any:
    with retry_on_lock_conflict(), Session(request.app.state.engine, expire_on_commit=False) as db:
        try:
            now = clock.utcnow()
            ctx = auth.require_operator(request, db=db, now=now)
            _check_role(db, ctx, capability, action)
            out, detail = fn(db, ctx)
            platform_audit.record(
                db,
                action=action,
                operator_id=ctx.operator_id,
                company_id=company_id,
                detail=detail,
                at=now,
            )
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return out


def _write(
    request: Request,
    raw: bytes,
    background: BackgroundTasks,
    response: Response,
    *,
    capability: str,
    action: str,
    reauth: bool,
    handler: Handler,
) -> dict[str, Any]:
    settings = _settings(request)
    check_platform_origin(request, settings)
    with retry_on_lock_conflict(), Session(request.app.state.engine, expire_on_commit=False) as db:
        try:
            now = clock.utcnow()
            ctx = auth.require_operator(request, db=db, now=now)
            _check_role(db, ctx, capability, action)
            auth.check_csrf(request, ctx)
            if reauth:
                auth.require_reauth(ctx)
            key = request.headers.get("idempotency-key", "")
            ensure(_KEY_RE.fullmatch(key) is not None, 422, "key_required", "請提供操作識別")
            body = parse_body(raw)
            request_hash = digest({"path": request.url.path, "body": body})
            db.execute(
                text("SELECT pg_advisory_xact_lock(:k, hashtext(:v))"),
                {"k": _IDEMPOTENCY_LOCK, "v": f"{ctx.operator_id}|{key}"},
            )
            prior = db.execute(
                _PRIOR,
                {
                    "op": ctx.operator_id,
                    "key": key,
                    "since": now - IDEMPOTENCY_TTL,
                },
            ).scalar()
            if prior is not None:
                ensure(
                    prior.get("request_hash") == request_hash,
                    409,
                    "idempotency_conflict",
                    "相同識別不能使用不同參數",
                )
                # 重送也記一筆（不帶 result，之後的查詢仍然對到原本那筆）
                platform_audit.record(
                    db,
                    action=action,
                    operator_id=ctx.operator_id,
                    detail={"key": key, "replayed": True},
                    at=now,
                )
                db.commit()
                response.headers[REPLAYED_HEADER] = "true"
                return {"result": prior.get("result"), "replayed": True}
            try:
                effect = handler(db, ctx, body)
                db.flush()
            except Problem as exc:
                db.rollback()
                platform_audit.record(
                    db,
                    action=f"{action}.failed",
                    operator_id=ctx.operator_id,
                    detail={"code": exc.code, "key": key},
                    at=now,
                )
                db.commit()
                raise
            platform_audit.record(
                db,
                action=action,
                operator_id=ctx.operator_id,
                company_id=effect.company_id,
                detail={
                    **effect.detail,
                    "key": key,
                    "request_hash": request_hash,
                    "result": effect.result,
                },
                at=now,
            )
            db.commit()
        except BaseException:
            db.rollback()
            raise
    for to, subject, content in effect.mails:
        background.add_task(auth_service.deliver, settings, to, subject, content)
    return {"result": effect.result, "replayed": False}


def _maybe_uuid(raw: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None


def _limit(raw: str | None) -> int | None:
    if raw is None or raw == "":
        return None
    ensure(_LIMIT_RE.fullmatch(raw) is not None, 422, "payload_invalid", "每頁筆數需為整數")
    return int(raw)


# --- 登入與工作階段 ----------------------------------------------------------------------


@router.post("/auth/login")
def login(request: Request, response: Response, raw: bytes = Raw) -> dict[str, Any]:
    return auth.login(request, raw, response)


@router.post("/auth/reauth")
def reauth(request: Request, raw: bytes = Raw) -> dict[str, Any]:
    return auth.reauth(request, raw)


@router.post("/auth/logout")
def logout(request: Request, response: Response) -> dict[str, str]:
    return auth.logout(request, response)


@router.post("/auth/accept/setup")
def accept_setup(request: Request, raw: bytes = Raw) -> dict[str, str]:
    return auth.accept_setup(request, raw)


@router.post("/auth/accept")
def accept(request: Request, raw: bytes = Raw) -> dict[str, str]:
    return auth.accept(request, raw)


@router.get("/me")
def me(request: Request) -> dict[str, Any]:
    return auth.me(request)


# --- 公司 ------------------------------------------------------------------------------


@router.get("/companies")
def list_companies(
    request: Request,
    q: str | None = None,
    status: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> dict[str, Any]:
    def run(db: Session, _ctx: auth.OperatorContext) -> tuple[Any, dict[str, Any]]:
        out = companies.list_companies(db, q=q, status=status, cursor=cursor, limit=_limit(limit))
        # 搜尋字詞可能是公司名稱，不記內容
        detail = {"count": len(out["items"]), "query": bool(q), "status": status or None}
        return out, detail

    return _read(request, COMPANIES_READ, "companies.list", run)


@router.get("/companies/{company_id}")
def get_company(request: Request, company_id: str) -> dict[str, Any]:
    # id 在身分檢查之後才解析：沒有登入時一律 401，不先回 404
    def run(db: Session, _ctx: auth.OperatorContext) -> tuple[Any, None]:
        return companies.get_company(db, companies.parse_company_id(company_id)), None

    return _read(request, COMPANIES_READ, "companies.get", run, company_id=_maybe_uuid(company_id))


def _company_write(path: str, action: str, run: Callable[..., dict[str, Any]]) -> None:
    def endpoint(
        request: Request,
        response: Response,
        background: BackgroundTasks,
        company_id: str,
        raw: bytes = Raw,
    ) -> dict[str, Any]:
        def handler(db: Session, ctx: auth.OperatorContext, body: dict[str, Any]) -> Effect:
            target = companies.parse_company_id(company_id)
            detail = run(db, target, body, ctx)
            return Effect(result={"company_id": str(target)}, company_id=target, detail=detail)

        return _write(
            request,
            raw,
            background,
            response,
            capability=COMPANIES_MANAGE,
            action=action,
            reauth=True,
            handler=handler,
        )

    router.add_api_route(f"/companies/{{company_id}}/{path}", endpoint, methods=["POST"])


_company_write(
    "plan",
    "companies.plan",
    lambda db, target, body, ctx: companies.change_plan(db, target, body, ctx.operator_id, ctx.now),
)
_company_write(
    "extend-trial",
    "companies.extend_trial",
    lambda db, target, body, ctx: companies.extend_trial(db, target, body, ctx.now),
)
_company_write(
    "suspend",
    "companies.suspend",
    lambda db, target, body, ctx: companies.suspend(db, target, body, ctx.now),
)
_company_write(
    "unsuspend",
    "companies.unsuspend",
    lambda db, target, _body, ctx: companies.unsuspend(db, target, ctx.now),
)


# --- 帳單 ------------------------------------------------------------------------------


@router.get("/bills")
def list_bills(
    request: Request,
    company_id: str | None = None,
    status: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> dict[str, Any]:
    def run(db: Session, _ctx: auth.OperatorContext) -> tuple[Any, dict[str, Any]]:
        out = bills.list_bills(
            db, company_id=company_id, status=status, cursor=cursor, limit=_limit(limit)
        )
        return out, {"count": len(out["items"]), "status": status or None}

    return _read(request, BILLS_MANAGE, "bills.list", run)


@router.post("/bills/issue")
def issue_bill(
    request: Request, response: Response, background: BackgroundTasks, raw: bytes = Raw
) -> dict[str, Any]:
    def handler(db: Session, ctx: auth.OperatorContext, body: dict[str, Any]) -> Effect:
        company_id = bills.issue(db, body, ctx.operator_id)
        return Effect(result={"company_id": str(company_id)}, company_id=company_id)

    return _write(
        request,
        raw,
        background,
        response,
        capability=BILLS_MANAGE,
        action="bills.issue",
        reauth=False,
        handler=handler,
    )


@router.post("/bills/{bill_id}/mark-paid")
def mark_paid(
    request: Request,
    response: Response,
    background: BackgroundTasks,
    bill_id: str,
    raw: bytes = Raw,
) -> dict[str, Any]:
    def handler(db: Session, ctx: auth.OperatorContext, body: dict[str, Any]) -> Effect:
        bills.mark_paid(db, bill_id, body, ctx.operator_id)
        return Effect(result={"bill_id": bill_id})

    return _write(
        request,
        raw,
        background,
        response,
        capability=BILLS_MANAGE,
        action="bills.mark_paid",
        reauth=True,
        handler=handler,
    )


@router.post("/bills/{bill_id}/void")
def void_bill(
    request: Request,
    response: Response,
    background: BackgroundTasks,
    bill_id: str,
    raw: bytes = Raw,
) -> dict[str, Any]:
    def handler(db: Session, ctx: auth.OperatorContext, body: dict[str, Any]) -> Effect:
        hint = bills.void(db, bill_id, body, ctx.operator_id)
        return Effect(result={"bill_id": bill_id, "hint": hint})

    return _write(
        request,
        raw,
        background,
        response,
        capability=BILLS_MANAGE,
        action="bills.void",
        reauth=True,
        handler=handler,
    )


# --- 方案設定 ----------------------------------------------------------------------------


@router.get("/plans")
def list_plans(request: Request) -> dict[str, Any]:
    """方案清單與可以放進方案的模組（`{plans, modules: [{code, label}]}`）。"""
    return _read(
        request,
        PLANS_MANAGE,
        "plans.list",
        lambda db, _ctx: ({"plans": plans.list_plans(db), "modules": plans.module_options()}, None),
    )


@router.post("/plans")
def create_plan(
    request: Request, response: Response, background: BackgroundTasks, raw: bytes = Raw
) -> dict[str, Any]:
    def handler(db: Session, _ctx: auth.OperatorContext, body: dict[str, Any]) -> Effect:
        row, detail = plans.create_plan(db, body)
        return Effect(result={"code": row.code}, detail=detail)

    return _write(
        request,
        raw,
        background,
        response,
        capability=PLANS_MANAGE,
        action="plans.create",
        reauth=True,
        handler=handler,
    )


@router.patch("/plans/{code}")
def update_plan(
    request: Request,
    response: Response,
    background: BackgroundTasks,
    code: str,
    raw: bytes = Raw,
) -> dict[str, Any]:
    def handler(db: Session, _ctx: auth.OperatorContext, body: dict[str, Any]) -> Effect:
        row, detail = plans.update_plan(db, code, body)
        return Effect(result={"code": row.code}, detail=detail)

    return _write(
        request,
        raw,
        background,
        response,
        capability=PLANS_MANAGE,
        action="plans.update",
        reauth=True,
        handler=handler,
    )


# --- 營運人員 ----------------------------------------------------------------------------


@router.get("/operators")
def list_operators(request: Request) -> dict[str, Any]:
    return _read(
        request,
        OPERATORS_MANAGE,
        "operators.list",
        lambda db, ctx: (operators.list_all(db, ctx.now), None),
    )


@router.post("/operators")
def invite_operator(
    request: Request, response: Response, background: BackgroundTasks, raw: bytes = Raw
) -> dict[str, Any]:
    settings = _settings(request)

    def handler(db: Session, ctx: auth.OperatorContext, body: dict[str, Any]) -> Effect:
        mails: list[tuple[str, str, str]] = []
        row, sent = operators.invite(db, settings, ctx, body, mails)
        # 受邀人的 email 不進平台稽核，只記邀請 id 與角色；沒寄信時附上畫面照登的說明（固定文字）
        return Effect(
            result={
                "invite_id": str(row.id),
                "mail_sent": sent,
                "mail_hint": None if sent else operators.MAIL_THROTTLED_HINT,
            },
            detail={"invite_id": str(row.id), "role": row.role, "mail_sent": sent},
            mails=mails,
        )

    return _write(
        request,
        raw,
        background,
        response,
        capability=OPERATORS_MANAGE,
        action=operators.INVITED,
        reauth=True,
        handler=handler,
    )


@router.post("/operators/{operator_id}/disable")
def disable_operator(
    request: Request,
    response: Response,
    background: BackgroundTasks,
    operator_id: str,
    raw: bytes = Raw,
) -> dict[str, Any]:
    def handler(db: Session, ctx: auth.OperatorContext, _body: dict[str, Any]) -> Effect:
        row = operators.disable(db, ctx, operator_id)
        return Effect(result={"operator_id": str(row.id)}, detail={"target": str(row.id)})

    return _write(
        request,
        raw,
        background,
        response,
        capability=OPERATORS_MANAGE,
        action=operators.DISABLED,
        reauth=True,
        handler=handler,
    )


# --- 平台健康 ----------------------------------------------------------------------------


@router.get("/health")
def platform_health(request: Request) -> dict[str, Any]:
    return _read(
        request, HEALTH_READ, "health.get", lambda db, ctx: (health.health(db, ctx.now), None)
    )


# --- 支援授權（子專案 6 Task 12）---------------------------------------------------------------


@router.get("/support/grants")
def support_grants(request: Request) -> list[dict[str, Any]]:
    def run(db: Session, ctx: auth.OperatorContext) -> tuple[Any, dict[str, Any]]:
        out = support_identity.operator_grants(db, ctx.operator_id, ctx.now)
        return out, {"count": len(out)}

    return _read(request, SUPPORT_VIEW, support_identity.GRANTS_LISTED, run)


@router.post("/support/grants/{grant_id}/enter")
def enter_support(request: Request, grant_id: str) -> dict[str, Any]:
    """產生進入公司的一次性入口（60 秒）：Origin → 工作階段 → 角色 → CSRF → 授權。"""
    settings = _settings(request)
    check_platform_origin(request, settings)
    with retry_on_lock_conflict(), Session(request.app.state.engine, expire_on_commit=False) as db:
        try:
            now = clock.utcnow()
            ctx = auth.require_operator(request, db=db, now=now)
            _check_role(db, ctx, SUPPORT_VIEW, support_identity.ENTERED)
            auth.check_csrf(request, ctx)
            try:
                out, company_id = support_identity.enter(db, settings, ctx, grant_id)
            except Problem as exc:
                db.rollback()
                platform_audit.record(
                    db,
                    action=support_identity.ENTER_FAILED,
                    operator_id=ctx.operator_id,
                    detail={"code": exc.code},
                    at=now,
                )
                db.commit()
                raise
            platform_audit.record(
                db,
                action=support_identity.ENTERED,
                operator_id=ctx.operator_id,
                company_id=company_id,
                detail={"grant_id": out["grant_id"]},
                at=now,
            )
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return out


# --- 條款（子專案 6 Task 21）------------------------------------------------------------------


@router.get("/legal")
def list_legal(request: Request) -> dict[str, Any]:
    def run(db: Session, ctx: auth.OperatorContext) -> tuple[Any, None]:
        return legal_admin.list_documents(db, ctx.now), None

    return _read(request, LEGAL_MANAGE, "legal.list", run)


@router.get("/legal/{kind}/{version}")
def get_legal(request: Request, kind: str, version: str) -> dict[str, Any]:
    def run(db: Session, _ctx: auth.OperatorContext) -> tuple[Any, dict[str, Any]]:
        return legal_admin.get_document(db, kind, version), {"kind": kind, "version": version}

    return _read(request, LEGAL_MANAGE, "legal.get", run)


@router.post("/legal")
def publish_legal(
    request: Request, response: Response, background: BackgroundTasks, raw: bytes = Raw
) -> dict[str, Any]:
    def handler(db: Session, ctx: auth.OperatorContext, body: dict[str, Any]) -> Effect:
        result, detail = legal_admin.publish(db, ctx.operator_id, body, ctx.now)
        return Effect(result=result, detail=detail)

    return _write(
        request,
        raw,
        background,
        response,
        capability=LEGAL_MANAGE,
        action="legal.publish",
        reauth=True,
        handler=handler,
    )


@router.patch("/legal/{kind}/{version}")
def change_legal(
    request: Request,
    response: Response,
    background: BackgroundTasks,
    kind: str,
    version: str,
    raw: bytes = Raw,
) -> dict[str, Any]:
    """已發布的版本不能修改：一律 409 `legal_document_published`（失敗也寫平台稽核）。"""

    def handler(db: Session, _ctx: auth.OperatorContext, _body: dict[str, Any]) -> Effect:
        legal_admin.refuse_change(db, kind, version)
        raise AssertionError("unreachable")

    return _write(
        request,
        raw,
        background,
        response,
        capability=LEGAL_MANAGE,
        action="legal.change",
        reauth=False,
        handler=handler,
    )


# --- 個資事故（子專案 6 Task 21）---------------------------------------------------------------


@router.get("/incidents")
def list_incidents(request: Request) -> dict[str, Any]:
    def run(db: Session, ctx: auth.OperatorContext) -> tuple[Any, dict[str, Any]]:
        out = incidents.list_incidents(db, ctx.now)
        return out, {"count": len(out["items"])}

    return _read(request, INCIDENTS_MANAGE, "incidents.list", run)


@router.get("/incidents/{incident_id}")
def get_incident(request: Request, incident_id: str) -> dict[str, Any]:
    def run(db: Session, ctx: auth.OperatorContext) -> tuple[Any, dict[str, Any]]:
        out = incidents.get_incident(db, incident_id, ctx.now)
        return out, {"incident_id": out["id"]}

    return _read(request, INCIDENTS_MANAGE, "incidents.get", run)


@router.get("/incidents/{incident_id}/notice-drafts")
def incident_drafts(request: Request, incident_id: str) -> dict[str, Any]:
    def run(db: Session, _ctx: auth.OperatorContext) -> tuple[Any, dict[str, Any]]:
        out = incidents.notice_drafts(db, incident_id)
        return out, {"incident_id": out["incident_id"], "drafts": len(out["drafts"])}

    return _read(request, INCIDENTS_MANAGE, "incidents.notice_drafts", run)


@router.get("/incidents/{incident_id}/export")
def export_incident(request: Request, incident_id: str) -> dict[str, Any]:
    def run(db: Session, ctx: auth.OperatorContext) -> tuple[Any, dict[str, Any]]:
        out = incidents.export(db, incident_id, ctx.now)
        return out, {"incident_id": out["incident"]["id"]}

    return _read(request, INCIDENTS_MANAGE, "incidents.export", run)


def _incident_write(
    path: str,
    action: str,
    run: Callable[[Session, auth.OperatorContext, str, dict[str, Any], list], dict[str, Any]],
    *,
    method: str = "POST",
    reauth: bool = False,
) -> None:
    def endpoint(
        request: Request,
        response: Response,
        background: BackgroundTasks,
        incident_id: str,
        raw: bytes = Raw,
    ) -> dict[str, Any]:
        def handler(db: Session, ctx: auth.OperatorContext, body: dict[str, Any]) -> Effect:
            mails: list[tuple[str, str, str]] = []
            detail = run(db, ctx, incident_id, body, mails)
            return Effect(result={"incident_id": detail["incident_id"]}, detail=detail, mails=mails)

        return _write(
            request,
            raw,
            background,
            response,
            capability=INCIDENTS_MANAGE,
            action=action,
            reauth=reauth,
            handler=handler,
        )

    router.add_api_route(f"/incidents/{{incident_id}}{path}", endpoint, methods=[method])


@router.post("/incidents")
def create_incident(
    request: Request, response: Response, background: BackgroundTasks, raw: bytes = Raw
) -> dict[str, Any]:
    def handler(db: Session, ctx: auth.OperatorContext, body: dict[str, Any]) -> Effect:
        incident_id = incidents.create(db, ctx.operator_id, body, ctx.now)
        return Effect(result={"incident_id": incident_id}, detail={"incident_id": incident_id})

    return _write(
        request,
        raw,
        background,
        response,
        capability=INCIDENTS_MANAGE,
        action="incidents.create",
        reauth=False,
        handler=handler,
    )


_incident_write(
    "",
    "incidents.update",
    lambda db, ctx, iid, body, _m: incidents.update(db, ctx.operator_id, iid, body, ctx.now),
    method="PATCH",
)
_incident_write(
    "/events",
    "incidents.event",
    lambda db, ctx, iid, body, _m: {
        "incident_id": incidents.add_event(db, ctx.operator_id, iid, body, ctx.now)
    },
)
_incident_write(
    "/companies",
    "incidents.companies",
    lambda db, ctx, iid, body, _m: incidents.add_companies(db, ctx.operator_id, iid, body, ctx.now),
)
# 寄信給受影響的帳號：真的寄出，需要重新驗證
_incident_write(
    "/notify-accounts",
    "incidents.notify_accounts",
    lambda db, ctx, iid, body, mails: incidents.notify_accounts(
        db, ctx.operator_id, iid, body, ctx.now, mails
    ),
    reauth=True,
)


# --- 統一編號申請（子專案 6 Task 21）-----------------------------------------------------------


@router.get("/tax-id-claims")
def list_tax_id_claims(request: Request, status: str | None = None) -> dict[str, Any]:
    def run(db: Session, _ctx: auth.OperatorContext) -> tuple[Any, dict[str, Any]]:
        out = tax_id_claims.list_claims(db, status)
        return out, {"count": len(out["items"]), "status": status or None}

    return _read(request, TAX_ID_CLAIMS_MANAGE, "tax_id_claims.list", run)


@router.post("/tax-id-claims/{claim_id}/release")
def release_tax_id(
    request: Request,
    response: Response,
    background: BackgroundTasks,
    claim_id: str,
    raw: bytes = Raw,
) -> dict[str, Any]:
    """釋出統一編號：效果不可逆，需要重新驗證並再輸入一次統一編號確認。"""
    settings = _settings(request)

    def handler(db: Session, ctx: auth.OperatorContext, body: dict[str, Any]) -> Effect:
        mails: list[tuple[str, str, str]] = []
        detail, company_id = tax_id_claims.release(
            db, settings, ctx.operator_id, claim_id, body, ctx.now, mails
        )
        return Effect(
            result={"claim_id": detail["claim_id"]},
            company_id=company_id,
            detail=detail,
            mails=mails,
        )

    return _write(
        request,
        raw,
        background,
        response,
        capability=TAX_ID_CLAIMS_MANAGE,
        action="tax_id_claims.release",
        reauth=True,
        handler=handler,
    )


@router.post("/tax-id-claims/{claim_id}/reject")
def reject_tax_id(
    request: Request,
    response: Response,
    background: BackgroundTasks,
    claim_id: str,
    raw: bytes = Raw,
) -> dict[str, Any]:
    def handler(db: Session, ctx: auth.OperatorContext, body: dict[str, Any]) -> Effect:
        mails: list[tuple[str, str, str]] = []
        detail = tax_id_claims.reject(db, ctx.operator_id, claim_id, body, ctx.now, mails)
        return Effect(result={"claim_id": detail["claim_id"]}, detail=detail, mails=mails)

    return _write(
        request,
        raw,
        background,
        response,
        capability=TAX_ID_CLAIMS_MANAGE,
        action="tax_id_claims.reject",
        reauth=False,
        handler=handler,
    )
