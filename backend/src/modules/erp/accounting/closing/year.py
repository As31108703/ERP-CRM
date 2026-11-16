"""年結與決算調整期（細部設計 §5.9「年結」、§5.16）。

會計年度以年度最後一個月所在的西元年表示（`settings.fiscal_year_of`），決算調整期是
`periods.adjustment_period(fy)`（`yyyy13`）。年度最後一個月鎖定後決算調整期仍開放（傳票日期固定是
年度最後一天），隔年 1、2 月可以同時記帳；年結時鎖定。

**步驟**（`steps(db, company_id, fiscal_year) -> list[StepView]`，每次依資料即時計算，與月結相同的
`StepView`）：
1. `months`「月份都已結帳」（必須）：年度內（開帳月起）每個月都已鎖定；上一個會計年度（開帳年度
   之後）已年結；
2. `adjustments`「決算調整」（必須）：決算調整期沒有傳票草稿；常見調整（折舊、呆帳、應計費用、
   存貨跌價、所得稅費用）這個年度有沒有記只是提醒。科目一律由資料本身決定：折舊、呆帳、應計
   費用是系統角色 `depreciation`、`bad_debt_expense`、`other_payable` 所在的科目（含細項）；
   所得稅是類別 `income_tax` 的科目；存貨跌價是存貨角色科目同一層（或底下）、正常餘額在貸方的
   資產科目（例如自己加的「備抵存貨跌價」）；
3. `preview`「預覽結帳傳票」：年度損益各科目轉入本期損益、本期損益轉入累積盈虧（`preview`）；
4. `confirm`「確認年結」。
已年結的年度每一步都顯示完成，預覽是實際的結帳傳票。

**年結**（`close(ctx, fiscal_year)`）：年度列 `FOR UPDATE`，年度各月份的期間列 `FOR SHARE`、
決算調整期 `FOR UPDATE`（依期間字串排序，決算調整期排在最後），與月結的重新開啟、過帳互斥。
必須的步驟沒通過 409 `year_not_ready`。產生兩張 `kind = "closing"` 傳票（`source_kind =
"closing"`、`source_id = 年度`、`source_seq` 取下一號，第一次年結是 1、2；期間 `yyyy13`、日期是
年度最後一天）：第一張把損益類科目（收入、成本、費用、營業外、所得稅）這個年度的淨額轉到
`current_pl`，第二張把 `current_pl` 到決算調整期為止的累計餘額轉到 `retained_earnings`（科目一律
以角色找）。沒有金額的那一張不產生。之後鎖定 `yyyy13`、年度改為 `closed`、產生年度封存包
（`archive.package.build`，同一個交易；檔案在交易提交後才改名為正式的封存包），manifest 的
SHA-256 記在年度列並寫進稽核紀錄。財務報表本來就不含結帳傳票（`ledger.statements`），所以年結
前後的損益表數字相同，以前年度的損益改由累積盈虧科目表示。

**重新開啟**（`reopen(ctx, fiscal_year, reason)`）：只能重新開啟最近一個已年結的年度（409
`reopen_not_latest`）。先重新開放決算調整期，再以原日期沖回兩張結帳傳票（沖回傳票的期間沿用
`yyyy13`，`source_kind` 仍是 `closing`，報表照樣不含）；年度改回 `open`、清掉封存包的雜湊。年度內
的月份仍維持鎖定。
"""

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import BigInteger, Column, select, text
from sqlmodel import Field, Session, SQLModel

from src.core import clock
from src.core.problem import Problem
from src.modules.erp.accounting import settings as acc_settings
from src.modules.erp.accounting.closing import month
from src.modules.erp.accounting.closing.checks import Reason
from src.modules.erp.accounting.closing.month import StepView
from src.modules.erp.accounting.coa import roles
from src.modules.erp.accounting.coa import service as coa
from src.modules.erp.accounting.ledger import common
from src.modules.erp.accounting.opening.service import INVENTORY_ROLES
from src.modules.erp.accounting.voucher import corrections, messages, periods, service
from src.modules.erp.accounting.voucher.entity import AccPeriodRow, VoucherRow
from src.modules.erp.accounting.voucher.service import LineIn, VoucherIn
from src.modules.erp.common.master import tz
from src.modules.erp.common.settings import opening_date
from src.platform import audit
from src.platform.context import CommandContext

OPEN = "open"
CLOSED = "closed"
STATUS_LABELS: dict[str, str] = {OPEN: "還沒年結", CLOSED: "已年結"}
CLOSE_LABEL = "年結"
REOPEN_LABEL = "重新開啟年度"
REOPEN_HINT = (
    "重新開啟後，系統會沖回這個年度的結帳傳票，決算調整期恢復可以記帳；年度內的月份仍維持結帳。"
    "改好後要再年結一次，封存包也會重新產生。"
)
TARGET = "acc_year"

REBUILD_LABEL = "重新產生封存包"
REBUILD_HINT = (
    "封存包的檔案不見了或與年結紀錄不符。重新產生會依目前的帳重做一份封存包，"
    "並把新的檔案雜湊記在操作紀錄；不會產生或沖回任何傳票。"
)
SOURCE = messages.CLOSING
audit.register_target(TARGET, "會計年度")

MONTHS = "months"
ADJUSTMENTS = "adjustments"
PREVIEW = "preview"
CONFIRM = "confirm"


class YearRow(SQLModel, table=True):
    """會計年度（migration `20261104000214_acc_year.sql`）。沒有資料列的年度視為還沒年結。"""

    __tablename__ = "acc_year"

    company_id: uuid.UUID = Field(primary_key=True)
    fiscal_year: int = Field(primary_key=True)
    status: str = OPEN
    closed_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    closed_by: uuid.UUID | None = None
    closed_by_label: str | None = None
    manifest_sha256: str | None = None
    archive_size: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    reopen_count: int = 0
    row_version: int = 1
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]


# --- 年度 -------------------------------------------------------------------------------------


def _key(company_id: uuid.UUID | str) -> uuid.UUID:
    return company_id if isinstance(company_id, uuid.UUID) else uuid.UUID(str(company_id))


def _missing() -> Problem:
    return Problem(404, "record_missing", "找不到這個會計年度")


def opening_year(db: Session, company_id: uuid.UUID) -> int:
    return acc_settings.fiscal_year_of(db, company_id, opening_date(db, company_id))


def current_year(db: Session, company_id: uuid.UUID, today: date) -> int:
    return acc_settings.fiscal_year_of(db, company_id, today)


def _today() -> date:
    return clock.utcnow().astimezone(clock.TAIPEI).date()


def known_year(db: Session, company_id: uuid.UUID, fiscal_year: int) -> bool:
    """開帳年度到今天所在的年度（或已有年度列的年度）。"""
    if fiscal_year < opening_year(db, company_id):
        return False
    if fiscal_year <= current_year(db, company_id, _today()):
        return True
    return get(db, company_id, fiscal_year) is not None


def get(db: Session, company_id: uuid.UUID, fiscal_year: int) -> YearRow | None:
    return db.get(YearRow, {"company_id": company_id, "fiscal_year": fiscal_year})


def label(db: Session, company_id: uuid.UUID, fiscal_year: int) -> str:
    """「2025 年度」；會計年度不是 1 月開始時加上起訖月份。"""
    start, end = acc_settings.year_range(db, company_id, fiscal_year)
    if start.month == 1:
        return f"{fiscal_year} 年度"
    return f"{fiscal_year} 年度（{start.year} 年 {start.month} 月至 {end.year} 年 {end.month} 月）"


def list_years(db: Session, company_id: uuid.UUID | str) -> list[int]:
    """開帳年度到今天所在的年度（加上已有年度列的年度），新的在前。"""
    cid = _key(company_id)
    first = opening_year(db, cid)
    last = current_year(db, cid, _today())
    stored = db.execute(select(YearRow.fiscal_year).where(YearRow.company_id == cid)).scalars()
    years = set(range(first, last + 1)) | {y for y in stored if y >= first}
    return sorted(years, reverse=True)


def latest_closed(db: Session, company_id: uuid.UUID) -> int | None:
    return db.execute(
        select(YearRow.fiscal_year)
        .where(YearRow.company_id == company_id, YearRow.status == CLOSED)
        .order_by(YearRow.fiscal_year.desc())  # type: ignore[attr-defined]
        .limit(1)
    ).scalar()


def month_periods(db: Session, company_id: uuid.UUID, fiscal_year: int) -> list[str]:
    """會計年度的日曆月（從年度第一個月到最後一個月）。"""
    start, end = acc_settings.year_range(db, company_id, fiscal_year)
    out: list[str] = []
    current, last = periods.period_of(start), periods.period_of(end)
    while current <= last:
        out.append(current)
        current = periods.next_period(current)
    return out


def _open_months(db: Session, company_id: uuid.UUID, fiscal_year: int) -> list[str]:
    """要結帳的月份：年度內、開帳月之後（含）的月份。"""
    first = periods.period_of(opening_date(db, company_id))
    return [p for p in month_periods(db, company_id, fiscal_year) if p >= first]


def year_periods(db: Session, company_id: uuid.UUID, fiscal_year: int) -> list[str]:
    """年度的全部總帳期間：各月與決算調整期。"""
    return [*month_periods(db, company_id, fiscal_year), periods.adjustment_period(fiscal_year)]


# --- 結帳傳票的內容 ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlLine:
    """一個損益科目（要帶往來對象的科目依往來對象分開）這個年度的淨額（借減貸）。"""

    account_id: uuid.UUID
    party_kind: str | None
    party_id: uuid.UUID | None
    net: int


_PL_BALANCES = """
SELECT b.account_id, b.party_kind, b.party_id,
       SUM(b.debit_total) - SUM(b.credit_total) AS net
FROM acc_balance b
JOIN acc_account a ON a.company_id = b.company_id AND a.id = b.account_id
WHERE b.company_id = :c AND b.period = ANY(:p) AND a.category = ANY(:cats)
GROUP BY b.account_id, b.party_kind, b.party_id
"""


def pl_lines(db: Session, company_id: uuid.UUID, fiscal_year: int) -> list[PlLine]:
    """損益類科目這個年度（各月與決算調整期，含之前年結又沖回的傳票）的淨額；沒有金額的不列。
    要帶往來對象的科目依往來對象分開，其他科目合成一列。"""
    rows = db.execute(
        text(_PL_BALANCES),
        {
            "c": company_id,
            "p": year_periods(db, company_id, fiscal_year),
            "cats": list(common.PL_CATEGORIES),
        },
    ).all()
    chart = common.Chart(db, company_id)
    totals: dict[tuple[uuid.UUID, str | None, uuid.UUID | None], int] = defaultdict(int)
    for r in rows:
        account = chart.get(r.account_id)
        keep_party = account is not None and account.requires_party and r.party_id is not None
        key = (r.account_id, r.party_kind, r.party_id) if keep_party else (r.account_id, None, None)
        totals[key] += int(r.net)
    order = {aid: n for n, aid in enumerate(chart.order())}
    out = [PlLine(a, pk, pid, net) for (a, pk, pid), net in totals.items() if net]
    return sorted(out, key=lambda x: (order.get(x.account_id, 0), str(x.party_id or "")))


def _balance(db: Session, company_id: uuid.UUID, account_id: uuid.UUID, until: str) -> int:
    """科目（不含下層）到 `until`（含）為止的累計淨額（借減貸）。"""
    cal = common.Calendar(db, company_id)
    wanted = cal.periods(None, cal.key(until))
    if not wanted:
        return 0
    value = db.execute(
        text(
            "SELECT COALESCE(SUM(debit_total), 0) - COALESCE(SUM(credit_total), 0) FROM acc_balance"
            " WHERE company_id = :c AND account_id = :a AND period = ANY(:p)"
        ),
        {"c": company_id, "a": account_id, "p": wanted},
    ).scalar_one()
    return int(value)


def _closing_vouchers(db: Session, company_id: uuid.UUID, fiscal_year: int) -> list[VoucherRow]:
    """這個年度目前有效（已過帳、還沒沖回）的結帳傳票，依 `source_seq`。"""
    stmt = (
        select(VoucherRow)
        .where(
            VoucherRow.company_id == company_id,
            VoucherRow.kind == messages.CLOSING,
            VoucherRow.source_kind == SOURCE,
            VoucherRow.source_id == str(fiscal_year),
            VoucherRow.status == messages.POSTED,
            VoucherRow.reversed_by_voucher_id.is_(None),  # type: ignore[union-attr]
        )
        .order_by(VoucherRow.source_seq)
    )
    return list(db.execute(stmt).scalars())


def _preview_from_vouchers(
    db: Session, company_id: uuid.UUID, vouchers: list[VoucherRow]
) -> tuple[list[PlLine], int, int]:
    """已年結：由結帳傳票還原（各損益科目的年度淨額、本期淨利、本期損益科目原有的餘額）。

    兩張結帳傳票依內容分辨，不依張數或順序（沒有損益時第一張不產生）：有本期損益與累積盈虧以外
    科目的是損益結轉傳票，其餘是本期損益轉入累積盈虧的傳票。"""
    role_map = coa.role_map(db, company_id)
    current_pl, retained = role_map.get("current_pl"), role_map.get("retained_earnings")
    lines: list[PlLine] = []
    profit = 0
    moved = 0
    for voucher in vouchers:
        voucher_lines = service.lines_of(db, company_id, voucher.id)
        if any(x.account_id not in (current_pl, retained) for x in voucher_lines):
            for line in voucher_lines:
                if line.account_id == current_pl:
                    profit += line.credit - line.debit
                    continue
                # 結帳傳票把淨額轉走：原本的淨額（借減貸）是傳票上的貸減借
                lines.append(
                    PlLine(
                        line.account_id, line.party_kind, line.party_id, line.credit - line.debit
                    )
                )
        else:
            moved += sum(x.credit - x.debit for x in voucher_lines if x.account_id == retained)
    return lines, profit, moved - profit


def _col(key: str, label_: str, numeric: bool = False) -> dict[str, Any]:
    return {"key": key, "label": label_, "numeric": numeric}


def preview(db: Session, company_id: uuid.UUID, fiscal_year: int) -> dict[str, Any]:
    """結帳傳票的預覽 `{columns, rows: [{key, cells}]}`：每個損益科目的年度金額（依科目的正常餘額
    方向）轉到本期損益；本期損益科目原有的餘額（有的話）與最後一列本期淨利轉到累積盈虧，兩者合計
    就是第二張結帳傳票的金額。已年結時是實際的結帳傳票。"""
    row = get(db, company_id, fiscal_year)
    if row is not None and row.status == CLOSED:
        lines, profit, carried = _preview_from_vouchers(
            db, company_id, _closing_vouchers(db, company_id, fiscal_year)
        )
    else:
        lines = pl_lines(db, company_id, fiscal_year)
        profit = -sum(x.net for x in lines)
        current_pl = coa.role_map(db, company_id).get("current_pl")
        carried = (
            -_balance(db, company_id, current_pl, periods.adjustment_period(fiscal_year))
            if current_pl is not None
            else 0
        )
    chart = common.Chart(db, company_id)
    current = roles.label("current_pl")
    retained = roles.label("retained_earnings")
    names = _party_names(db, company_id, lines)
    rows: list[dict[str, Any]] = []
    for n, x in enumerate(lines, start=1):
        account = chart.get(x.account_id)
        side = account.normal_side if account is not None else common.DEBIT
        amount = x.net if side == common.DEBIT else -x.net
        name = chart.label(x.account_id) if account is not None else ""
        if x.party_id is not None:
            name += f"（{names.get((x.party_kind, x.party_id), '')}）"
        rows.append(
            {"key": f"line-{n}", "cells": {"account": name, "amount": amount, "to": current}}
        )
    if carried:
        # 本期損益科目原本就有的餘額（例如開帳時記在本期損益）年結時一起轉入累積盈虧
        rows.append(
            {
                "key": "current_pl_balance",
                "cells": {"account": f"{current}原有的餘額", "amount": carried, "to": retained},
            }
        )
    if rows or profit:
        rows.append(
            {
                "key": "net_income",
                "cells": {"account": "本期淨利", "amount": profit, "to": retained},
            }
        )
    return {
        "columns": [
            _col("account", "科目"),
            _col("amount", "年度金額", True),
            _col("to", "轉到"),
        ],
        "rows": rows,
    }


def _party_names(
    db: Session, company_id: uuid.UUID, lines: list[PlLine]
) -> dict[tuple[str | None, uuid.UUID | None], str]:
    from src.modules.erp.accounting.voucher import display

    keys = {(x.party_kind, x.party_id) for x in lines if x.party_id is not None}
    return display.party_names(db, company_id, keys) if keys else {}  # type: ignore[arg-type]


# --- 步驟 -------------------------------------------------------------------------------------


def _drafts(db: Session, company_id: uuid.UUID, period: str) -> int:
    return int(
        db.execute(
            text(
                "SELECT count(*) FROM acc_voucher WHERE company_id = :c AND period = :p"
                " AND status = 'draft'"
            ),
            {"c": company_id, "p": period},
        ).scalar_one()
    )


def _months_step(db: Session, company_id: uuid.UUID, fiscal_year: int) -> StepView:
    items: list[Reason] = []
    previous = fiscal_year - 1
    if previous >= opening_year(db, company_id):
        prior = get(db, company_id, previous)
        if prior is None or prior.status != CLOSED:
            items.append(
                Reason(
                    f"{previous} 年度還沒年結，要先年結 {previous} 年度",
                    f"/erp/accounting/year-close/{previous}",
                    fix=f"去 {previous} 年度年結",
                )
            )
    pending = [
        p
        for p in _open_months(db, company_id, fiscal_year)
        if not periods.is_locked(db, company_id, p)
    ]
    if pending:
        base = int(pending[0][:4])
        names = "、".join(messages.month_label(p, base_year=base) for p in pending)
        first = messages.month_label(pending[0], base_year=base)
        items.append(
            Reason(
                f"還有 {len(pending)} 個月份沒結帳：{names}",
                f"/erp/accounting/closing/{pending[0]}",
                fix=f"去 {first}月結",
            )
        )
    return month.step_view(
        MONTHS,
        1,
        "月份都已結帳",
        "年度內每個月都結帳後，數字才不會再變動，年結的金額才有依據",
        items,
        required=True,
        summaries={
            month.BLOCKED: "還有月份沒結帳，全部結帳後才能年結",
            month.WARN: "",
            month.DONE: "年度內的月份都已結帳",
        },
    )


def _account_ids(chart: common.Chart, ids: list[uuid.UUID]) -> list[uuid.UUID]:
    return chart.expand([a for a in ids if a in chart.by_id])


def _writedown_accounts(db: Session, company_id: uuid.UUID, chart: common.Chart) -> list[uuid.UUID]:
    """存貨跌價的科目：存貨角色科目同一層（或它們底下）、正常餘額在貸方的資產科目。"""
    role_map = coa.role_map(db, company_id)
    inventory = [role_map[r] for r in INVENTORY_ROLES if r in role_map]
    parents = {chart.by_id[a].parent_id for a in inventory if a in chart.by_id}
    scope: set[uuid.UUID] = set()
    for parent in parents:
        if parent is not None:
            scope.update(chart.descendants(parent))
    for a in inventory:
        scope.update(chart.descendants(a))
    return [
        a
        for a in scope
        if chart.by_id[a].category == roles.ASSET and chart.by_id[a].normal_side == common.CREDIT
    ]


def _recorded(db: Session, company_id: uuid.UUID, ids: list[uuid.UUID], wanted: list[str]) -> bool:
    if not ids:
        return False
    return bool(
        db.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM acc_balance WHERE company_id = :c"
                " AND account_id = ANY(:a) AND period = ANY(:p)"
                " AND (debit_total <> 0 OR credit_total <> 0))"
            ),
            {"c": company_id, "a": ids, "p": wanted},
        ).scalar_one()
    )


def _adjustment_reminders(db: Session, company_id: uuid.UUID, fiscal_year: int) -> list[Reason]:
    """常見的決算調整（只是提醒）：折舊、呆帳、存貨跌價、所得稅費用看這個年度（含決算調整期）有沒有
    記；應計費用只看決算調整期。"""
    chart = common.Chart(db, company_id)
    role_map = coa.role_map(db, company_id)

    def by_role(role: str) -> list[uuid.UUID]:
        return _account_ids(chart, [role_map[role]] if role in role_map else [])

    whole_year = year_periods(db, company_id, fiscal_year)
    adjustment = [periods.adjustment_period(fiscal_year)]
    # 應計費用只看決算調整期：其他應付費用平常就有未付的費用記進來，看整年度一定有
    candidates = (
        ("折舊", by_role("depreciation"), whole_year, "這個年度還沒有記折舊"),
        ("呆帳", by_role("bad_debt_expense"), whole_year, "這個年度還沒有記呆帳"),
        (
            "應計費用",
            by_role("other_payable"),
            adjustment,
            "決算調整期還沒有記應計費用（已發生、還沒付的費用）",
        ),
        (
            "存貨跌價",
            _writedown_accounts(db, company_id, chart),
            whole_year,
            "這個年度還沒有記存貨跌價",
        ),
        (
            "所得稅費用",
            chart.expand(chart.roots(roles.INCOME_TAX)),
            whole_year,
            "這個年度還沒有記所得稅費用",
        ),
    )
    return [
        Reason(f"{text_}；需要的話請在決算調整期補記", required=False)
        for _name, ids, wanted, text_ in candidates
        if not _recorded(db, company_id, ids, wanted)
    ]


def _adjustments_step(db: Session, company_id: uuid.UUID, fiscal_year: int) -> StepView:
    adj = periods.adjustment_period(fiscal_year)
    items: list[Reason] = []
    n = _drafts(db, company_id, adj)
    if n:
        items.append(
            Reason(
                f"決算調整期還有 {n} 張傳票草稿，過帳或作廢後才能年結",
                f"/erp/accounting/vouchers?period={adj}&status=draft",
                fix="去處理傳票草稿",
            )
        )
    items += _adjustment_reminders(db, company_id, fiscal_year)
    view = month.step_view(
        ADJUSTMENTS,
        2,
        "決算調整",
        "折舊、呆帳、應計費用、存貨跌價、所得稅費用等決算調整記在決算調整期，"
        "傳票日期是年度最後一天；年度最後一個月結帳後仍可以記",
        items,
        required=True,
        summaries={
            month.BLOCKED: "決算調整期還有傳票草稿",
            month.WARN: "有幾項常見的決算調整這個年度還沒有記，請確認是否需要",
            month.DONE: "決算調整的傳票都已過帳",
        },
    )
    if not n:
        # 新增傳票頁讀 `?period=` 記到決算調整期（前端在 T23 接上）
        view.fix = {
            "label": "記一張決算調整傳票",
            "to": f"/erp/accounting/vouchers/new?period={adj}",
        }
    return view


def _preview_step(data: dict[str, Any], closed: bool) -> StepView:
    rows = data["rows"]
    count = sum(1 for r in rows if r["key"].startswith("line-"))
    profit = next((r["cells"]["amount"] for r in rows if r["key"] == "net_income"), 0)
    word = "淨利" if profit >= 0 else "淨損"
    if not rows:
        summary = "這個年度沒有要結轉的損益"
    elif closed:
        summary = (
            f"已把 {count} 個科目的損益轉入本期損益，"
            f"本期{word} {messages.yuan(abs(profit))} 元已轉入累積盈虧"
        )
    else:
        summary = (
            f"年結時會把 {count} 個科目的損益轉入本期損益，"
            f"再把本期{word} {messages.yuan(abs(profit))} 元轉入累積盈虧"
        )
    return StepView(
        key=PREVIEW,
        order=3,
        title="預覽結帳傳票",
        why="年結時系統產生兩張結帳傳票：收入、成本、費用歸零轉入本期損益，本期損益再轉入累積盈虧",
        status=month.DONE,
        required=False,
        summary=summary,
    )


def _confirm_step(row: YearRow | None) -> StepView:
    closed = row is not None and row.status == CLOSED
    if closed and row is not None:
        when = row.closed_at.astimezone(clock.TAIPEI).strftime("%Y/%m/%d") if row.closed_at else ""
        who = "，".join(p for p in (row.closed_by_label, when) if p)
        summary = f"已年結（{who}）" if who else "已年結"
    else:
        summary = "確認後產生結帳傳票、鎖定決算調整期，並產生年度封存包"
    return StepView(
        key=CONFIRM,
        order=4,
        title="確認年結",
        why="年結後這個年度的帳就固定下來；封存包含帳簿、報表、傳票與原始憑證，依法要保存",
        status=month.DONE if closed else month.TODO,
        required=True,
        summary=summary,
    )


def _as_closed(views: list[StepView]) -> list[StepView]:
    for view in views[:2]:
        view.status = month.DONE
        view.reasons, view.blocking, view.fix, view.ack = [], [], None, None
        view.summary = "年結時已檢查"
    return views


def steps(db: Session, company_id: uuid.UUID | str, fiscal_year: int) -> list[StepView]:
    cid = _key(company_id)
    row = get(db, cid, fiscal_year)
    closed = row is not None and row.status == CLOSED
    views = [_months_step(db, cid, fiscal_year), _adjustments_step(db, cid, fiscal_year)]
    if closed:
        views = _as_closed(views)
    views.append(_preview_step(preview(db, cid, fiscal_year), closed))
    views.append(_confirm_step(row))
    return views


def blocking(views: list[StepView]) -> list[dict[str, Any]]:
    return [r for v in views for r in v.blocking]


def ready(views: list[StepView]) -> bool:
    return not blocking(views)


def close_hint(views: list[StepView]) -> str | None:
    reasons = blocking(views)
    if not reasons:
        return None
    return "還不能年結：" + "、".join(r["text"] for r in reasons)


# --- 命令 -------------------------------------------------------------------------------------


def _require_year(ctx: CommandContext, fiscal_year: int) -> uuid.UUID:
    company_id = ctx.require_workspace().id
    if not known_year(ctx.db, company_id, fiscal_year):
        raise _missing()
    return company_id


def _lock_year(ctx: CommandContext, company_id: uuid.UUID, fiscal_year: int) -> YearRow:
    """年度列（沒有時建立）並加 `FOR UPDATE`：同一個年度的年結與重新開啟依序執行。"""
    ctx.db.execute(
        text(
            "INSERT INTO acc_year (company_id, fiscal_year, status, updated_at)"
            " VALUES (:c, :y, 'open', :now) ON CONFLICT (company_id, fiscal_year) DO NOTHING"
        ),
        {"c": company_id, "y": fiscal_year, "now": ctx.now},
    )
    stmt = (
        select(YearRow)
        .where(YearRow.company_id == company_id, YearRow.fiscal_year == fiscal_year)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return ctx.db.execute(stmt).scalars().one()


def _lock_periods(ctx: CommandContext, company_id: uuid.UUID, fiscal_year: int) -> AccPeriodRow:
    """年度各月份（開帳月起）的期間列加共享鎖（與重新開啟月份互斥）、決算調整期加 `FOR UPDATE`
    （與過帳互斥），依期間字串排序（決算調整期排在年度各月之後）；回傳決算調整期的期間列。
    命令管線已先鎖住公司列，同一家公司的命令本來就依序執行；這裡的列鎖是第二道保護。"""
    adj = periods.adjustment_period(fiscal_year)
    wanted = sorted([*_open_months(ctx.db, company_id, fiscal_year), adj])
    for p in wanted:
        periods.ensure(ctx.db, company_id, p)
    adj_row: AccPeriodRow | None = None
    for p in wanted:
        stmt = select(AccPeriodRow).where(
            AccPeriodRow.company_id == company_id, AccPeriodRow.period == p
        )
        stmt = stmt.with_for_update() if p == adj else stmt.with_for_update(read=True)
        row = ctx.db.execute(stmt.execution_options(populate_existing=True)).scalars().one()
        if p == adj:
            adj_row = row
    assert adj_row is not None
    return adj_row


def _post_closing(
    ctx: CommandContext,
    company_id: uuid.UUID,
    fiscal_year: int,
    lines: list[LineIn],
    summary: str,
) -> uuid.UUID:
    _start, end = acc_settings.year_range(ctx.db, company_id, fiscal_year)
    source_id = str(fiscal_year)
    return service.create_and_post(
        ctx,
        VoucherIn(
            voucher_date=end,
            summary=summary,
            lines=lines,
            kind=messages.CLOSING,
            source_kind=SOURCE,
            source_id=source_id,
            source_seq=corrections.next_seq(ctx.db, company_id, SOURCE, source_id),
            period=periods.adjustment_period(fiscal_year),
        ),
    )


def _closing_entries(
    ctx: CommandContext, company_id: uuid.UUID, fiscal_year: int
) -> list[uuid.UUID]:
    """產生並過帳結帳傳票，回傳傳票 id（沒有金額的那一張不產生）。"""
    accounts = coa.RoleAccounts(ctx.db, company_id)
    current_pl = accounts.get("current_pl")
    retained = accounts.get("retained_earnings")
    out: list[uuid.UUID] = []
    entries = pl_lines(ctx.db, company_id, fiscal_year)
    if entries:
        lines = [
            LineIn(
                account_id=x.account_id,
                debit=-x.net if x.net < 0 else 0,
                credit=x.net if x.net > 0 else 0,
                party_kind=x.party_kind,
                party_id=x.party_id,
            )
            for x in entries
        ]
        profit = -sum(x.net for x in entries)
        if profit:
            lines.append(
                LineIn(
                    account_id=current_pl,
                    debit=-profit if profit < 0 else 0,
                    credit=profit if profit > 0 else 0,
                )
            )
        out.append(
            _post_closing(
                ctx,
                company_id,
                fiscal_year,
                lines,
                f"{fiscal_year} 年度結帳：損益轉入{roles.label('current_pl')}",
            )
        )
    ctx.db.flush()
    rest = _balance(ctx.db, company_id, current_pl, periods.adjustment_period(fiscal_year))
    if rest:
        # 借減貸：本期損益是貸方餘額（賺錢）時 rest < 0，借本期損益、貸累積盈虧
        out.append(
            _post_closing(
                ctx,
                company_id,
                fiscal_year,
                [
                    LineIn(account_id=current_pl, debit=max(-rest, 0), credit=max(rest, 0)),
                    LineIn(account_id=retained, debit=max(rest, 0), credit=max(-rest, 0)),
                ],
                f"{fiscal_year} 年度結帳：{roles.label('current_pl')}轉入"
                f"{roles.label('retained_earnings')}",
            )
        )
    return out


def close(ctx: CommandContext, fiscal_year: int) -> uuid.UUID | None:
    """年結；回傳第一張結帳傳票的 id（年度完全沒有損益、也沒有本期損益餘額時 None）。"""
    from src.modules.erp.accounting.archive import package

    company_id = _require_year(ctx, fiscal_year)
    row = _lock_year(ctx, company_id, fiscal_year)
    if row.status == CLOSED:
        raise Problem(
            409,
            "year_closed",
            f"{label(ctx.db, company_id, fiscal_year)}已經年結，要修改請先重新開啟",
        )
    adj_row = _lock_periods(ctx, company_id, fiscal_year)
    views = steps(ctx.db, company_id, fiscal_year)
    reasons = blocking(views)
    if reasons:
        texts = "、".join(r["text"] for r in reasons)
        raise Problem(
            409,
            "year_not_ready",
            f"{label(ctx.db, company_id, fiscal_year)}還不能年結：{texts}。",
            detail={"reasons": reasons},
        )
    vouchers = _closing_entries(ctx, company_id, fiscal_year)
    role, actor = month.actor(ctx)
    adj_row.status = periods.LOCKED
    adj_row.locked_at = ctx.now
    adj_row.locked_by = ctx.account.id if ctx.account is not None else None
    adj_row.locked_by_label = actor
    adj_row.locked_by_role = role
    adj_row.close_note = None
    adj_row.row_version += 1
    adj_row.updated_at = ctx.now
    ctx.db.add(adj_row)
    row.status = CLOSED
    row.closed_at = ctx.now
    row.closed_by = ctx.account.id if ctx.account is not None else None
    row.closed_by_label = actor
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    ctx.db.flush()
    info = package.build(ctx, fiscal_year)
    row.manifest_sha256 = info.manifest_sha256
    row.archive_size = info.size
    ctx.db.add(row)
    ctx.db.flush()
    doc_nos = [
        v.doc_no
        for v in (ctx.db.get(VoucherRow, {"company_id": company_id, "id": i}) for i in vouchers)
        if v is not None and v.doc_no
    ]
    audit.note(
        ctx,
        target_kind=TARGET,
        target_id=str(fiscal_year),
        changes={
            "status": {"from": OPEN, "to": CLOSED},
            "closed_by_label": {"from": None, "to": actor},
            "closing_vouchers": {"from": None, "to": "、".join(doc_nos) or None},
            "manifest_sha256": {"from": None, "to": info.manifest_sha256},
        },
    )
    return vouchers[0] if vouchers else None


def rebuild_archive(ctx: CommandContext, fiscal_year: int) -> None:
    """重新產生已年結年度的封存包（檔案不見或與紀錄不符時）：依目前的資料重做一份，記下新的
    manifest 雜湊並寫進稽核紀錄；不產生或沖回任何傳票，也不動期間。"""
    from src.modules.erp.accounting.archive import package

    company_id = _require_year(ctx, fiscal_year)
    row = _lock_year(ctx, company_id, fiscal_year)
    if row.status != CLOSED:
        raise Problem(
            409, "year_not_closed", f"{label(ctx.db, company_id, fiscal_year)}還沒年結，沒有封存包"
        )
    before = row.manifest_sha256
    info = package.build(ctx, fiscal_year)
    row.manifest_sha256 = info.manifest_sha256
    row.archive_size = info.size
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    ctx.db.flush()
    audit.note(
        ctx,
        target_kind=TARGET,
        target_id=str(fiscal_year),
        changes={"manifest_sha256": {"from": before, "to": info.manifest_sha256}},
    )


def reopen(ctx: CommandContext, fiscal_year: int, reason: object) -> None:
    why = corrections.reason_value(reason)
    company_id = _require_year(ctx, fiscal_year)
    row = _lock_year(ctx, company_id, fiscal_year)
    name = label(ctx.db, company_id, fiscal_year)
    if row.status != CLOSED:
        raise Problem(409, "reopen_not_latest", f"{name}還沒年結，不需要重新開啟")
    latest = latest_closed(ctx.db, company_id)
    if latest != fiscal_year:
        target = label(ctx.db, company_id, latest) if latest is not None else ""
        raise Problem(
            409,
            "reopen_not_latest",
            f"只能重新開啟最近一個已年結的年度（{target}）；要重開{name}，請先重新開啟之後的年度",
            detail={"latest": latest},
        )
    # 先重新開放決算調整期，沖回傳票（原日期、期間仍是 yyyy13）才記得進去
    adj = periods.adjustment_period(fiscal_year)
    periods.ensure(ctx.db, company_id, adj)
    adj_row = (
        ctx.db.execute(
            select(AccPeriodRow)
            .where(AccPeriodRow.company_id == company_id, AccPeriodRow.period == adj)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        .scalars()
        .one()
    )
    adj_row.status = periods.OPEN
    adj_row.locked_at = None
    adj_row.locked_by = None
    adj_row.locked_by_label = None
    adj_row.locked_by_role = None
    adj_row.close_note = None
    adj_row.reopen_count += 1
    adj_row.row_version += 1
    adj_row.updated_at = ctx.now
    ctx.db.add(adj_row)
    ctx.db.flush()
    for voucher in _closing_vouchers(ctx.db, company_id, fiscal_year):
        corrections.reverse(
            ctx,
            voucher.id,
            reason=f"重新開啟年度：{why}"[: messages.REASON_MAX],
            voucher_date=voucher.voucher_date,
            source_kind=SOURCE,
            source_id=voucher.source_id,
        )
    before = row.manifest_sha256
    row.status = OPEN
    row.closed_at = None
    row.closed_by = None
    row.closed_by_label = None
    row.manifest_sha256 = None
    row.archive_size = None
    row.reopen_count += 1
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    ctx.db.flush()
    audit.note(
        ctx,
        target_kind=TARGET,
        target_id=str(fiscal_year),
        changes={
            "status": {"from": CLOSED, "to": OPEN},
            "reason": {"from": None, "to": why},
            "manifest_sha256": {"from": before, "to": None},
        },
    )


# --- 輸出 -------------------------------------------------------------------------------------


def year_out(
    db: Session, company_id: uuid.UUID, fiscal_year: int, *, root: Path | None = None
) -> dict[str, Any]:
    """年度清單的一列（`GET /years`、`GET /archives` 的 items）。有 `root`（檔案儲存區）時
    `archive_ready` 另確認封存包檔案存在且 manifest 雜湊相符（必要時把提交後沒改名成功的暫存檔
    放回原位，`package.archive_ok`）。"""
    from src.modules.erp.accounting.archive import package

    row = get(db, company_id, fiscal_year)
    status = row.status if row is not None else OPEN
    _start, end = acc_settings.year_range(db, company_id, fiscal_year)
    keep = package.retention(end)
    return {
        "fiscal_year": fiscal_year,
        "fiscal_year_label": label(db, company_id, fiscal_year),
        "status": status,
        "status_label": STATUS_LABELS[status],
        "closed_at": clock.iso(row.closed_at) if row is not None and row.closed_at else None,
        "retention": {k: v.isoformat() for k, v in keep.items()},
        "archive_ready": (
            status == CLOSED
            and row is not None
            and row.manifest_sha256 is not None
            and (
                root is None
                or package.archive_ok(root, company_id, fiscal_year, row.manifest_sha256)
            )
        ),
        "archive_file_name": package.file_name(db, company_id, fiscal_year),
    }
