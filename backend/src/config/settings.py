import ipaddress
import uuid
from collections.abc import Iterable, Mapping
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# 正式模式的金鑰最短長度（字元）
SECRET_KEY_MIN_LENGTH = 32
# 備份加密金鑰的最短長度（字元）
BACKUP_KEY_MIN_LENGTH = 32

# 所有設定模型都不把輸入值放進驗證錯誤：pydantic 預設會附上 input_value，
# 會把金鑰、SMTP 密碼等整包輸入印進日誌
_HIDE_INPUT = ConfigDict(hide_input_in_errors=True)


class BillingConfig(BaseModel):
    """雲端版的訂閱與帳單（子專案 6 §5.5）。`operator_company_id` 是以自己名義開立訂閱費的營運公司；
    沒有設定時訂閱功能不啟用（新公司不進入試用、沒有方案限制，preflight R-6）。"""

    model_config = _HIDE_INPUT

    operator_company_id: uuid.UUID | None = None
    # 帳單上的繳費方式說明（例如我們的銀行帳戶），原樣印在帳單與帳單信
    bank_instructions: str = ""

    @field_validator("operator_company_id", mode="before")
    @classmethod
    def _blank_operator(cls, value: object) -> object:
        # 空字串（compose 的 `${X:-}`、.env 留空）視同沒有設定
        if isinstance(value, str):
            return value.strip() or None
        return value


class PlatformConfig(BaseModel):
    """平台管理後台（子專案 6 §5.5.7，只在雲端正式模式掛載）的存取限制。

    - `allowed_hosts`：非空時只接受這些網域（`Host` 標頭，不分大小寫；可帶埠號），其他一律
      404 `not_found`。建議用和客戶不同的子網域
      （`APP__PLATFORM__ALLOWED_HOSTS='["ops.example.com"]'`）；
    - `allowed_cidrs`：非空時只接受這些網段的用戶端 IP（`APP__PLATFORM__ALLOWED_CIDRS`），IP 取
      連線來源（反向代理後面由 uvicorn 的 `--proxy-headers --forwarded-allow-ips` 處理，不直接讀
      X-Forwarded-For）；
    - 兩者都空時平台路由一律 404（預設關閉；啟動時記一筆 error 等級的日誌），至少要設定一項；
      只設定一項時只檢查那一項。
    格式不符時拒絕啟動，訊息不帶入輸入值。"""

    model_config = _HIDE_INPUT

    allowed_hosts: list[str] = []
    allowed_cidrs: list[str] = []

    @field_validator("allowed_hosts")
    @classmethod
    def _check_hosts(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        for raw in value:
            host = raw.strip().casefold() if isinstance(raw, str) else ""
            if not host or any(c in host for c in "/@?#* \t"):
                # 不帶入輸入值
                raise ValueError(
                    "APP__PLATFORM__ALLOWED_HOSTS 只能列網域名稱（可帶埠號），不含網址開頭或路徑"
                )
            out.append(host)
        return out

    @field_validator("allowed_cidrs")
    @classmethod
    def _check_cidrs(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        for raw in value:
            try:
                out.append(str(ipaddress.ip_network(raw.strip(), strict=False)))
            except (ValueError, AttributeError):
                raise ValueError(
                    "APP__PLATFORM__ALLOWED_CIDRS 必須是 IP 網段（例如 10.0.0.0/8）"
                ) from None
        return out


def _backup_key(value: SecretStr, variable: str) -> SecretStr:
    """備份加密金鑰：去掉前後空白、檢查長度；錯誤訊息只有變數名稱，不印出內容。"""
    key = value.get_secret_value().strip()
    if len(key) < BACKUP_KEY_MIN_LENGTH:
        raise ValueError(
            f"{variable} 每一把金鑰至少要 {BACKUP_KEY_MIN_LENGTH} 個字元（建議隨機產生）"
        )
    return SecretStr(key)


class BackupConfig(BaseModel):
    """資料庫備份（子專案 6 §5.4.3、Task 18、preflight R-36），環境變數 `APP__BACKUP__*`：

    - `dir`：備份檔的目錄（容器內掛 volume）。自架版升級前的備份、每日備份（`daily/`）與每月
      保留的備份（`monthly/`）都在這裡；
    - `encryption_key`：有值時每日備份以 AES-256-GCM 加密（`.dump.enc`），不留明文。金鑰請另外
      保存：遺失就無法還原。空字串視同沒有設定；
    - `retention_days`：每日備份保留天數（預設 35）；
    - `monthly_keep`：每月 1 號的備份另外保留幾份（預設 12）；
    - `previous_keys`：換過加密金鑰時，舊的金鑰（`APP__BACKUP__PREVIOUS_KEYS`，JSON 陣列）。
      解密與還原演練會依備份檔頭的金鑰指紋找出對應的金鑰；舊備份都過了保留期限才移除。
    驗證錯誤不帶入輸入值。"""

    model_config = _HIDE_INPUT

    dir: str = "/backups"
    encryption_key: SecretStr | None = None
    retention_days: int = 35
    monthly_keep: int = 12
    previous_keys: list[SecretStr] = []

    @field_validator("encryption_key")
    @classmethod
    def _check_encryption_key(cls, value: SecretStr | None) -> SecretStr | None:
        # 只看是否為空與長度，不印出內容
        if value is None or not value.get_secret_value().strip():
            return None
        return _backup_key(value, "APP__BACKUP__ENCRYPTION_KEY")

    @field_validator("previous_keys")
    @classmethod
    def _check_previous_keys(cls, value: list[SecretStr]) -> list[SecretStr]:
        return [
            _backup_key(key, "APP__BACKUP__PREVIOUS_KEYS")
            for key in value
            if key.get_secret_value().strip()
        ]

    @field_validator("retention_days", "monthly_keep")
    @classmethod
    def _check_positive(cls, value: int) -> int:
        if value < 1:
            raise ValueError("APP__BACKUP__RETENTION_DAYS 與 APP__BACKUP__MONTHLY_KEEP 至少為 1")
        return value


class AppConfig(BaseModel):
    model_config = _HIDE_INPUT

    # simulation：模擬幣的教學與展示；production：真實帳號與公司資料。預設維持現狀
    mode: Literal["simulation", "production"] = "simulation"
    # cloud：多租戶雲端版（有記帳事務所，必須能寄信）；self_hosted：單一公司自架
    deployment: Literal["cloud", "self_hosted"] = "cloud"
    # 正式模式必填，用來加密 TOTP 金鑰、載具號碼、外部服務金鑰與 webhook 密鑰
    secret_key: SecretStr | None = None
    # 金鑰輪換（`python -m src.cli rotate-secret`）：換上新的 APP__SECRET_KEY 時，把舊的放進
    # `APP__SECRET_KEYS_PREVIOUS`（JSON 陣列，新的在前），解密與備用碼驗證會依序試這些舊金鑰；
    # 全部重新加密、使用者重新產生備用碼之後才移除。哪一把金鑰由金鑰本身的指紋判斷
    # （`secretbox.key_id`），不另外設定版本號
    secret_keys_previous: list[SecretStr] = []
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
    # true：webhook 可以送到私有網路、本機等內部位址（只限自架版，例如公司內網的官網）；
    # 雲端版開啟會拒絕啟動（見 check_integrations）
    webhook_allow_private: bool = False
    # 雲端版的訂閱與帳單（`APP__BILLING__OPERATOR_COMPANY_ID`、`APP__BILLING__BANK_INSTRUCTIONS`）
    billing: BillingConfig = BillingConfig()
    # 自架版的授權檔路徑（`APP__LICENSE_FILE`，子專案 6 §5.4.1）；也可以由老闆在「系統授權」頁
    # 上傳（存進資料庫）。兩者都有時取簽發時間較晚的一份
    license_file: str | None = None
    # 平台管理後台的網域與 IP 白名單
    # （`APP__PLATFORM__ALLOWED_HOSTS`、`APP__PLATFORM__ALLOWED_CIDRS`）
    platform: PlatformConfig = PlatformConfig()
    # 備份（`APP__BACKUP__DIR`、`APP__BACKUP__ENCRYPTION_KEY`、`APP__BACKUP__RETENTION_DAYS`、
    # `APP__BACKUP__MONTHLY_KEEP`）
    backup: BackupConfig = BackupConfig()
    # `GET /api/metrics` 的權杖（`APP__METRICS_TOKEN`，請求帶 `Authorization: Bearer …`）；
    # 沒有設定時監控指標一律 404（預設關閉）
    metrics_token: SecretStr | None = None
    # 錯誤日誌的目錄（`APP__LOG_DIR`）：有值時 ERROR 以上另外寫進 `errors-YYYY-MM-DD.jsonl`，
    # 保留 7 天；沒有設定時只寫 stdout
    log_dir: str | None = None

    @field_validator("metrics_token")
    @classmethod
    def _check_metrics_token(cls, value: SecretStr | None) -> SecretStr | None:
        # 空字串（compose 的 `${X:-}`）視同沒有設定；只看是否為空，不檢查也不印出內容
        if value is None or not value.get_secret_value().strip():
            return None
        return SecretStr(value.get_secret_value().strip())

    @field_validator("log_dir")
    @classmethod
    def _check_log_dir(cls, value: str | None) -> str | None:
        return value.strip() or None if value is not None else None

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


# 綠界網址覆寫只能指向本機的測試替身（整合測試與 compose 的 ecpay-stub 服務）
_ECPAY_STUB_HOSTS = frozenset({"localhost", "127.0.0.1", "ecpay-stub"})


class EInvoiceConfig(BaseModel):
    model_config = _HIDE_INPUT

    # 只給整合測試把綠界網址換成本機替身；正式部署不設定
    ecpay_base_url_override: str | None = None
    # 外送 HTTP 請求的逾時（秒）
    http_timeout_seconds: int = 20

    @field_validator("ecpay_base_url_override")
    @classmethod
    def _check_override(cls, value: str | None) -> str | None:
        if value is None or value.strip() == "":
            return None
        try:
            parts = urlsplit(value.strip())
            scheme, host = parts.scheme, (parts.hostname or "").casefold()
        except ValueError:
            scheme, host = "", ""
        if scheme not in ("http", "https") or host not in _ECPAY_STUB_HOSTS:
            # 不帶入輸入值
            raise ValueError("EINVOICE__ECPAY_BASE_URL_OVERRIDE 只能指向本機的綠界測試替身")
        return value.strip().rstrip("/")

    @field_validator("http_timeout_seconds")
    @classmethod
    def _check_timeout(cls, value: int) -> int:
        if value < 1:
            raise ValueError("EINVOICE__HTTP_TIMEOUT_SECONDS 至少 1 秒")
        return value


# 綠界物流網址覆寫只能指向本機的測試替身（整合測試與 e2e 的 ecpay-logistics-stub）
_ECPAY_LOGISTICS_STUB_HOSTS = frozenset({"localhost", "127.0.0.1", "ecpay-logistics-stub"})
# webhook 測試替身（假官網接收器）的主機：容器名稱或在主機上執行的 e2e 替身
_WEBHOOK_STUB_HOSTS = frozenset({"website-stub", "localhost", "127.0.0.1"})
# 模擬模式只接受本機（e2e 的模擬模式後端在主機上單獨啟動）
_LOOPBACK_STUB_HOSTS = frozenset({"localhost", "127.0.0.1"})


class IntegrationsConfig(BaseModel):
    """通路與物流串接（子專案 5）。驗證訊息只說明規則，不帶入輸入值。"""

    model_config = _HIDE_INPUT

    # 只給測試把綠界物流網址換成本機替身；正式部署不設定
    ecpay_logistics_base_url_override: str | None = None
    # 只給測試：這個主機名稱的 webhook 不受 SSRF 位址限制（官網測試替身）；正式部署不設定
    webhook_stub_host: str | None = None
    # 固定對外 IP，只用於畫面顯示（請平台把這個 IP 加進白名單）
    egress_ip: str | None = None
    # 進站通知（`/api/hooks/…`）的本文上限（位元組）
    hook_body_limit: int = 65536
    # 每個（來源、路由碼）每分鐘最多幾次進站通知
    hook_rate_per_minute: int = 300

    @field_validator("ecpay_logistics_base_url_override")
    @classmethod
    def _check_override(cls, value: str | None) -> str | None:
        if value is None or value.strip() == "":
            return None
        try:
            parts = urlsplit(value.strip())
            scheme, host = parts.scheme, (parts.hostname or "").casefold()
        except ValueError:
            scheme, host = "", ""
        if scheme not in ("http", "https") or host not in _ECPAY_LOGISTICS_STUB_HOSTS:
            # 不帶入輸入值
            raise ValueError(
                "INTEGRATIONS__ECPAY_LOGISTICS_BASE_URL_OVERRIDE 只能指向本機的綠界物流測試替身"
            )
        return value.strip().rstrip("/")

    @field_validator("webhook_stub_host")
    @classmethod
    def _check_stub_host(cls, value: str | None) -> str | None:
        if value is None or value.strip() == "":
            return None
        host = value.strip().casefold()
        if host not in _WEBHOOK_STUB_HOSTS:
            raise ValueError(
                "INTEGRATIONS__WEBHOOK_STUB_HOST 只能是官網測試替身"
                "（website-stub、localhost 或 127.0.0.1）"
            )
        return host

    @field_validator("egress_ip")
    @classmethod
    def _check_egress_ip(cls, value: str | None) -> str | None:
        if value is None or value.strip() == "":
            return None
        try:
            return str(ipaddress.ip_address(value.strip()))
        except ValueError:
            raise ValueError("INTEGRATIONS__EGRESS_IP 必須是 IP 位址") from None

    @field_validator("hook_body_limit", "hook_rate_per_minute")
    @classmethod
    def _check_positive(cls, value: int) -> int:
        if value < 1:
            raise ValueError("INTEGRATIONS__HOOK_BODY_LIMIT 與 HOOK_RATE_PER_MINUTE 至少是 1")
        return value


# 模擬模式不接受的環境變數字首（比對前一律轉小寫）：電子發票設定與綠界金鑰相關的變數
# （含綠界物流的網址覆寫 `INTEGRATIONS__ECPAY_LOGISTICS_*`）
_SIMULATION_FORBIDDEN_PREFIXES = ("einvoice__", "ecpay", "integrations__ecpay")


def check_simulation_env(
    mode: str, environ: Mapping[str, str], *, loaded: Iterable[str] = ()
) -> None:
    """模擬模式不能帶加值中心相關的環境變數（`EINVOICE__*`、`ECPAY*`，不分大小寫），
    避免教學環境拿到真實金鑰或對外網址。訊息只列變數名稱，不印出值。

    `loaded` 是設定實際載入的區段（`settings.model_fields_set`）：`.env` 檔、secrets 目錄
    等來源不會進 `os.environ`，有 `einvoice` 區段就一樣拒絕。"""
    if mode == "production":
        return
    names = sorted(
        name for name in environ if name.casefold().startswith(_SIMULATION_FORBIDDEN_PREFIXES)
    )
    if names:
        raise ValueError("模擬模式不能設定電子發票或綠界相關的環境變數：" + "、".join(names))
    if "einvoice" in set(loaded):
        raise ValueError("模擬模式不能設定電子發票相關的設定（EINVOICE__*，例如 .env 檔）")


def check_production_app(app: AppConfig) -> None:
    """正式模式不接受的 app 設定（舊金鑰的規則兩種模式都檢查）。訊息只說明「缺少」或「長度不足」，
    不印出任何設定值。"""
    check_previous_keys(app)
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


def check_previous_keys(app: AppConfig) -> None:
    """舊金鑰的規則（兩種模式都檢查）。訊息只說明第幾把有什麼問題，不印出任何金鑰。"""
    current = app.secret_key.get_secret_value() if app.secret_key is not None else ""
    seen: set[str] = {current} if current else set()
    for index, key in enumerate(app.secret_keys_previous, start=1):
        value = key.get_secret_value()
        if len(value) < SECRET_KEY_MIN_LENGTH:
            raise ValueError(
                f"APP__SECRET_KEYS_PREVIOUS 第 {index} 把長度不足，"
                f"至少需要 {SECRET_KEY_MIN_LENGTH} 字元"
            )
        if value in seen:
            raise ValueError(
                f"APP__SECRET_KEYS_PREVIOUS 第 {index} 把與目前的金鑰或前面的舊金鑰相同"
            )
        seen.add(value)


def check_integrations(app: AppConfig, integrations: IntegrationsConfig | None = None) -> None:
    """串接設定的部署規則（兩種模式都檢查）。create_app 與背景工作程序會再呼叫一次：
    `model_copy(update=...)` 不會重跑 validator。訊息只列變數名稱，不印出值。"""
    if app.deployment == "cloud" and app.webhook_allow_private:
        raise ValueError("APP__WEBHOOK_ALLOW_PRIVATE 只能用在自架版")
    if (
        app.mode == "production"
        and integrations is not None
        and integrations.webhook_stub_host is not None
        and not app.webhook_allow_private
    ):
        # 替身主機的 webhook 不受內部位址限制；正式模式只在明確允許內部位址的自架版測試環境使用
        raise ValueError(
            "正式模式設定 INTEGRATIONS__WEBHOOK_STUB_HOST 時，必須同時開啟 "
            "APP__WEBHOOK_ALLOW_PRIVATE（只限自架版的測試環境）"
        )
    if (
        app.mode != "production"
        and integrations is not None
        and integrations.webhook_stub_host is not None
    ):
        # 模擬模式（教學、公開展示）任何訪客都能登記沙盒端點：替身主機只限本機上單獨啟動的
        # e2e 後端（localhost、127.0.0.1），公開試用站一律不接受（最終審查 M-3）
        if integrations.webhook_stub_host not in _LOOPBACK_STUB_HOSTS:
            raise ValueError(
                "模擬模式的 INTEGRATIONS__WEBHOOK_STUB_HOST 只能是 localhost 或 127.0.0.1"
                "（只限在本機執行的 e2e 測試）"
            )
        if app.public_demo:
            raise ValueError(
                "公開試用模式（APP__PUBLIC_DEMO）不能設定 INTEGRATIONS__WEBHOOK_STUB_HOST"
            )


def integration_warnings(settings: "Settings") -> list[str]:
    """啟動時要記在日誌的提醒（只有變數名稱，不含設定值）。"""
    warnings: list[str] = []
    if settings.integrations.webhook_stub_host is not None:
        warnings.append(
            "已設定 INTEGRATIONS__WEBHOOK_STUB_HOST：送往測試替身主機的 webhook 不受內部位址限制，"
            "只能用在測試環境"
        )
    return warnings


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
    einvoice: EInvoiceConfig = EInvoiceConfig()
    integrations: IntegrationsConfig = IntegrationsConfig()

    @model_validator(mode="after")
    def _check_production(self) -> Self:
        check_production_settings(self.app, self.mail)
        check_integrations(self.app, self.integrations)
        return self
