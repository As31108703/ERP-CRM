"""背景工作程序：`python -m src.worker`（子專案 2 §5.18 第 2 項）。

- 啟動時先 `bootstrap.load()`，與 API 認得相同的工作種類、排程與事件讀取方；
- 等資料庫就緒且模式標記與 `APP__MODE` 相符（migration 由後端容器負責，這裡不跑）；
- 正式模式 `LISTEN evt_new`：收到通知時立即執行所有事件讀取方；另有每 5 秒的保底輪詢；
- 每一輪：排程（advisory lock，只有一個實例負責）→ 執行到期的工作（`SELECT … FOR UPDATE SKIP
  LOCKED`，可以同時開多個工作程序）；每 30 秒寫一次心跳；
- 模擬模式只排程與執行宣告 `simulation=True` 的種類；
- 收到 SIGTERM／SIGINT 時做完目前的工作再結束。
"""

import os
import signal
import socket
import threading
import time
from datetime import datetime, timedelta
from typing import Any

from loguru import logger
from sqlalchemy import Engine

from src import bootstrap
from src.config.settings import (
    Settings,
    check_integrations,
    check_simulation_env,
    integration_warnings,
)
from src.core import clock, logs
from src.core.db import make_engine
from src.modules.license import state as license_state
from src.modules.ops import upgrade as ops_upgrade
from src.platform import events, jobs, limits, redact
from src.platform.instance import check_instance

POLL_SECONDS = 5.0
HEARTBEAT_EVERY = timedelta(seconds=30)
# 一輪最多執行的工作數，避免大量工作時心跳與排程延遲
MAX_JOBS_PER_CYCLE = 200
STARTUP_RETRY_SECONDS = 5.0


class Worker:
    def __init__(self, engine: Engine, settings: Settings, *, worker_id: str) -> None:
        self.engine = engine
        self.settings = settings
        self.worker_id = worker_id
        self.simulation = settings.app.mode != "production"
        self._last_beat: datetime | None = None

    def cycle(self, now: datetime) -> int:
        """心跳（每 30 秒，執行工作之間也檢查）→ 排程 → 執行到期的工作；回傳執行的工作數。"""
        self._beat(now)
        jobs.run_scheduler_tick(self.engine, now, simulation=self.simulation)
        ran = 0
        while ran < MAX_JOBS_PER_CYCLE and jobs.run_once(
            self.engine, self.settings, worker_id=self.worker_id, on_tick=self._beat
        ):
            ran += 1
            # 一輪執行很多工作時，間隔到了也寫心跳
            self._beat(clock.utcnow())
        return ran

    def _beat(self, now: datetime) -> None:
        if self._last_beat is None or now - self._last_beat >= HEARTBEAT_EVERY:
            jobs.heartbeat(self.engine, self.worker_id, now)
            self._last_beat = now

    def on_events(self) -> int:
        """收到 `evt_new` 時立即執行所有事件讀取方（正式模式）。"""
        if self.simulation:
            return 0
        return sum(
            events.consume(self.engine, name, settings=self.settings) for name in events.consumers()
        )


def _wait_for_database(engine: Engine, settings: Settings, stop: threading.Event) -> bool:
    while not stop.is_set():
        try:
            check_instance(engine, settings)
            return True
        except RuntimeError:
            # 模式標記不符：設定錯誤，不重試
            raise
        except Exception:
            logger.warning("資料庫尚未就緒，{} 秒後重試", STARTUP_RETRY_SECONDS)
            stop.wait(STARTUP_RETRY_SECONDS)
    return False


class _Listener:
    """`LISTEN evt_new` 的專用連線；連線中斷時下一次等待前重新建立。"""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.raw: Any = None

    def wait(self, timeout: float) -> bool:
        """等到收到通知（True）或逾時（False）。"""
        try:
            if self.raw is None:
                self.raw = self.engine.raw_connection()
                conn = self.raw.driver_connection
                conn.autocommit = True
                conn.execute(f"LISTEN {events.NOTIFY_CHANNEL}")
            conn = self.raw.driver_connection
            got = False
            for _ in conn.notifies(timeout=timeout, stop_after=1):
                got = True
            return got
        except Exception:
            logger.warning("事件通知連線中斷，改以輪詢並稍後重新連線")
            self.close()
            time.sleep(min(timeout, 1.0))
            return False

    def close(self) -> None:
        if self.raw is not None:
            try:
                self.raw.invalidate()
            except Exception:
                pass
            self.raw = None


def main() -> None:
    bootstrap.load()
    settings = Settings()
    # 同 create_app：stdout 的 JSON 行（去個資），設定了 APP__LOG_DIR 時另寫錯誤檔
    logs.configure(settings, process="worker")
    # 與 create_app 相同：模擬模式不能帶電子發票／綠界相關的環境變數
    check_simulation_env(settings.app.mode, os.environ, loaded=settings.model_fields_set)
    check_integrations(settings.app, settings.integrations)
    for warning in integration_warnings(settings):
        logger.warning(warning)
    # 與 create_app 相同：依方案的掛鉤以這次的設定登記
    limits.install(settings)
    engine = make_engine(settings)
    stop = threading.Event()

    def _stop(_signum: int, _frame: Any) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    worker = Worker(engine, settings, worker_id=f"{socket.gethostname()}:{os.getpid()}")
    listener = None if worker.simulation else _Listener(engine)
    try:
        if not _wait_for_database(engine, settings, stop):
            return
        # 與 API 相同：上一次升級失敗時不啟動（`ops.upgrade.check_startup`）
        ops_upgrade.check_startup(engine, settings)
        # 自架版的授權：啟動時也做一次每日驗證（記下試用起點、更新看過的最晚時間）
        license_state.run_daily(engine, settings, clock.utcnow())
        logger.info("背景工作程序已啟動（{}）", settings.app.mode)
        while not stop.is_set():
            try:
                worker.cycle(clock.utcnow())
            except Exception as exc:
                # 單輪失敗不讓工作程序結束，下一輪再試；訊息先遮蔽密鑰
                logger.warning("背景工作程序這一輪失敗：{}", redact.error_text(exc, settings))
            if listener is None:
                stop.wait(POLL_SECONDS)
                continue
            if listener.wait(POLL_SECONDS) and not stop.is_set():
                try:
                    worker.on_events()
                except Exception as exc:
                    logger.warning("事件讀取方執行失敗：{}", redact.error_text(exc, settings))
    finally:
        if listener is not None:
            listener.close()
        engine.dispose()


if __name__ == "__main__":
    main()
