"""停止利用並遮蔽（子專案 6 Task 20；命令 `privacy.erase_subject`，類型 `pii_erase`）。

`{request_id, key_kind, key_value}`：請求要未結案，查找鍵要是建立請求時的當事人。
- `crm` 類命中（客戶、聯絡人、交易資料的地址、會員、匯入的原始資料）：個資欄位（姓名、電話、
  email、地址、載具）立即覆寫為 `ERASED` 並封存紀錄（id 與非個資欄位保留），由擁有資料的模組的
  `erase` 執行（經命令管線的 ORM，稽核只記「已變更」）；
- `voucher`／`book` 類（訂單、出貨單、發票請求、發票、平台訂單）：內容不改，寫 `pii_restriction`
  （限制顯示）與 `pii_retention`（`clear_after = retention.clear_after(單據日期)`，保存期滿由
  `privacy.retention_sweeper` 清除）；
- 結果寫回請求的 `result_note`（例「已遮蔽 3 筆客戶關係資料；5 張帳務單據依法保留至
  2036/12/31，期間只有老闆、會計、記帳士查帳時看得到」）。稽核紀錄不處理（個資欄位只記「已變更」）。
"""

from datetime import date
from typing import Any

from sqlalchemy import text

from src.modules.privacy import requests, retention, sources
from src.modules.privacy.entity import PiiRetentionRow
from src.platform import audit
from src.platform.context import CommandContext

ERASE = "privacy.erase_subject"
ERASED = retention.ERASED

_RESTRICT = text(
    "INSERT INTO pii_restriction (company_id, target_table, target_id, request_id, created_at) "
    "VALUES (:c, :t, :i, :r, :now) ON CONFLICT DO NOTHING"
)
_RETAINED = text(
    "SELECT 1 FROM pii_retention WHERE company_id = :c AND target_table = :t AND target_id = :i "
    "AND cleared_at IS NULL AND columns = :cols AND json_keys = :keys"
)


def ymd(day: date) -> str:
    """畫面上的日期（`2036/12/31`）。"""
    return f"{day.year}/{day.month}/{day.day}"


def result_sentence(erased: int, retained: int, until: date | None) -> str:
    if erased == 0 and retained == 0:
        return "沒有找到這個人的資料"
    head = f"已遮蔽 {erased} 筆客戶關係資料"
    if retained == 0 or until is None:
        return f"{head}；沒有需要依法保留的帳務單據"
    return (
        f"{head}；{retained} 張帳務單據依法保留至 {ymd(until)}，"
        "期間只有老闆、會計、記帳士查帳時看得到"
    )


def erase_subject(ctx: CommandContext, body: dict[str, Any]) -> str:
    request, key = requests.subject_of(ctx, body)
    company_id = ctx.require_workspace().id
    hits = sources.find_subject(ctx.db, company_id, key)
    day = requests.today(ctx)
    erased = retained = 0
    latest: date | None = None
    for hit in hits:
        src = sources.source(hit.source)
        if hit.record_class == "crm":
            assert src.erase is not None
            if src.erase(ctx, hit):
                erased += 1
            continue
        params = {"c": company_id, "r": request.id, "now": ctx.now}
        ctx.db.execute(_RESTRICT, {**params, "t": hit.target_table, "i": hit.target_id})
        when = retention.clear_after(hit.doc_date or day)
        latest = when if latest is None or when > latest else latest
        retained += 1
        targets = src.retain(ctx.db, company_id, hit) if src.retain is not None else []
        for target in targets:
            cols, keys = sorted(target.columns), sorted(target.json_keys)
            if not cols and not keys:
                continue
            found = ctx.db.execute(
                _RETAINED,
                {
                    "c": company_id,
                    "t": target.table,
                    "i": target.target_id,
                    "cols": cols,
                    "keys": keys,
                },
            ).first()
            if found is not None:
                continue
            ctx.db.add(
                PiiRetentionRow(
                    company_id=company_id,
                    target_table=target.table,
                    target_id=target.target_id,
                    columns=cols,
                    json_keys=keys,
                    record_class=hit.record_class,
                    clear_after=when,
                    request_id=request.id,
                )
            )
    until = retention.retained_until(latest) if latest is not None else None
    request.result_note = result_sentence(erased, retained, until)
    request.row_version += 1
    ctx.db.add(request)
    ctx.db.flush()
    audit.note(
        ctx,
        target_kind=requests.TARGET,
        target_id=str(request.id),
        changes={"erased": erased, "retained": retained},
    )
    return str(request.id)
