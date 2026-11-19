"""測試執行背景工作的共用輔助：容忍主機時鐘往回跳。

`jobs.run_once` 以 `run_after <= clock.utcnow()` 取工作。測試機（例如 WSL2）的時鐘偶爾會往回
跳約 1 秒：工作剛以 `run_after = 現在` 排入，下一刻取工作時的「現在」反而比較早，就取不到，
測試偶發失敗（`test_ecpay_flows.py::test_batch_create_20_orders` 的 `run_create_jobs` 回 0）。

這裡只在測試裡、取工作之前，把「排入時就要立刻執行、還沒執行過」的工作（`run_after <=
created_at`、`attempts = 0`）中 `run_after` 落在「現在」前後 `CLOCK_SKEW` 以內的，往前挪到
`現在 − CLOCK_SKEW`；正式程式的取工作規則不變。刻意排到之後的工作（重試的退避、`run_after`
晚於排入時間）與失敗後等待重試的工作都不動，所以測試「時間還沒到不會執行」的判定不受影響。
"""

from datetime import timedelta

from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.core import clock
from src.platform import jobs

# 容忍的時鐘倒退幅度（實測 WSL2 約 −1.04 秒）
CLOCK_SKEW = timedelta(seconds=2)


def tolerate_clock_skew(engine: Engine, kinds: list[str] | None = None) -> int:
    """把排入時就要立刻執行、`run_after` 在現在 ± CLOCK_SKEW 之內的工作挪到現在 − CLOCK_SKEW。"""
    now = clock.utcnow()
    sql = (
        "UPDATE bg_job SET run_after = :early WHERE status = 'queued' AND attempts = 0 "
        "AND run_after <= created_at AND run_after > :early AND run_after <= :late"
    )
    params: dict[str, object] = {"early": now - CLOCK_SKEW, "late": now + CLOCK_SKEW}
    if kinds is not None:
        sql += " AND kind = ANY(:kinds)"
        params["kinds"] = kinds
    with engine.begin() as conn:
        return conn.execute(text(sql), params).rowcount


def run_due_once(engine: Engine, settings: Settings, kind: str | None = None) -> int:
    """`jobs.run_once`，取工作前先容忍時鐘倒退。回傳執行數（0 或 1）。"""
    tolerate_clock_skew(engine, None if kind is None else [kind])
    return jobs.run_once(engine, settings, kind=kind)
