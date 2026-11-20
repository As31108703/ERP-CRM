"""整合設定（子專案 5 Task 2）：雲端版不能讓 webhook 送到內部網路、測試替身主機受限、驗證訊息
不帶輸入值、模擬模式拒絕綠界物流的網址覆寫。"""

import logging

import pytest
from loguru import logger
from pydantic import SecretStr, ValidationError

from src.app import create_app
from src.config.settings import (
    AppConfig,
    IntegrationsConfig,
    Settings,
    check_integrations,
    check_simulation_env,
    integration_warnings,
)

MESSAGE = "APP__WEBHOOK_ALLOW_PRIVATE 只能用在自架版"


def test_allow_private_refused_in_cloud(test_settings: Settings):
    assert AppConfig().webhook_allow_private is False
    check_integrations(AppConfig(deployment="self_hosted", webhook_allow_private=True))
    check_integrations(AppConfig(deployment="cloud"))
    with pytest.raises(ValueError) as exc:
        check_integrations(AppConfig(deployment="cloud", webhook_allow_private=True))
    assert str(exc.value) == MESSAGE

    # Settings 的 validator 檢查
    with pytest.raises(ValidationError) as verr:
        Settings(app=AppConfig(deployment="cloud", webhook_allow_private=True))
    assert MESSAGE in str(verr.value)
    Settings(app=AppConfig(deployment="self_hosted", webhook_allow_private=True))

    # model_copy 略過 validator：create_app 再檢查一次（模擬模式的雲端版也一樣拒絕）
    app = test_settings.app.model_copy(
        update={"deployment": "cloud", "webhook_allow_private": True}
    )
    with pytest.raises(ValueError) as exc:
        create_app(test_settings.model_copy(update={"app": app}))
    assert str(exc.value) == MESSAGE


def test_allow_private_from_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP__DEPLOYMENT", "cloud")
    monkeypatch.setenv("APP__WEBHOOK_ALLOW_PRIVATE", "true")
    with pytest.raises(ValidationError) as exc:
        Settings()
    assert MESSAGE in str(exc.value)
    monkeypatch.setenv("APP__DEPLOYMENT", "self_hosted")
    assert Settings().app.webhook_allow_private is True


def test_override_hosts_restricted():
    defaults = IntegrationsConfig()
    assert defaults.ecpay_logistics_base_url_override is None
    assert defaults.webhook_stub_host is None
    assert defaults.egress_ip is None
    assert (defaults.hook_body_limit, defaults.hook_rate_per_minute) == (65536, 300)

    for url in ("http://ecpay-logistics-stub:8080", "http://localhost:9000/", "https://127.0.0.1"):
        assert IntegrationsConfig(
            ecpay_logistics_base_url_override=url
        ).ecpay_logistics_base_url_override
    assert (
        IntegrationsConfig(
            ecpay_logistics_base_url_override="http://ecpay-logistics-stub:8080/"
        ).ecpay_logistics_base_url_override
        == "http://ecpay-logistics-stub:8080"
    )
    for bad in (
        "https://evil.example.com",
        "ftp://localhost/x",
        "http://ecpay-logistics-stub.evil.example.com",
        "http://localhost@evil.example.com",
        "http://ecpay-stub:8080",
    ):
        with pytest.raises(ValidationError) as exc:
            IntegrationsConfig(ecpay_logistics_base_url_override=bad)
        text = str(exc.value)
        assert (
            "INTEGRATIONS__ECPAY_LOGISTICS_BASE_URL_OVERRIDE 只能指向本機的綠界物流測試替身" in text
        )
        assert "evil" not in text

    for host in ("website-stub", "Website-Stub", "localhost", "127.0.0.1"):
        assert IntegrationsConfig(webhook_stub_host=host).webhook_stub_host == host.casefold()
    for bad in ("other", "evil.example.com", "website-stub.evil.example.com"):
        with pytest.raises(ValidationError) as exc:
            IntegrationsConfig(webhook_stub_host=bad)
        assert "INTEGRATIONS__WEBHOOK_STUB_HOST" in str(exc.value)
        assert "evil" not in str(exc.value)

    assert IntegrationsConfig(egress_ip=" 203.0.113.7 ").egress_ip == "203.0.113.7"
    with pytest.raises(ValidationError) as exc:
        IntegrationsConfig(egress_ip="evil-host")
    assert "evil" not in str(exc.value)
    for field in ("hook_body_limit", "hook_rate_per_minute"):
        with pytest.raises(ValidationError):
            IntegrationsConfig(**{field: 0})


def test_integrations_from_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("INTEGRATIONS__WEBHOOK_STUB_HOST", "127.0.0.1")
    monkeypatch.setenv("INTEGRATIONS__HOOK_RATE_PER_MINUTE", "5")
    settings = Settings()
    assert settings.integrations.webhook_stub_host == "127.0.0.1"
    assert settings.integrations.hook_rate_per_minute == 5

    monkeypatch.setenv(
        "INTEGRATIONS__ECPAY_LOGISTICS_BASE_URL_OVERRIDE", "https://evil.example.com"
    )
    with pytest.raises(ValidationError) as exc:
        Settings()
    assert "evil" not in str(exc.value)


def test_simulation_rejects_ecpay_logistics_env():
    secret = "http://ecpay-logistics-stub:8080"
    with pytest.raises(ValueError) as exc:
        check_simulation_env(
            "simulation", {"INTEGRATIONS__ECPAY_LOGISTICS_BASE_URL_OVERRIDE": secret}
        )
    assert "INTEGRATIONS__ECPAY_LOGISTICS_BASE_URL_OVERRIDE" in str(exc.value)
    assert secret not in str(exc.value)
    # 其他整合設定在模擬模式可以用（沙盒 webhook 的替身主機、上限）
    check_simulation_env(
        "simulation",
        {"INTEGRATIONS__WEBHOOK_STUB_HOST": "website-stub", "INTEGRATIONS__HOOK_BODY_LIMIT": "1"},
    )
    check_simulation_env("production", {"INTEGRATIONS__ECPAY_LOGISTICS_BASE_URL_OVERRIDE": secret})


def test_secret_values_not_in_errors():
    # 同一個 Settings 有金鑰時，串接設定的驗證錯誤也不帶任何輸入值
    with pytest.raises(ValidationError) as exc:
        Settings(
            app=AppConfig(
                mode="production",
                deployment="self_hosted",
                secret_key=SecretStr("k" * 40),
            ),
            integrations={"webhook_stub_host": "evil.example.com", "egress_ip": "x"},
        )
    assert "evil" not in str(exc.value)
    assert "k" * 40 not in str(exc.value)


STUB_RULE = (
    "正式模式設定 INTEGRATIONS__WEBHOOK_STUB_HOST 時，必須同時開啟 APP__WEBHOOK_ALLOW_PRIVATE"
)


def test_stub_host_in_production_requires_allow_private(prod_settings: Settings):
    stub = IntegrationsConfig(webhook_stub_host="website-stub")
    # 模擬模式不需要（但只接受本機，見下一個測試）
    check_integrations(AppConfig(), IntegrationsConfig(webhook_stub_host="localhost"))
    with pytest.raises(ValueError) as exc:
        check_integrations(prod_settings.app, stub)
    assert STUB_RULE in str(exc.value)
    assert "website-stub" not in str(exc.value)
    allowed = prod_settings.app.model_copy(update={"webhook_allow_private": True})
    check_integrations(allowed, stub)
    check_integrations(prod_settings.app, IntegrationsConfig())

    # Settings 的 validator
    with pytest.raises(ValidationError) as verr:
        Settings(app=prod_settings.app, integrations=stub)
    assert STUB_RULE in str(verr.value)
    assert Settings(app=allowed, integrations=stub).integrations.webhook_stub_host == (
        "website-stub"
    )
    # model_copy 略過 validator：create_app 再檢查一次
    with pytest.raises(ValueError) as exc:
        create_app(prod_settings.model_copy(update={"integrations": stub}))
    assert STUB_RULE in str(exc.value)


SIM_STUB_RULE = "模擬模式的 INTEGRATIONS__WEBHOOK_STUB_HOST 只能是 localhost 或 127.0.0.1"


def test_stub_host_in_simulation_only_loopback(test_settings: Settings):
    """模擬模式的替身主機只限本機，公開試用站一律不接受（最終審查 M-3）。"""
    simulation = AppConfig()
    assert simulation.mode != "production"
    for host in ("localhost", "127.0.0.1"):
        check_integrations(simulation, IntegrationsConfig(webhook_stub_host=host))
    remote = IntegrationsConfig(webhook_stub_host="website-stub")
    with pytest.raises(ValueError) as exc:
        check_integrations(simulation, remote)
    assert SIM_STUB_RULE in str(exc.value)
    assert "website-stub" not in str(exc.value)
    demo = simulation.model_copy(update={"public_demo": True})
    with pytest.raises(ValueError) as exc:
        check_integrations(demo, IntegrationsConfig(webhook_stub_host="127.0.0.1"))
    assert "APP__PUBLIC_DEMO" in str(exc.value)
    assert "127.0.0.1" not in str(exc.value)
    # Settings 的 validator 與 create_app 的再檢查
    with pytest.raises(ValidationError) as verr:
        Settings(app=simulation, integrations=remote)
    assert SIM_STUB_RULE in str(verr.value)
    assert "website-stub" not in str(verr.value)
    with pytest.raises(ValueError) as exc:
        create_app(test_settings.model_copy(update={"integrations": remote}))
    assert SIM_STUB_RULE in str(exc.value)


def test_stub_host_startup_warning(test_settings: Settings):
    assert integration_warnings(test_settings) == []
    settings = test_settings.model_copy(
        update={"integrations": IntegrationsConfig(webhook_stub_host="127.0.0.1")}
    )
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(str(message)), level="WARNING")
    try:
        create_app(settings)
    finally:
        logger.remove(sink)
    joined = "\n".join(lines)
    assert "INTEGRATIONS__WEBHOOK_STUB_HOST" in joined
    assert "127.0.0.1" not in joined


def test_access_log_masks_hook_token():
    from src.core import logs

    logs.configure()
    access = logging.getLogger("uvicorn.access")
    assert sum(isinstance(f, logs.HookTokenFilter) for f in access.filters) == 1
    logs.configure()
    assert sum(isinstance(f, logs.HookTokenFilter) for f in access.filters) == 1

    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:5", "POST", "/api/hooks/ecpay_logistics/SECRETTOKEN?x=1", "1.1", 200),
        None,
    )
    assert access.filter(record)
    message = record.getMessage()
    assert "SECRETTOKEN" not in message
    # 查詢字串一律拿掉（可能含 email、權杖；子專案 6 Task 17）
    assert "/api/hooks/ecpay_logistics/*** " in message and "x=1" not in message
    assert logs.mask_hook_path("/api/v1/company") == "/api/v1/company"
    assert logs.mask_hook_path("/api/hooks/a/b/c") == "/api/hooks/a/***/c"
    # 沙盒選店連結的一次性權杖（GET 與 POST 同一個網址）
    cvs = "/api/open/v1/sandbox/cvs-map/MAPTOKEN"
    assert logs.mask_hook_path(cvs) == "/api/open/v1/sandbox/cvs-map/***"
    assert logs.mask_hook_path(f"{cvs}?a=1") == "/api/open/v1/sandbox/cvs-map/***?a=1"
    # 正式模式的選店連結（綠界電子地圖）與它的回傳網址
    assert logs.mask_hook_path("/api/hooks/cvs-map/MAPTOKEN") == "/api/hooks/cvs-map/***"
    assert (
        logs.mask_hook_path("/api/hooks/cvs-map/MAPTOKEN/reply") == "/api/hooks/cvs-map/***/reply"
    )
    for method in ("GET", "POST"):
        record = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            __file__,
            1,
            '%s - "%s %s HTTP/%s" %d',
            ("1.2.3.4:5", method, f"{cvs}?a=1", "1.1", 302),
            None,
        )
        assert access.filter(record)
        assert "MAPTOKEN" not in record.getMessage()
    assert logs.mask_hook_path("/api/open/v1/sandbox/orders/W1/simulate") == (
        "/api/open/v1/sandbox/orders/W1/simulate"
    )
