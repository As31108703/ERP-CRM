"""所有入口（API、命令列，之後的背景工作程序）都經由 `src.bootstrap` 登記模組。

命令列的 create-owner 若沒有匯入正式版模組，建立公司的掛鉤與正式版模組登錄都是空的：
公司沒有開帳日、啟用模組是空清單，之後每個單據日期檢查都會失敗。
"""

import os
import subprocess
import sys

from sqlalchemy import Engine, text

from src.config.settings import Settings
from tests.conftest import BACKEND_DIR, TEST_SECRET_KEY

PASSWORD = "correct horse battery"


def _env(settings: Settings) -> dict[str, str]:
    db = settings.database
    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("APP__", "DATABASE__", "MAIL__"))
    }
    env.update(
        {
            "APP__MODE": "production",
            "APP__DEPLOYMENT": "self_hosted",
            "APP__SECRET_KEY": TEST_SECRET_KEY,
            "MAIL__BACKEND": "disabled",
            "DATABASE__HOST": db.host,
            "DATABASE__PORT": str(db.port),
            "DATABASE__USER": db.user,
            "DATABASE__PASSWORD": db.password,
            "DATABASE__NAME": db.name,
        }
    )
    return env


def test_cli_create_owner_registers_erp(prod_settings: Settings, prod_engine: Engine):
    argv = [
        sys.executable,
        "-m",
        "src.cli",
        "create-owner",
        "--email",
        "boss@example.com",
        "--name",
        "老闆",
        "--company",
        "甲公司",
        "--tax-id",
        "22099131",
    ]
    done = subprocess.run(
        argv,
        cwd=BACKEND_DIR,
        env=_env(prod_settings),
        input=PASSWORD + "\n",
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    with prod_engine.connect() as conn:
        company_id, modules = conn.execute(
            text("SELECT id, modules FROM workspace WHERE tax_id = '22099131'")
        ).one()
        opening = conn.execute(
            text("SELECT opening_date FROM erp_company_setting WHERE company_id = :c"),
            {"c": company_id},
        ).scalar_one_or_none()
    assert modules == [
        "inventory",
        "purchasing",
        "sales",
        "retail",
        "crm",
        "accounting",
        "einvoice",
        "channels",
        "logistics",
        "developer",
        "settlement_inbox",
    ]
    assert opening is not None and opening.day == 1


def test_bootstrap_registers_everything():
    from src import bootstrap
    from src.modules.company import hooks
    from src.platform import registry

    bootstrap.load()
    assert "erp.settings" in hooks._HOOKS
    assert registry.production_ready_modules() == [
        "inventory",
        "purchasing",
        "sales",
        "retail",
        "manufacturing",
        "crm",
        "accounting",
        "einvoice",
        "channels",
        "logistics",
        "developer",
        "settlement_inbox",
    ]


_SNAPSHOT = """
import json, sys
from src.platform import audit, commands, events, jobs, registry
from src.modules.company import hooks
from src.modules.erp import date_guard
{setup}
print(json.dumps({{
    "commands": [[m, repr(c)] for m, c in commands.all_commands()],
    "simulation": [s.name for s in registry.all_specs("simulation")],
    "production": [s.name for s in registry.all_specs(registry.PRODUCTION)],
    "finals": sorted(registry._FINALS),
    "hooks": sorted(hooks._HOOKS),
    "targets": sorted(audit._TARGETS.items()),
    "tables": sorted(audit._TABLES),
    "date_guard": list(date_guard._CHECKS),
    "job_kinds": sorted(jobs.registered_kinds()),
    "schedules": sorted(jobs.scheduled_kinds()),
    "consumers": sorted(events.consumers()),
}}, ensure_ascii=False))
"""


def _snapshot(setup: str, settings: Settings) -> str:
    done = subprocess.run(
        [sys.executable, "-c", _SNAPSHOT.format(setup=setup)],
        cwd=BACKEND_DIR,
        env=_env(settings),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    # create_app 的啟動日誌（Task 17 起是 stdout 的 JSON 行）不算登記內容：只取最後一行的快照
    return done.stdout.strip().splitlines()[-1]


def test_load_alone_equals_create_app(prod_settings: Settings):
    """只呼叫 `bootstrap.load()` 的入口（命令列、背景工作程序）與 API 登記的內容完全相同：
    `app.py` 自己匯入的模組沒有任何一個是 `load()` 漏掉的。"""
    alone = _snapshot("from src import bootstrap; bootstrap.load()", prod_settings)
    via_app = _snapshot("from src.app import create_app; create_app()", prod_settings)
    assert alone == via_app
    assert '"erp.settings"' in alone


def test_bootstrap_discovers_every_module():
    """`load()` 以套件結構自動找出所有模組，不靠手寫清單。"""
    import pkgutil
    import sys as _sys

    import src.modules
    from src import bootstrap

    bootstrap.load()
    names = [m.name for m in pkgutil.walk_packages(src.modules.__path__, "src.modules.")]
    assert names and all(name in _sys.modules for name in names)
    assert not hasattr(bootstrap, "MODULES")


def test_worker_calls_load(monkeypatch):
    from src import bootstrap, worker

    called: list[bool] = []
    monkeypatch.setattr(bootstrap, "load", lambda: called.append(True))

    class Stop(Exception):
        pass

    def stop(*_a, **_k):
        raise Stop

    monkeypatch.setattr(worker, "Settings", stop)
    try:
        worker.main()
    except Stop:
        pass
    assert called == [True]
