"""開發者資料的保存期限（細部設計 §5.12、§5.14，子專案 5 Task 17）：排程 `developer.purge_events`
每日 03:50（台北），兩種模式都執行（`simulation=True`；模擬模式清的是沙盒的資料）。

- `outbound_event`：建立超過 30 天的刪除（開放 API 的 `/events` 只提供 30 天內），它的
  `webhook_delivery` 以外鍵串聯刪除；
- 超商選店工作階段（正式的 `cvs_map_session`、沙盒的 `dev_sandbox_cvs_session`）：用過或過期
  超過 7 天的刪除（只存權杖雜湊與選好的門市；建立新連結時也會順手清掉同公司的舊列）；
- API 金鑰收據（`receipts.purge_api_key`，裁定 R-10）：超過 24 小時的刪除。建立選店連結的回應含
  一次性網址，照 Idempotency 回放的需要存在收據裡，也在這裡清掉。正式模式另由
  `receipts.purge_production` 清除；模擬模式只有這個工作會清沙盒金鑰的收據。

全部是平台層的作業資料（不是帳務或法定紀錄），直接在工作的交易內刪除。
"""

from datetime import datetime, time, timedelta

from sqlmodel import Session

from src.core import clock
from src.platform import jobs, receipts
from src.platform.purge import delete_in_batches

KIND = "developer.purge_events"
EVENT_RETENTION = timedelta(days=30)
MAP_SESSION_RETENTION = timedelta(days=7)

_MAP_SESSION_DONE = "used_at < :cutoff OR (used_at IS NULL AND expires_at < :cutoff)"


def purge(db: Session, now: datetime) -> dict[str, int]:
    """刪除過期的事件、選店工作階段與金鑰收據，回傳各自的筆數。分批刪除、每批各自提交。"""
    out = {
        "outbound_event": delete_in_batches(
            db, "outbound_event", "created_at < :cutoff", {"cutoff": now - EVENT_RETENTION}
        )
    }
    for table in ("cvs_map_session", "dev_sandbox_cvs_session"):
        out[table] = delete_in_batches(
            db, table, _MAP_SESSION_DONE, {"cutoff": now - MAP_SESSION_RETENTION}
        )
    out["receipt"] = receipts.purge_api_key(db, now)
    db.commit()
    return out


def run(ctx: jobs.JobContext) -> None:
    with Session(ctx.engine) as db:
        purge(db, clock.utcnow())


jobs.register_kind(KIND, run, max_attempts=3, simulation=True)
jobs.schedule(KIND, daily_at=time(3, 50))
