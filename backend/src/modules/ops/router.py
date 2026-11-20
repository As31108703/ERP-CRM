"""診斷包的 HTTP（子專案 6 Task 18），只在自架版正式模式掛上（雲端版 404）；只有 owner
（`license:manage`）。

- `GET /api/v1/ops/diagnostics/preview`：`{explain, files: [{name, summary}]}`，診斷包裡每個檔案與
  內容摘要（先讓老闆看過再產生）；
- `POST /api/v1/ops/diagnostics {}`：命令 `diagnostics.generate`（「產生診斷包」，唯讀時也可以
  執行）。產生診斷包並暫存 10 分鐘，下載代碼以 `reveal.token` 回傳一次（不寫進收據、history 或
  稽核）；稽核記檔案數與大小；
- `GET /api/v1/ops/diagnostics/{token}`：下載 zip。只有產生的人（同一家公司、同一個帳號）在
  10 分鐘內可以下載；其他情況一律 404 `diagnostics_missing`。

暫存在這個 API 程序的記憶體（自架版只有一個程序），不寫進資料庫或磁碟。系統不會自動把診斷包
傳給任何人。
"""

import secrets
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Request, Response

from src.core.problem import Problem, ensure
from src.modules.license import state as license_state
from src.modules.ops import diagnose
from src.platform import audit, commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    raw_body,
)

MODULE = "ops"
TARGET = "diagnostics"
GENERATE = "diagnostics.generate"
PERMISSION = license_state.MANAGE
TTL = timedelta(minutes=10)
# 同時暫存的診斷包上限（超過時丟掉最舊的）
MAX_STORED = 8
ZIP_MEDIA = "application/zip"

EXPLAIN = (
    "診斷包只有版本、非機密設定、各資料表的筆數、檢查結果、升級紀錄、授權狀態與已遮蔽個資的"
    "錯誤日誌，不含客戶、單據等任何資料內容，也不含密碼或金鑰。"
    f"產生後 {int(TTL.total_seconds() // 60)} 分鐘內可以下載；系統不會自動把診斷包傳給我們，"
    "需要時請自行寄給客服。"
)

commands.register_production(
    MODULE,
    Command(
        GENERATE,
        PERMISSION,
        "create",
        label="產生診斷包",
        allowed_when_read_only=True,
    ),
)
audit.register_target(TARGET, "診斷包")

router = APIRouter(prefix="/api/v1/ops/diagnostics")


@dataclass(frozen=True)
class _Stored:
    content: bytes
    filename: str
    company_id: uuid.UUID
    account_id: uuid.UUID
    expires_at: datetime


_STORE: dict[str, _Stored] = {}
_LOCK = threading.Lock()


def _purge(now: datetime) -> None:
    for token in [t for t, s in _STORE.items() if s.expires_at <= now]:
        del _STORE[token]


def store(
    content: bytes, filename: str, company_id: uuid.UUID, account_id: uuid.UUID, now: datetime
) -> str:
    token = secrets.token_urlsafe(32)
    with _LOCK:
        _purge(now)
        while len(_STORE) >= MAX_STORED:
            oldest = min(_STORE, key=lambda t: _STORE[t].expires_at)
            del _STORE[oldest]
        _STORE[token] = _Stored(content, filename, company_id, account_id, now + TTL)
    return token


def fetch(token: str, company_id: uuid.UUID, account_id: uuid.UUID, now: datetime) -> _Stored:
    with _LOCK:
        _purge(now)
        found = _STORE.get(token)
    if found is None or found.company_id != company_id or found.account_id != account_id:
        raise Problem(404, "diagnostics_missing", "找不到這個診斷包，或已超過 10 分鐘，請重新產生")
    return found


def clear_for_tests() -> None:
    with _LOCK:
        _STORE.clear()


def _account_id(ctx: CommandContext) -> uuid.UUID:
    ensure(ctx.account is not None, 403, "permission_denied", "沒有權限")
    assert ctx.account is not None
    return ctx.account.id


@router.get("/preview")
def preview(ctx: CommandContext = Depends(company_read(PERMISSION))) -> dict[str, Any]:
    _content, files = diagnose.build_bundle(ctx.db, ctx.settings, ctx.now)
    return {"explain": EXPLAIN, "files": files}


def generate(ctx: CommandContext) -> None:
    """命令 `diagnostics.generate` 的 handler：產生並暫存，下載代碼放進 `ctx.reveal`。"""
    content, files = diagnose.build_bundle(ctx.db, ctx.settings, ctx.now)
    token = store(
        content,
        diagnose.bundle_name(ctx.now),
        ctx.require_workspace().id,
        _account_id(ctx),
        ctx.now,
    )
    ctx.reveal = {"token": token}
    audit.note(
        ctx,
        target_kind=TARGET,
        target_id=None,
        changes={"files": len(files), "size_bytes": len(content)},
    )


@router.post("")
def generate_route(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> None:
        ensure(not body, 422, "payload_invalid", "參數不符")
        generate(ctx)

    return pipeline.mutate(request, raw, action=GENERATE, handler=handler, module=None)


@router.get("/{token}")
def download(token: str, ctx: CommandContext = Depends(company_read(PERMISSION))) -> Response:
    found = fetch(token, ctx.require_workspace().id, _account_id(ctx), ctx.now)
    return Response(
        content=found.content,
        media_type=ZIP_MEDIA,
        headers={
            "Content-Disposition": f'attachment; filename="{found.filename}"',
            "Cache-Control": "no-store",
        },
    )
