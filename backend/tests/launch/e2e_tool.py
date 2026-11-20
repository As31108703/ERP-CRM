"""端對端測試專用的輔助命令（子專案 6 Task 24）：`python -m tests.launch.e2e_tool <命令>`。

只給專用的 e2e 環境用（`scripts/e2e_launch.sh` 啟動的主機上的後端），不在正式的命令列工具裡，
也不在發行映像的功能裡。為了不碰到平常使用的資料庫，資料庫名稱必須以 `erpcrm_e2e_` 或
`erpcrm_test_` 開頭、且不能在 5436（平常使用的資料庫），否則一律拒絕（結束碼 2），不連線。

- `operator-company --email E --name N --company C --tax-id T`：建立已驗證的帳號與一家公司，
  印出公司 id（給 `APP__BILLING__OPERATOR_COMPANY_ID`）。密碼從標準輸入讀一行；
- `trial-ended --company ID`：把試用到期日改為昨天，並排入一筆立即執行的 `billing.tick`；
- `period-ended --company ID`：把本期結束日改為昨天（已申請停止訂閱的公司在下一次
  `billing.tick` 轉為停止訂閱），並排入一筆立即執行的 `billing.tick`；
- `tick`：只排入一筆立即執行的 `billing.tick`。

排入的工作由 `python -m src.cli jobs run-once --kind billing.tick` 或背景工作程序執行。
"""

import argparse
import re
import sys
import uuid
from datetime import timedelta

from sqlmodel import Session

from src import bootstrap
from src.cli import create_owner_account
from src.config.settings import Settings
from src.core import clock
from src.core.db import make_engine
from src.modules.billing.entity import SubscriptionRow
from src.modules.billing.tick import TICK_KIND
from src.modules.company import service as company_service
from src.platform import jobs
from src.platform.instance import check_instance

_SAFE_DB = re.compile(r"erpcrm_(e2e|test)_[a-z0-9_]+")
# 平常使用的 docker compose 資料庫（與 scripts/e2e_launch.sh 的 E2E_LAUNCH_PG 檢查相同）
_USER_STACK_PORT = 5436


def _settings() -> Settings:
    settings = Settings()
    if not _SAFE_DB.fullmatch(settings.database.name):
        print(
            "拒絕執行：這個工具只給專用的 e2e 資料庫（名稱以 erpcrm_e2e_ 或 erpcrm_test_ 開頭）",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if settings.database.port == _USER_STACK_PORT:
        print(
            f"拒絕執行：埠 {_USER_STACK_PORT} 是你平常使用的資料庫，請改用快速測試資料庫（5437）",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if settings.app.mode != "production":
        print("拒絕執行：只用於正式模式的 e2e 環境", file=sys.stderr)
        raise SystemExit(2)
    return settings


def _queue_tick(db: Session) -> None:
    # 沒有 dedup_key：每次都排一筆，立即可以執行
    jobs.insert_job(db, TICK_KIND, {}, company_id=None)


def _operator_company(args: argparse.Namespace, settings: Settings) -> None:
    password = sys.stdin.readline().rstrip("\r\n")
    engine = make_engine(settings)
    try:
        check_instance(engine, settings)
        with Session(engine, expire_on_commit=False) as db:
            account = create_owner_account(db, settings, args.email, args.name, password)
            company = company_service.create_company(
                db,
                settings,
                account.id,
                tax_id=args.tax_id,
                name=args.company,
                industry="retail",
                now=clock.utcnow(),
            )
            db.commit()
            print(company.id)
    finally:
        engine.dispose()


def _shift(args: argparse.Namespace, settings: Settings, field: str) -> None:
    engine = make_engine(settings)
    try:
        check_instance(engine, settings)
        with Session(engine) as db:
            row = db.get(SubscriptionRow, uuid.UUID(args.company))
            if row is None:
                print("這家公司沒有訂閱紀錄", file=sys.stderr)
                raise SystemExit(1)
            setattr(row, field, clock.utcnow() - timedelta(days=1))
            db.add(row)
            _queue_tick(db)
            db.commit()
    finally:
        engine.dispose()
    print("ok")


def _tick(_args: argparse.Namespace, settings: Settings) -> None:
    engine = make_engine(settings)
    try:
        check_instance(engine, settings)
        with Session(engine) as db:
            _queue_tick(db)
            db.commit()
    finally:
        engine.dispose()
    print("ok")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tests.launch.e2e_tool")
    sub = parser.add_subparsers(dest="command", required=True)
    op = sub.add_parser("operator-company")
    op.add_argument("--email", required=True)
    op.add_argument("--name", required=True)
    op.add_argument("--company", required=True)
    op.add_argument("--tax-id", required=True)
    op.set_defaults(run=_operator_company)
    trial = sub.add_parser("trial-ended")
    trial.add_argument("--company", required=True)
    trial.set_defaults(run=lambda a, s: _shift(a, s, "trial_ends_at"))
    period = sub.add_parser("period-ended")
    period.add_argument("--company", required=True)
    period.set_defaults(run=lambda a, s: _shift(a, s, "current_period_end"))
    tick = sub.add_parser("tick")
    tick.set_defaults(run=_tick)
    args = parser.parse_args(argv)
    bootstrap.load()
    args.run(args, _settings())
    return 0


if __name__ == "__main__":
    sys.exit(main())
