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
    assert modules == ["inventory", "purchasing", "sales", "retail", "crm"]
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
        "crm",
    ]
