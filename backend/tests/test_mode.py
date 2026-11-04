"""APP__MODE／APP__DEPLOYMENT 設定、資料庫模式標記與啟動檢查。"""

import uuid

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import Engine, text

from src.app import create_app
from src.config.settings import AppConfig, MailConfig, Settings
from src.platform.instance import check_instance

GOOD_SECRET = "s" * 32
SMTP_PASSWORD = "hunter2-secret"

# 會影響 Settings() 的環境變數；測試前全部清掉，避免開發機的設定混進來
_ENV_KEYS = (
    "APP__MODE",
    "APP__DEPLOYMENT",
    "APP__SECRET_KEY",
    "APP__PUBLIC_DEMO",
    "APP__AUTO_SETUP",
    "MAIL__BACKEND",
    "MAIL__PASSWORD",
    "APP__PUBLIC_URL",
    "MAIL__HOST",
    "MAIL__TLS",
)


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


def _prod_app(**overrides: object) -> dict[str, object]:
    base = {"mode": "production", "deployment": "self_hosted", "secret_key": GOOD_SECRET}
    return base | overrides


def test_default_mode_is_simulation(clean_env):
    settings = Settings(_env_file=None)
    assert settings.app.mode == "simulation"
    assert settings.app.deployment == "cloud"
    assert settings.app.secret_key is None
    assert settings.mail.backend == "disabled"


def test_production_accepts_complete_settings(clean_env):
    settings = Settings(_env_file=None, app=_prod_app())
    assert settings.app.mode == "production"
    assert settings.app.secret_key is not None
    assert settings.app.secret_key.get_secret_value() == GOOD_SECRET


def test_production_requires_secret_key(clean_env):
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None, app=_prod_app(secret_key=None))
    assert "APP__SECRET_KEY" in str(exc.value)
    assert "缺少" in str(exc.value)


def test_production_rejects_short_secret_key(clean_env):
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None, app=_prod_app(secret_key="s" * 31))
    assert "APP__SECRET_KEY" in str(exc.value)
    assert "長度不足" in str(exc.value)


@pytest.mark.parametrize("flag", ["public_demo", "auto_setup"])
def test_production_rejects_demo_flags(clean_env, flag):
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None, app=_prod_app(**{flag: True}))
    assert f"APP__{flag.upper()}" in str(exc.value)


def test_cloud_production_requires_mail(clean_env):
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None, app=_prod_app(deployment="cloud"), mail={"backend": "disabled"})
    assert "MAIL__BACKEND" in str(exc.value)

    smtp = MailConfig(backend="smtp", host="smtp.example.test", sender="noreply@example.test")
    settings = Settings(
        _env_file=None,
        app=_prod_app(deployment="cloud", public_url="https://erp.example.test"),
        mail=smtp,
    )
    assert settings.mail.backend == "smtp"


SMTP = {"backend": "smtp", "host": "smtp.example.test", "sender": "noreply@example.test"}


@pytest.mark.parametrize("deployment", ["cloud", "self_hosted"])
def test_production_smtp_requires_public_url(clean_env, deployment):
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None, app=_prod_app(deployment=deployment), mail=SMTP)
    assert "APP__PUBLIC_URL" in str(exc.value)


@pytest.mark.parametrize(
    "url",
    ["ftp://evil.example.test", "erp.example.test", "https:///no-host", "https://a.test/?x=1"],
)
def test_public_url_must_be_http_origin(clean_env, url):
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None, app=_prod_app(public_url=url), mail=SMTP)
    assert url not in str(exc.value)
    assert "APP__PUBLIC_URL" in str(exc.value)


def test_public_url_trailing_slash_trimmed(clean_env):
    settings = Settings(_env_file=None, app=_prod_app(public_url="https://erp.example.test/"))
    assert settings.app.public_url == "https://erp.example.test"


def test_public_url_optional_without_smtp(clean_env):
    settings = Settings(_env_file=None, app=_prod_app())
    assert settings.app.public_url is None


@pytest.mark.parametrize("host", ["smtp.example.test", "10.0.0.5"])
def test_cloud_rejects_plaintext_smtp(clean_env, host):
    with pytest.raises(ValidationError) as exc:
        Settings(
            _env_file=None,
            app=_prod_app(deployment="cloud", public_url="https://erp.example.test"),
            mail=SMTP | {"host": host, "tls": "none"},
        )
    assert "MAIL__TLS" in str(exc.value)
    assert host not in str(exc.value)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "mailpit"])
def test_cloud_plaintext_smtp_allowed_for_local_mailpit(clean_env, host):
    settings = Settings(
        _env_file=None,
        app=_prod_app(deployment="cloud", public_url="http://localhost:18081"),
        mail=SMTP | {"host": host, "port": 1025, "tls": "none"},
    )
    assert settings.mail.tls == "none"


def test_simulation_ignores_production_rules(clean_env):
    # 模擬模式不檢查金鑰與寄信，既有部署不受影響
    settings = Settings(_env_file=None, app={"public_demo": True, "auto_setup": True})
    assert settings.app.mode == "simulation"


@pytest.mark.parametrize(
    "env",
    [
        # 金鑰長度不足：錯誤在 app 欄位
        {"APP__MODE": "production", "APP__SECRET_KEY": "短短", "MAIL__PASSWORD": SMTP_PASSWORD},
        # 金鑰合格但雲端沒有寄信：錯誤在整份設定，輸入含 SMTP 密碼
        {
            "APP__MODE": "production",
            "APP__SECRET_KEY": "短短" * 20,
            "MAIL__BACKEND": "disabled",
            "MAIL__PASSWORD": SMTP_PASSWORD,
        },
        # 欄位型別錯誤也不能帶出同一層的機密
        {
            "APP__MODE": "production",
            "APP__SECRET_KEY": "短短",
            "APP__RATE_LIMIT_PER_MINUTE": "不是數字",
            "MAIL__PASSWORD": SMTP_PASSWORD,
        },
    ],
)
def test_settings_errors_hide_secret_values(clean_env, env):
    for key, value in env.items():
        clean_env.setenv(key, value)
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None)
    message = str(exc.value)
    assert "短短" not in message
    assert SMTP_PASSWORD not in message
    assert "input_value" not in message


def test_settings_errors_hide_secret_values_on_direct_construction():
    with pytest.raises(ValidationError) as exc:
        AppConfig(mode="production", secret_key="短短")
    assert "短短" not in str(exc.value)
    with pytest.raises(ValidationError) as exc:
        MailConfig(port="不是數字", password=SMTP_PASSWORD)
    assert SMTP_PASSWORD not in str(exc.value)


def _marker(engine: Engine) -> str | None:
    with engine.connect() as conn:
        return conn.execute(text("SELECT mode FROM app_instance WHERE id = 1")).scalar()


def _settings(mode: str) -> Settings:
    if mode == "production":
        return Settings.model_construct(app=AppConfig(**_prod_app()), mail=MailConfig())
    return Settings.model_construct(app=AppConfig(), mail=MailConfig())


def test_instance_marker_written_and_checked(prod_engine):
    assert _marker(prod_engine) is None
    check_instance(prod_engine, _settings("production"))
    assert _marker(prod_engine) == "production"

    # 再檢查一次不會改變標記
    check_instance(prod_engine, _settings("production"))
    assert _marker(prod_engine) == "production"

    with pytest.raises(RuntimeError) as exc:
        check_instance(prod_engine, _settings("simulation"))
    assert "不符" in str(exc.value)
    assert str(exc.value) == "此資料庫屬於 production 模式，與 APP__MODE=simulation 不符"
    assert _marker(prod_engine) == "production"


def test_unmarked_db_with_workspace_is_simulation(prod_engine):
    session_id = uuid.uuid4()
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO workspace_session (id, token_hash, csrf)"
                " VALUES (:id, repeat('a', 64), repeat('b', 64))"
            ),
            {"id": session_id},
        )
        conn.execute(
            text(
                "INSERT INTO workspace (session_id, generation_id, industry, company_name,"
                " modules, template_version)"
                " VALUES (:sid, 'g', 'retail', '舊資料', ARRAY['inventory'], 1)"
            ),
            {"sid": session_id},
        )

    with pytest.raises(RuntimeError) as exc:
        check_instance(prod_engine, _settings("production"))
    assert str(exc.value) == "此資料庫屬於 simulation 模式，與 APP__MODE=production 不符"
    assert _marker(prod_engine) == "simulation"

    # 模擬模式仍可照常使用這個資料庫
    check_instance(prod_engine, _settings("simulation"))


def test_simulation_startup_marks_database(client, db_engine):
    assert _marker(db_engine) == "simulation"


def test_production_app_refuses_simulation_database(client, make_client, db_engine):
    # 模擬模式的 app 啟動過（client）後，同一個資料庫改用正式模式啟動：lifespan 拒絕
    assert _marker(db_engine) == "simulation"
    with pytest.raises(RuntimeError, match="不符"):
        make_client(mode="production", deployment="self_hosted", secret_key=SecretStr(GOOD_SECRET))


def test_create_app_rechecks_production_rules(prod_settings):
    # model_copy 不會重跑 validator，create_app 必須再檢查一次
    bad_app = prod_settings.app.model_copy(update={"public_demo": True})
    with pytest.raises(ValueError, match="APP__PUBLIC_DEMO"):
        create_app(prod_settings.model_copy(update={"app": bad_app}))
    cloud_app = prod_settings.app.model_copy(update={"deployment": "cloud"})
    with pytest.raises(ValueError, match="MAIL__BACKEND"):
        create_app(prod_settings.model_copy(update={"app": cloud_app}))


def test_health_reports_mode_only_in_production(client, make_prod_client):
    simulated = client.get("/api/health").json()
    assert "mode" not in simulated
    assert "deployment" not in simulated

    prod = make_prod_client()
    body = prod.get("/api/health").json()
    assert body == {
        "name": simulated["name"],
        "version": simulated["version"],
        "simulation": False,
        "real_finance": False,
        "currency": "TWD",
        "mode": "production",
        "deployment": "self_hosted",
        "worker_ok": False,
    }


def test_make_prod_client_cloud_override(make_prod_client, outbox):
    smtp = MailConfig(backend="smtp", host="smtp.example.test", sender="noreply@example.test")
    client = make_prod_client(deployment="cloud", mail=smtp, public_url="https://erp.example.test")
    body = client.get("/api/health").json()
    assert body["deployment"] == "cloud"
    assert outbox == []
