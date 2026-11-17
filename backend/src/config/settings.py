from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# 正式模式的金鑰最短長度（字元）
SECRET_KEY_MIN_LENGTH = 32

# 所有設定模型都不把輸入值放進驗證錯誤：pydantic 預設會附上 input_value，
# 會把金鑰、SMTP 密碼等整包輸入印進日誌
_HIDE_INPUT = ConfigDict(hide_input_in_errors=True)


class AppConfig(BaseModel):
    model_config = _HIDE_INPUT

    # simulation：模擬幣的教學與展示；production：真實帳號與公司資料。預設維持現狀
    mode: Literal["simulation", "production"] = "simulation"
    # cloud：多租戶雲端版（有記帳事務所，必須能寄信）；self_hosted：單一公司自架
    deployment: Literal["cloud", "self_hosted"] = "cloud"
    # 正式模式必填，用來加密 TOTP 金鑰與簽署權杖
    secret_key: SecretStr | None = None
    # 對外網址（例如 `https://erp.example.com`），信件與命令列連結的開頭。
    # 正式模式寄信（MAIL__BACKEND=smtp）時必填；不從請求的 Host 推得，避免連結被指到別的網站
    public_url: str | None = None
    rate_limit_per_minute: int = 600
    # None 表示不限制紀錄數量
    record_limit: int | None = None
    # 寫入請求允許的 Origin；空清單時改用 X-Forwarded-* / Host 組出的 origin 比對
    allowed_origins: list[str] = []
    # true：公開展示模式，工作區 72 小時無存取即刪除
    public_demo: bool = False
    # true：新工作區自動以預設值完成初始設定
    auto_setup: bool = False
    default_industry: str = "retail"
    default_company: str = "星軌示範商店"
    # None 表示依產業預設啟用的模組
    default_modules: list[str] | None = None
    # 報表 PDF 的中文字型（Docker 映像安裝 fonts-arphic-uming）；檔案不存在時改用
    # reportlab 內建的 CID 字型 MSung-Light
    pdf_font: str = "/usr/share/fonts/truetype/arphic/uming.ttc"
    # 上傳檔案（例如原始憑證附件）的存放目錄；容器內掛 volume，不進資料庫也不進版控
    storage_dir: str = "/data/storage"

    @field_validator("public_url")
    @classmethod
    def _check_public_url(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return None
        parts = urlsplit(value.strip())
        if (
            parts.scheme not in ("http", "https")
            or not parts.netloc
            or parts.query
            or parts.fragment
        ):
            # 不帶入輸入值
            raise ValueError("APP__PUBLIC_URL 必須是含主機名稱的 http 或 https 網址")
        return value.strip().rstrip("/")

    @model_validator(mode="after")
    def _check_production(self) -> Self:
        check_production_app(self)
        return self


# 只在本機開發允許不加密的 SMTP（例如 Mailpit）
_LOCAL_MAIL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "mailpit"})


class MailConfig(BaseModel):
    model_config = _HIDE_INPUT

    backend: Literal["smtp", "disabled"] = "disabled"
    host: str = ""
    port: int = 587
    user: str = ""
    password: SecretStr = SecretStr("")
    sender: str = ""
    # starttls：伺服器必須支援 STARTTLS，否則拒絕寄出；ssl：直接以 TLS 連線（通常 465）；
    # none：不加密，只用於本機開發的 Mailpit，雲端正式模式只允許 localhost 或 mailpit
    tls: Literal["starttls", "ssl", "none"] = "starttls"


class DatabaseConfig(BaseModel):
    model_config = _HIDE_INPUT

    host: str = "localhost"
    port: int = 5432
    user: str = "erpcrm"
    # 只檢查型別，不做強度規則：密碼由部署環境決定，驗證錯誤也不應把值印進日誌
    password: str = ""
    name: str = "erpcrm"


def check_production_app(app: AppConfig) -> None:
    """正式模式不接受的 app 設定。訊息只說明「缺少」或「長度不足」，不印出任何設定值。"""
    if app.mode != "production":
        return
    if app.public_demo:
        raise ValueError("正式模式不能啟用 APP__PUBLIC_DEMO（公開展示會定期刪除資料）")
    if app.auto_setup:
        raise ValueError("正式模式不能啟用 APP__AUTO_SETUP（自動建立示範工作區）")
    if app.secret_key is None or not app.secret_key.get_secret_value():
        raise ValueError("正式模式缺少 APP__SECRET_KEY")
    if len(app.secret_key.get_secret_value()) < SECRET_KEY_MIN_LENGTH:
        raise ValueError(f"APP__SECRET_KEY 長度不足，至少需要 {SECRET_KEY_MIN_LENGTH} 字元")


def check_production_settings(app: AppConfig, mail: MailConfig) -> None:
    """跨區段的正式模式規則，也一併檢查 app 本身的規則。

    create_app 會再呼叫一次：`model_copy(update=...)` 不會重跑 validator。"""
    check_production_app(app)
    if app.mode != "production":
        return
    if app.deployment == "cloud" and mail.backend == "disabled":
        raise ValueError(
            "雲端正式模式必須能寄信（註冊驗證、重設密碼、邀請），MAIL__BACKEND 不能是 disabled"
        )
    if mail.backend == "smtp" and not app.public_url:
        raise ValueError("正式模式寄信時缺少 APP__PUBLIC_URL（信件連結的網址）")
    if (
        app.deployment == "cloud"
        and mail.backend == "smtp"
        and mail.tls == "none"
        and mail.host.strip().casefold() not in _LOCAL_MAIL_HOSTS
    ):
        raise ValueError("雲端正式模式的 MAIL__TLS 不能是 none（只允許 localhost 或 mailpit）")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        extra="ignore",
        hide_input_in_errors=True,
    )

    app: AppConfig = AppConfig()
    mail: MailConfig = MailConfig()
    database: DatabaseConfig = DatabaseConfig()

    @model_validator(mode="after")
    def _check_production(self) -> Self:
        check_production_settings(self.app, self.mail)
        return self
