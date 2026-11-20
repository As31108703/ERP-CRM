"""驗證路由（前綴 `/api/v1/auth`），只在正式模式掛上；模擬模式沒有這些路由（404）。

寫入一律走 `CommandPipeline.auth_write`：檢查 Origin；有工作階段的路由另外檢查 CSRF 與帳號速率，
沒有工作階段的五個路由（register、verify、login、password/forgot、password/reset）改以 IP 節流。
"""

from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from sqlmodel import Session

from src.core.db import get_db
from src.core.problem import Problem
from src.modules.auth import service
from src.platform import commands
from src.platform.commands import Command
from src.platform.pipeline import (
    AuthHandler,
    CommandPipeline,
    get_pipeline,
    raw_body,
    retry_on_lock_conflict,
)

MODULE = "auth"

# 沒有 ModuleSpec 的模組視為平台功能：正式模式開放、模擬模式不掛路由
commands.register(
    MODULE,
    Command("auth.register", "auth:write", "create"),
    Command("auth.verify", "auth:write", "update"),
    Command("auth.login", "auth:write", "system"),
    Command("auth.logout", "auth:write", "system"),
    Command("auth.logout_all", "auth:write", "system"),
    Command("auth.profile_update", "auth:write", "update"),
    Command("auth.password_forgot", "auth:write", "system"),
    Command("auth.password_reset", "auth:write", "update"),
    Command("auth.password_change", "auth:write", "update"),
    Command("auth.totp_setup", "auth:write", "update"),
    Command("auth.totp_enable", "auth:write", "update"),
    Command("auth.totp_disable", "auth:write", "update"),
    # 受邀人在收件匣接受寄給自己的邀請（子專案 6 計畫裁定 19）
    Command("auth.invitation_accept", "auth:write", "system"),
)

router = APIRouter(prefix="/api/v1/auth")
Pipeline = Depends(get_pipeline)
Raw = Depends(raw_body)
Db = Depends(get_db)


def _route(
    path: str,
    action: str,
    handler: AuthHandler,
    *,
    requires_session: bool,
    lock: AuthHandler | None = None,
    status_code: int = 200,
    cloud_only: bool = False,
    method: str = "POST",
) -> None:
    def endpoint(
        request: Request,
        response: Response,
        background: BackgroundTasks,
        raw: bytes = Raw,
        pipeline: CommandPipeline = Pipeline,
    ) -> Any:
        if cloud_only and request.app.state.settings.app.deployment != "cloud":
            # 自架版不開放：在任何檢查與資料庫動作之前回 404，與其他關閉的功能相同
            raise Problem(404, "not_available_in_production", "正式版不提供這項功能")
        return pipeline.auth_write(
            request,
            raw,
            action=action,
            handler=handler,
            response=response,
            background=background,
            requires_session=requires_session,
            lock=lock,
        )

    router.add_api_route(path, endpoint, methods=[method], status_code=status_code, name=action)


# 沒有工作階段：不檢查 CSRF，以 Origin 與 IP 節流保護
# 註冊只在雲端版開放；自架版的成員只能透過邀請加入
_route(
    "/register",
    "auth.register",
    service.register,
    requires_session=False,
    status_code=202,
    cloud_only=True,
)
_route("/verify", "auth.verify", service.verify, requires_session=False)
_route("/login", "auth.login", service.login, requires_session=False, lock=service.lock_login)
_route(
    "/password/forgot",
    "auth.password_forgot",
    service.forgot_password,
    requires_session=False,
    status_code=202,
)
_route("/password/reset", "auth.password_reset", service.reset_password, requires_session=False)

# 已登入：檢查 CSRF 與帳號速率
_route("/logout", "auth.logout", service.logout, requires_session=True)
_route("/logout-all", "auth.logout_all", service.logout_all, requires_session=True)
# 修改自己的顯示名稱（回應與 GET /me 相同）
_route("/me", "auth.profile_update", service.update_profile, requires_session=True, method="PATCH")
_route(
    "/password/change",
    "auth.password_change",
    service.change_password,
    requires_session=True,
    lock=service.lock_reauth,
)
# 兩步驟驗證的設定、啟用與關閉都要再次輸入密碼，與登入共用失敗計數
_route(
    "/totp/setup",
    "auth.totp_setup",
    service.totp_setup,
    requires_session=True,
    lock=service.lock_reauth,
)
_route(
    "/totp/enable",
    "auth.totp_enable",
    service.totp_enable,
    requires_session=True,
    lock=service.lock_reauth,
)
_route(
    "/totp/disable",
    "auth.totp_disable",
    service.totp_disable,
    requires_session=True,
    lock=service.lock_reauth,
)


@router.get("/invitations")
def invitations(request: Request, db: Session = Db) -> dict[str, Any]:
    with retry_on_lock_conflict():
        try:
            out = service.invitations(request, db)
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return out


@router.post("/invitations/{kind}/{invitation_id}/accept", name="auth.invitation_accept")
def accept_invitation(
    kind: str,
    invitation_id: str,
    request: Request,
    response: Response,
    background: BackgroundTasks,
    raw: bytes = Raw,
    pipeline: CommandPipeline = Pipeline,
) -> Any:
    def handler(ctx: service.AuthContext, body: dict[str, Any]) -> Any:
        if body:
            raise Problem(422, "payload_invalid", "參數不符")
        return service.accept_invitation(ctx, kind, invitation_id)

    return pipeline.auth_write(
        request,
        raw,
        action="auth.invitation_accept",
        handler=handler,
        response=response,
        background=background,
        requires_session=True,
    )


@router.get("/me")
def me(request: Request, db: Session = Db) -> dict[str, Any]:
    """與登入的回應相同（含 csrf，重新整理頁面後前端用它繼續寫入），不含其他機密。"""
    with retry_on_lock_conflict():
        try:
            out = service.me(request, db)
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return out
