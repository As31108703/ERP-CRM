"""備份與還原演練的常駐程序（子專案 6 Task 18）：
`python -m src.cli ops daemon --only backup|drill`。

- `backup`：每天 02:30（台北時間）執行 `backup.run_backup`；
- `drill`：每天 04:00（台北時間）執行 `drill.run_drill`（還原最新的每日備份並檢查）。

`docker-compose.production.yaml` 的 `--profile ops` 服務 `backup`、`restore-drill` 各跑一個。
一次執行失敗只記錯誤日誌（例外類型與遮蔽後的訊息），程序繼續等下一次；演練失敗另外寫進
`ops_drill_log`，`/api/ready` 的 `restore_drill` 在 48 小時內沒有成功時為 warn。
"""

import threading
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta
from typing import Literal

from loguru import logger

from src.config.settings import Settings
from src.core import clock
from src.modules.ops import backup, drill

Job = Literal["backup", "drill"]
SCHEDULE: dict[str, time] = {"backup": time(2, 30), "drill": time(4, 0)}


def next_run(now: datetime, at: time) -> datetime:
    """`now` 之後（不含）下一個台北時間 `at`，以 UTC 回傳。"""
    local = now.astimezone(clock.TAIPEI)
    candidate = local.replace(hour=at.hour, minute=at.minute, second=0, microsecond=0)
    if candidate <= local:
        candidate = (candidate + timedelta(days=1)).replace(hour=at.hour, minute=at.minute)
    return candidate.astimezone(UTC)


def run_job(settings: Settings, job: Job, now: datetime) -> bool:
    """執行一次；成功（演練為 ok）時 True。例外只記日誌，不往外拋。"""
    try:
        if job == "backup":
            backup.run_backup(settings, now)
            return True
        return drill.run_drill(settings, now).ok
    except Exception:
        logger.exception("排程的 {} 執行失敗", job)
        return False


def run(
    settings: Settings,
    job: Job,
    *,
    stop: threading.Event | None = None,
    max_runs: int | None = None,
    now: Callable[[], datetime] = lambda: clock.utcnow(),
) -> int:
    """依排程一直執行（`stop` 設定或執行了 `max_runs` 次時結束），回傳執行次數。"""
    stop = stop or threading.Event()
    at = SCHEDULE[job]
    runs = 0
    logger.info("{} 排程啟動：每天 {:%H:%M}（台北時間）", job, at)
    while not stop.is_set() and (max_runs is None or runs < max_runs):
        target = next_run(now(), at)
        # 分段等待：主機時鐘被調整時最多晚一分鐘察覺
        while not stop.is_set():
            remaining = (target - now()).total_seconds()
            if remaining <= 0:
                break
            stop.wait(min(remaining, 60.0))
        if stop.is_set():
            break
        run_job(settings, job, now())
        runs += 1
    return runs
