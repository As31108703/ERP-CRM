"""會計設定：每家啟用 `accounting` 的公司一列（`acc_company_setting`）。

- `coa_template`：科目表範本。依建立公司當月（台北時間，與開帳日同一規則）的年度選定：
  2027 年（含）以前為 `tw-112`（112 年度及以後適用的商業會計項目表），2028 年起為 `tw-117`；
  之後不自動變更，也不能經 API 修改。
- `fiscal_start_month`：會計年度從哪個月 1 號開始，共 12 個月；預設 1 月（商業會計法第 6 條）。
  會計年度以最後一個月所在的西元年表示，例如 7 月制的 2026-07-01～2027-06-30 是 2027 年度。
- `vat_cycle`：營業稅申報週期，`bimonthly`（每兩個月一期）或 `monthly`（零稅率營業人申請按月）。
- `require_review_before_close`：月結前傳票必須經記帳士確認。
- `opening_skipped`：期初餘額選擇「從今天開始，沒有期初餘額」（由期初的命令設定）。
- 營業稅申報人資料（`VAT_FILER_FIELDS`，Task 19）：稅籍編號、縣市別、自行或委任申報、申報人
  身分證統一編號、姓名、電話、代理申報人登錄字號；401 申報書檔與進銷項媒體檔的表頭用。

設定列由 `module` 登記的建立公司掛鉤寫入（`create_for_company`），與建立公司同一個交易。
"""

import uuid
from datetime import date, datetime, timedelta

from sqlalchemy import Column, DateTime, SmallInteger, text
from sqlmodel import Field, Session, SQLModel

from src.modules.erp.common.settings import month_start
from src.platform import audit
from src.platform.context import WorkspaceRow

TW_112 = "tw-112"
TW_117 = "tw-117"
# 範本的白話名稱（官方表的版本名稱）
COA_TEMPLATE_LABELS = {
    TW_112: "商業會計項目表（112 年度及以後適用）",
    TW_117: "商業會計項目表（117 年度及以後適用）",
}
# 2028 年（民國 117 年）起開始的公司用 117 年度版
TW_117_FROM_YEAR = 2028

BIMONTHLY = "bimonthly"
MONTHLY = "monthly"
VAT_CYCLE_LABELS = {
    BIMONTHLY: "每兩個月申報一次",
    MONTHLY: "每個月申報一次（零稅率營業人申請按月申報）",
}


# 401 的「自行或委任申報註記」（作業要點第十九點：1 本事業或關係企業職員申報、2 依法得執行
# 報稅業務者申報）
FILER_SELF = "1"
FILER_AGENT = "2"
VAT_FILER_MODE_LABELS = {
    FILER_SELF: "自行申報（公司或關係企業的職員）",
    FILER_AGENT: "委任申報（會計師、記帳士等）",
}
# 營業稅申報人資料的欄位（401 申報書檔與媒體檔的表頭；都可以空白）
VAT_FILER_FIELDS = (
    "vat_tax_registration_no",
    "vat_county_code",
    "vat_filer_mode",
    "vat_filer_id",
    "vat_filer_name",
    "vat_filer_phone_area",
    "vat_filer_phone",
    "vat_filer_phone_ext",
    "vat_agent_registration_no",
)


class AccSettingRow(SQLModel, table=True):
    __tablename__ = "acc_company_setting"

    company_id: uuid.UUID = Field(primary_key=True)
    coa_template: str
    fiscal_start_month: int = Field(default=1, sa_column=Column(SmallInteger, nullable=False))
    vat_cycle: str = BIMONTHLY
    require_review_before_close: bool = False
    opening_skipped: bool = False
    vat_tax_registration_no: str | None = None
    vat_county_code: str | None = None
    vat_filer_mode: str | None = None
    vat_filer_id: str | None = None
    vat_filer_name: str | None = None
    vat_filer_phone_area: str | None = None
    vat_filer_phone: str | None = None
    vat_filer_phone_ext: str | None = None
    vat_agent_registration_no: str | None = None
    row_version: int = 1
    updated_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


# 稽核紀錄記錄這些欄位的前後值；目標名詞給「操作紀錄」的句子用
audit.register_table(
    AccSettingRow.__tablename__,
    # 申報人的身分證統一編號與電話不記前後值（個人資料）
    (
        "fiscal_start_month",
        "vat_cycle",
        "require_review_before_close",
        "opening_skipped",
        "vat_tax_registration_no",
        "vat_county_code",
        "vat_filer_mode",
    ),
)
audit.register_target("accounting_setting", "會計設定")


def coa_template_for(now: datetime) -> str:
    """建立公司時的科目表範本：依建立當月（台北時間）的年度。"""
    return TW_117 if month_start(now).year >= TW_117_FROM_YEAR else TW_112


def create_for_company(db: Session, company: WorkspaceRow, now: datetime) -> None:
    """寫入公司的會計設定（建立公司的掛鉤呼叫，與建立公司同一個交易）。"""
    db.add(
        AccSettingRow(
            company_id=company.id,
            coa_template=coa_template_for(now),
            fiscal_start_month=1,
            vat_cycle=BIMONTHLY,
            require_review_before_close=False,
            opening_skipped=False,
            row_version=1,
            updated_at=now,
        )
    )


def _key(company_id: uuid.UUID | str) -> uuid.UUID:
    return company_id if isinstance(company_id, uuid.UUID) else uuid.UUID(company_id)


def get(db: Session, company_id: uuid.UUID | str) -> AccSettingRow:
    """公司的會計設定。啟用 accounting 的公司建立時都有這一列，沒有時是程式錯誤。"""
    row = db.get(AccSettingRow, _key(company_id))
    if row is None:
        raise RuntimeError("公司沒有會計設定（acc_company_setting）")
    return row


def _fiscal_year(start_month: int, d: date) -> int:
    start_year = d.year if d.month >= start_month else d.year - 1
    return start_year if start_month == 1 else start_year + 1


def _year_range(start_month: int, fiscal_year: int) -> tuple[date, date]:
    start_year = fiscal_year if start_month == 1 else fiscal_year - 1
    start = date(start_year, start_month, 1)
    next_start = date(start_year + 1, start_month, 1)
    return start, next_start - timedelta(days=1)


def fiscal_year_of(db: Session, company_id: uuid.UUID | str, d: date) -> int:
    """`d` 所屬的會計年度，以年度最後一個月所在的西元年表示。"""
    return _fiscal_year(get(db, company_id).fiscal_start_month, d)


def year_range(db: Session, company_id: uuid.UUID | str, fiscal_year: int) -> tuple[date, date]:
    """會計年度的第一天與最後一天。"""
    return _year_range(get(db, company_id).fiscal_start_month, fiscal_year)


def has_posted_vouchers(db: Session, company_id: uuid.UUID) -> bool:
    """公司是否已有過帳的傳票（草稿與作廢的草稿不算）。

    已沖回的開帳傳票與它的沖回傳票不算（兩張互相抵銷、期初餘額回到草稿）：沖回開帳傳票後，
    還沒有其他過帳的單據或傳票時，開帳日與會計年度開始月份仍可以修改，不會因為過帳過一次開帳傳票
    就被鎖住。"""
    return db.execute(
        text(
            "SELECT EXISTS (SELECT 1 FROM acc_voucher WHERE company_id = :c AND status = 'posted'"
            " AND NOT (source_kind = 'opening'"
            " AND (reversed_by_voucher_id IS NOT NULL OR reverses_voucher_id IS NOT NULL)))"
        ),
        {"c": company_id},
    ).scalar_one()


def has_filed_vat_period(db: Session, company_id: uuid.UUID) -> bool:
    """公司是否已有申報過的營業稅期（`acc_vat_period.status = 'filed'`）；有的話申報週期不能再改
    （`vat_cycle_locked`）。"""
    return db.execute(
        text(
            "SELECT EXISTS (SELECT 1 FROM acc_vat_period"
            " WHERE company_id = :c AND status = 'filed')"
        ),
        {"c": company_id},
    ).scalar_one()


def discard_unfiled_vat_periods(db: Session, company_id: uuid.UUID) -> None:
    """申報週期改了：還沒申報的期別（準備完成的計算結果）依舊週期計算，刪掉後依新週期重新準備。"""
    db.execute(
        text("DELETE FROM acc_vat_period WHERE company_id = :c AND status <> 'filed'"),
        {"c": company_id},
    )
