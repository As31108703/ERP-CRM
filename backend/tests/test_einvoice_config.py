"""電子發票設定（子專案 4 §5.3、§8）：綠界網址覆寫只能指向本機替身、模擬模式拒絕相關環境變數、
命令的唯讀旗標預設值。"""

import pytest
from pydantic import ValidationError

from src.app import create_app
from src.config.settings import EInvoiceConfig, Settings, check_simulation_env
from src.platform.commands import Command


def test_override_host_restricted():
    for url in ("http://ecpay-stub:8080", "http://localhost:9000/", "https://127.0.0.1"):
        assert EInvoiceConfig(ecpay_base_url_override=url).ecpay_base_url_override
    assert EInvoiceConfig().ecpay_base_url_override is None
    assert EInvoiceConfig().http_timeout_seconds == 20

    for bad in (
        "https://evil.example.com",
        "ftp://localhost/x",
        "http://ecpay-stub.evil.example.com",
        "http://localhost@evil.example.com",
    ):
        with pytest.raises(ValidationError) as exc:
            EInvoiceConfig(ecpay_base_url_override=bad)
        text = str(exc.value)
        assert "只能指向本機的綠界測試替身" in text
        assert "evil" not in text


def test_override_from_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("EINVOICE__ECPAY_BASE_URL_OVERRIDE", "http://ecpay-stub:8080")
    monkeypatch.setenv("EINVOICE__HTTP_TIMEOUT_SECONDS", "7")
    settings = Settings()
    assert settings.einvoice.ecpay_base_url_override == "http://ecpay-stub:8080"
    assert settings.einvoice.http_timeout_seconds == 7

    monkeypatch.setenv("EINVOICE__ECPAY_BASE_URL_OVERRIDE", "https://evil.example.com/x")
    with pytest.raises(ValidationError) as exc:
        Settings()
    assert "evil" not in str(exc.value)


def test_simulation_rejects_einvoice_env():
    with pytest.raises(ValueError) as exc:
        check_simulation_env("simulation", {"EINVOICE__X": "secret-value", "PATH": "/bin"})
    assert "EINVOICE__X" in str(exc.value)
    assert "secret-value" not in str(exc.value)
    assert "PATH" not in str(exc.value)

    # 不分大小寫；ECPAY 開頭的任何名稱都算
    with pytest.raises(ValueError) as exc:
        check_simulation_env("simulation", {"ecpay_hash_key": "HK_TEST_1234567"})
    assert "ecpay_hash_key" in str(exc.value)
    assert "HK_TEST_1234567" not in str(exc.value)

    check_simulation_env("production", {"EINVOICE__X": "secret-value", "ECPAY_KEY": "v"})
    check_simulation_env("simulation", {"PATH": "/bin", "MY_EINVOICE__X": "v"})


def test_create_app_refuses_simulation_env(
    monkeypatch: pytest.MonkeyPatch, test_settings: Settings
):
    monkeypatch.setenv("ECPAY_HASH_IV", "IV_TEST_7654321")
    with pytest.raises(ValueError) as exc:
        create_app(test_settings)
    assert "ECPAY_HASH_IV" in str(exc.value)
    assert "IV_TEST_7654321" not in str(exc.value)


def test_command_read_only_flag_default():
    assert Command("a.b", "x:read", "update").allowed_when_read_only is False
    assert Command("a.b", "x:read", "update", allowed_when_read_only=True).allowed_when_read_only


def test_simulation_rejects_einvoice_from_env_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path, test_settings: Settings
):
    """`.env` 檔的 EINVOICE__ 設定不會進 os.environ，以實際載入的設定區段一樣擋下。"""
    (tmp_path / ".env").write_text(
        "EINVOICE__ECPAY_BASE_URL_OVERRIDE=http://ecpay-stub:8080\n", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    settings = Settings()
    assert "einvoice" in settings.model_fields_set
    with pytest.raises(ValueError) as exc:
        check_simulation_env("simulation", {}, loaded=settings.model_fields_set)
    assert "ecpay-stub" not in str(exc.value) and "EINVOICE__" in str(exc.value)
    with pytest.raises(ValueError):
        create_app(settings)
    # 正式模式、或沒有 einvoice 區段時不擋
    check_simulation_env("production", {}, loaded=settings.model_fields_set)
    check_simulation_env("simulation", {}, loaded=test_settings.model_fields_set)
