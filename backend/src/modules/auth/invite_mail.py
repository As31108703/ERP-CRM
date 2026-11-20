"""收件人額度用完時延後寄出的邀請信（子專案 6 計畫裁定 19，工作 `mail.deferred_invite`）。

公司成員邀請、事務所同仁邀請與委任邀請在 `throttle.allow_invite_mail` 為 False 時照樣建立邀請，
回應加 `mail_deferred: true`，並以 `defer` 排入這個工作：

- `run_after` 是下一個整點，`dedup_key = f"invite-mail:{邀請 id}"`，之後每小時整點再試，約 24 小時；
- 平台層工作（`company_id` 為空）：邀請可能屬於事務所，工作只寄信、不寫業務資料；
- 執行時由登記這種邀請的模組（`register`）重新讀取邀請：已接受、已撤回、已過期或對方已不需要
  這封信時回 None，工作直接結束；
- 仍然不能寄（額度還沒恢復）時回滾並改到下一個整點再試（`jobs.Deferred`：不算失敗、不計執行
  次數、不計入任何額度）；從排入起超過 `GIVE_UP`（24 小時）仍不能寄時放棄這封信，工作正常結束
  （不算失敗；受邀人仍可在收件匣看到並接受邀請）。可以寄時才組信（公司與事務所的邀請在這時換
  一組新權杖：權杖明文從來不存，原本那組沒有寄出過），提交後寄出；寄信本身的錯誤照一般失敗
  重試（最多 `MAX_ATTEMPTS` 次）。

工作的 payload 只有邀請的種類與 id，不放 email 或權杖；錯誤訊息也不含個資。
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from loguru import logger
from sqlmodel import Session

from src.config.settings import Settings
from src.modules.auth import service as auth_service
from src.modules.auth import throttle
from src.platform import jobs

KIND = "mail.deferred_invite"
MAX_ATTEMPTS = 24
# 額度一直沒恢復時最多等多久（從排入工作起算）
GIVE_UP = timedelta(hours=24)


@dataclass(frozen=True)
class Pending:
    """一封可以寄的延後邀請信：收件人額度的鍵與組信的函式。"""

    scope_id: uuid.UUID  # 發起的公司或事務所
    email: str
    email_key: str
    bypass_global: bool
    # 額度允許時才呼叫，在同一個交易內（可以換新權杖），回傳 (主旨, 內容)
    compose: Callable[[Session], tuple[str, str]]


Preparer = Callable[[Session, Settings, dict[str, Any], datetime], Pending | None]
_PREPARERS: dict[str, Preparer] = {}


def register(kind: str, fn: Preparer) -> None:
    """登記一種邀請的補寄方式（同名重複登記時取代）。"""
    _PREPARERS[kind] = fn


def next_hour(now: datetime) -> datetime:
    return now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)


def defer(
    db: Session,
    kind: str,
    invitation_id: str,
    now: datetime,
    **extra: str,
) -> None:
    """在呼叫端的交易排入延後寄送（同一份邀請只排一次）。`extra` 是補寄時需要的其他 id。"""
    jobs.insert_job(
        db,
        KIND,
        {"kind": kind, "id": invitation_id, **extra},
        company_id=None,
        run_after=next_hour(now),
        dedup_key=f"invite-mail:{invitation_id}",
        now=now,
    )


def _handle(job: jobs.JobContext) -> None:
    payload = job.job.payload
    prepare = _PREPARERS.get(str(payload.get("kind")))
    if prepare is None:
        return
    with Session(job.engine, expire_on_commit=False) as db:
        try:
            pending = prepare(db, job.settings, payload, job.now)
            if pending is None:
                db.commit()
                return
            allowed = throttle.allow_invite_mail(
                db,
                pending.scope_id,
                pending.email_key,
                job.now,
                bypass_global=pending.bypass_global,
            )
            if not allowed:
                db.rollback()
                if job.now >= job.job.created_at + GIVE_UP:
                    # 只記工作 id（不記 email）；受邀人仍可在收件匣接受邀請
                    logger.info("延後的邀請信 {} 等了 24 小時額度仍未恢復，不再補寄", job.job.id)
                    return
                raise jobs.Deferred(next_hour(job.now) - job.now)
            subject, content = pending.compose(db)
            db.commit()
        except BaseException:
            db.rollback()
            raise
    auth_service.deliver(job.settings, pending.email, subject, content)


jobs.register_kind(KIND, _handle, max_attempts=MAX_ATTEMPTS)
