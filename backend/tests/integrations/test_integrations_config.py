"""整合設定（子專案 5 Task 2）：雲端版不能讓 webhook 送到內部網路、測試替身主機受限、驗證訊息
不帶輸入值、模擬模式拒絕綠界物流的網址覆寫。"""

import pytest
from pydantic import SecretStr, ValidationError

from src.app import create_app
from src.config.settings import (
    AppConfig,
    IntegrationsConfig,
    Settings,
    check_integrations,
    check_simulation_env,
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
    monkeypatch.setenv("INTEGRATIONS__WEBHOOK_STUB_HOST", "website-stub")
    monkeypatch.setenv("INTEGRATIONS__HOOK_RATE_PER_MINUTE", "5")
    settings = Settings()
    assert settings.integrations.webhook_stub_host == "website-stub"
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
