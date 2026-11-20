"""保存期滿清除個資（子專案 6 Task 20）。

- `clear_after(doc_date)`：帳務單據的個資在帳簿保存期滿的隔天清除。保存期只有一個來源
  （preflight R-31）：`archive.package.retention(date(單據年, 12, 31))["books_until"]` 加 1 天；
  2026 年的單據保留到 2036/12/31，2037-01-01 起清除。
- 排程 `privacy.retention_sweeper`（每日 03:20，台北時間，平台層工作）：
  - 到期（`clear_after <= 今天`）、還沒清除的 `pii_retention`，一筆一個系統命令
    `privacy.retention_clear`（「保存期滿清除個資」，唯讀與已封存的公司照樣執行）：在
    `SET LOCAL erpcrm.pii_redact = '<公司 id>'` 下只把登記的欄位與 JSON 鍵改成
    「［已依當事人請求刪除］」（加密的載具欄位改成 null），金額、日期、單號不動；寫 `cleared_at`，
    稽核只記哪些欄位「已變更」。已清除的不再處理（再執行一次不變）；
  - 停在 `committing` 超過 30 天的匯入批次（T19 m-5：背景寫入一直沒有結果）清除原檔
    `file_data`（含客戶個資）；之後背景寫入失敗，批次照檔案匯入的規則標成失敗、7 天後清除；
  - 超過 24 小時的當事人匯出檔（`privacy_export.file_data`）清除。
"""

import copy
import json
from datetime import date, datetime, time, timedelta
from typing import Any

from loguru import logger
from sqlalchemy import text
from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem
from src.modules.erp.accounting.archive import package
from src.modules.privacy.entity import PiiRetentionRow
from src.platform import audit, company_data, jobs
from src.platform.context import CommandContext

KIND = "privacy.retention_sweeper"
CLEAR = "privacy.retention_clear"
ERASED = "［已依當事人請求刪除］"
# 一次排程最多清除幾筆（其餘下一天繼續）
SWEEP_MAX = 2000
# 停在 committing 這麼久的匯入批次清除原檔
STALE_COMMITTING = timedelta(days=30)
REDACT_FLAG = "SELECT set_config('erpcrm.pii_redact', :c, true)"


def clear_after(doc_date: date) -> date:
    """單據日期 → 個資清除日（帳簿保存期滿的隔天）。"""
    return package.retention(date(doc_date.year, 12, 31))["books_until"] + timedelta(days=1)


def retained_until(when: date) -> date:
    """清除日的前一天（畫面上的「依法保留至」）。"""
    return when - timedelta(days=1)


def ymd(day: date) -> str:
    """畫面上的日期（`2036/12/31`）。"""
    return f"{day.year}/{day.month}/{day.day}"


def retained_label(when: date) -> str:
    """清除日 → 畫面上的「依法保留至 2036/12/31」（preflight R-31）。"""
    return f"依法保留至 {ymd(retained_until(when))}"


def erased_value(name: str, value: Any) -> Any:
    """一個個資值清除後的樣子：空值不動；加密欄位（名稱以 `_enc` 結尾）改成 None；
    其他字串改成刪除字樣；非字串（例如日期）不動。"""
    if not isinstance(value, str) or not value:
        return value
    return None if name.endswith("_enc") else ERASED


def _redact_path(doc: Any, path: list[str]) -> bool:
    """把 JSON `doc` 中 `path` 指到的字串改成刪除字樣；有改動時回 True。"""
    node = doc
    for part in path[:-1]:
        if not isinstance(node, dict) or not isinstance(node.get(part), dict):
            return False
        node = node[part]
    leaf = path[-1]
    if not isinstance(node, dict) or leaf not in node:
        return False
    new = erased_value(leaf, node[leaf])
    if new == node[leaf]:
        return False
    node[leaf] = new
    return True


def _company_column(db: Session, table: str) -> str:
    row = db.execute(
        text(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' "
            "AND table_name = :t AND column_name IN ('company_id', 'workspace_id') "
            "ORDER BY column_name LIMIT 1"
        ),
        {"t": table},
    ).scalar()
    if row is None:
        raise RuntimeError("保存期限登記的資料表沒有公司欄位")
    return str(row)


def redact(ctx: CommandContext, entry: PiiRetentionRow) -> list[str]:
    """清除一筆登記的個資（在呼叫端的交易內），回傳改動的欄位或鍵。"""
    company_id = ctx.require_workspace().id
    company_col = _company_column(ctx.db, entry.target_table)
    quote = company_data.quote
    table = quote(entry.target_table)
    row = ctx.db.execute(
        text(
            f"SELECT to_jsonb(t) FROM {table} t WHERE t.{quote(company_col)} = :c "
            "AND t.id::text = :id FOR UPDATE"
        ),
        {"c": company_id, "id": entry.target_id},
    ).scalar()
    if row is None:
        return []
    data: dict[str, Any] = row if isinstance(row, dict) else json.loads(row)
    sets: dict[str, Any] = {}
    changed: list[str] = []
    for name in entry.columns:
        if name in data:
            new = erased_value(name, data[name])
            if new != data[name]:
                sets[name] = new
                changed.append(name)
    docs: dict[str, Any] = {}
    for key in entry.json_keys:
        col, *path = key.split(".")
        if not path or col not in data:
            continue
        doc = docs.setdefault(col, copy.deepcopy(data[col]))
        if _redact_path(doc, path):
            changed.append(key)
    for col, doc in docs.items():
        if doc != data[col]:
            sets[col] = doc
    if not sets:
        return []
    ctx.db.execute(text(REDACT_FLAG), {"c": str(company_id)})
    assignments = []
    params: dict[str, Any] = {"c": company_id, "id": entry.target_id}
    for i, (name, value) in enumerate(sets.items()):
        if isinstance(value, dict | list):
            assignments.append(f"{quote(name)} = CAST(:v{i} AS jsonb)")
            params[f"v{i}"] = json.dumps(value, ensure_ascii=False)
        else:
            assignments.append(f"{quote(name)} = :v{i}")
            params[f"v{i}"] = value
    ctx.db.execute(
        text(
            f"UPDATE {table} SET {', '.join(assignments)} "
            f"WHERE {quote(company_col)} = :c AND id::text = :id"
        ),
        params,
    )
    return changed


def clear_handler(entry_id: int) -> Any:
    def handler(ctx: CommandContext, _payload: dict[str, Any]) -> str | None:
        entry = ctx.db.get(PiiRetentionRow, entry_id, with_for_update=True)
        if entry is None or entry.company_id != ctx.require_workspace().id:
            return None
        if entry.cleared_at is not None:
            return str(entry.id)
        changed = redact(ctx, entry)
        entry.cleared_at = ctx.now
        ctx.db.add(entry)
        ctx.db.flush()
        audit.note(
            ctx,
            target_kind=entry.target_table,
            target_id=entry.target_id,
            changes={name: {"changed": True} for name in changed} or None,
        )
        return str(entry.id)

    return handler


_DUE = text(
    "SELECT id, company_id FROM pii_retention WHERE cleared_at IS NULL AND clear_after <= :today "
    "ORDER BY clear_after, id LIMIT :n"
)


def clear_due(job: jobs.JobContext, today: date | None = None) -> int:
    """清除到期的登記，回傳處理的筆數。一筆失敗只記公司 id 與錯誤種類，不擋其他筆。"""
    day = today or job.now.astimezone(clock.TAIPEI).date()
    with Session(job.engine) as db:
        due = list(db.execute(_DUE, {"today": day, "n": SWEEP_MAX}).all())
        db.rollback()
    done = 0
    for entry_id, company_id in due:
        if job.lease_lost:
            break
        try:
            job.run_system(
                company_id=company_id,
                action=CLEAR,
                handler=clear_handler(entry_id),
                payload={"retention_id": entry_id},
                key=f"pii_clear:{entry_id}",
            )
        except Problem as exc:
            logger.info("privacy retention: company {} skipped ({})", company_id, exc.code)
            continue
        except Exception as exc:
            # 只記公司 id 與例外種類（訊息可能帶著資料內容）
            logger.warning(
                "privacy retention: company {} failed ({})", company_id, type(exc).__name__
            )
            continue
        done += 1
        if done % 100 == 0:
            job.extend_lease()
    return done


def clear_stale_files(engine: Any, now: datetime) -> tuple[int, int]:
    """停在 committing 超過 30 天的匯入原檔、過期的當事人匯出檔：清除檔案內容。"""
    with Session(engine) as db:
        imports = db.execute(
            text(
                "UPDATE imp_batch SET file_data = NULL WHERE status = 'committing' "
                "AND file_data IS NOT NULL AND updated_at < :before"
            ),
            {"before": now - STALE_COMMITTING},
        ).rowcount
        exports = db.execute(
            text(
                "UPDATE privacy_export SET file_data = NULL "
                "WHERE file_data IS NOT NULL AND expires_at <= :now"
            ),
            {"now": now},
        ).rowcount
        db.commit()
    if imports:
        # 只記筆數
        logger.warning("privacy retention: cleared {} stale committing import files", imports)
    return int(imports or 0), int(exports or 0)


def sweep(job: jobs.JobContext) -> int:
    clear_stale_files(job.engine, job.now)
    return clear_due(job)


def _run(job: jobs.JobContext) -> None:
    sweep(job)


jobs.register_kind(KIND, _run, max_attempts=3)
jobs.schedule(KIND, daily_at=time(3, 20))
