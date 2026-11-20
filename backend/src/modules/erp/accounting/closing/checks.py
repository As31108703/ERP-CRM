"""月結各步驟的檢查（細部設計 §5.9）。畫面的步驟（`month.steps`）與結帳命令（`month.lock`）
共用這些函式，每次依資料即時計算，不存快照。

每個檢查回傳 `Reason`：`text` 是白話原因，`link` 是站內的處理頁（沒有時 None），`required`
表示不通過就不能結帳（否則是提醒），`fix` 是「去處理」按鈕的文字。

- `documents(db, company_id, yyyymm)`（第 1 步）：入帳失敗（入帳待處理）、還沒被入帳讀取方
  處理的事件、本月傳票草稿、開帳月的期初餘額還沒完成（Task 5）、月結前置條件
  （`preconditions.run`）——都是必須；子專案 2 的業務單據草稿（`erp.api.draft_counts`）另外
  回傳，是要勾選「日後處理」的提醒（帶單據種類 `kind`，前端連到那種
  單據的清單頁）。事件依 `occurred_on` 算到本月月底為止（之前月份留下的
  入帳失敗也要先處理：它們只能改記在第一個未結帳的月份）。補上傳票的背景工作放棄（`dead`）時
  也是必須（自動入帳暫停中，去入帳待處理按「重新補傳票」）；本月作廢或折讓了開帳日之前的原單據
  （`original_before_opening`，系統沒有自動沖回）是提醒，請以調整傳票處理期初金額。
- `cost(db, company_id, yyyymm)`（第 2 步）：成本結算的月份狀態。
- `review(db, company_id, yyyymm)`（第 6 步）：本月待記帳士確認的傳票張數。
- `numbers(db, company_id, yyyymm)`（第 7 步）：試算平衡（必須）；其他是提醒：現金或銀行
  貸方餘額、應收貸方餘額（客戶溢付）、存貨與在製品科目和成本結算的期末金額差異超過
  `INVENTORY_TOLERANCE` 元、本月直接人工與製造費用沒有分攤完（容許 ±`CONVERSION_TOLERANCE`
  元的捨入）、尾差科目本月淨額超過 `ROUNDING_LIMIT` 元、期初待確認還有餘額。
- `summary(db, company_id, yyyymm)`（第 8 步）：本月營收、毛利、淨利與上月比較。

科目一律以系統角色解析（`coa.service.role_map`），不寫死代碼；公司沒有某個角色時略過那一項。
餘額「到月底」是依 `ledger.common.Calendar` 的期間順序累計（會計年度不從 1 月開始時，
決算調整期 `yyyy13` 排在年度最後一個月之後），含之前年度的決算調整。
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.core.twd import round_dollars
from src.modules.erp import api as erp_api
from src.modules.erp.accounting.closing import preconditions
from src.modules.erp.accounting.coa import service as coa
from src.modules.erp.accounting.coa.templates import COST_CLASS_LABELS, LABOR, OVERHEAD
from src.modules.erp.accounting.ledger import books, common, statements
from src.modules.erp.accounting.opening import service as opening
from src.modules.erp.accounting.posting import consumer as posting_consumer
from src.modules.erp.accounting.posting import conversion
from src.modules.erp.accounting.posting import engine as posting_engine
from src.modules.erp.accounting.posting.consumer import NAME as POSTING_CONSUMER
from src.modules.erp.accounting.posting.rules import INVENTORY_ROLES, ITEM_TYPE_ROLES
from src.modules.erp.accounting.voucher import display, periods
from src.modules.erp.accounting.voucher.messages import PARTY_KIND_LABELS, yuan
from src.modules.erp.common import docs
from src.modules.erp.common.settings import opening_date
from src.modules.erp.costing import api as costing_api

POSTING_PENDING_PATH = "/erp/accounting/posting-pending"
VOUCHERS_PATH = "/erp/accounting/vouchers"
OPENING_PATH = "/erp/accounting/opening"
COST_CLOSE_PATH = "/erp/costing/close"
REVIEW_PATH = "/erp/accounting/review"

# 存貨、在製品科目與成本結算期末金額的容許差異（元；成本傳票逐月以分換算成元會累積捨入）
INVENTORY_TOLERANCE = 10
# 工費沒有分攤完的容許差異（元；只有人工的月份尾差可能落在工費科目上，Task 7 R-M1）
CONVERSION_TOLERANCE = 1
# 尾差科目本月淨額的提醒門檻（元）
ROUNDING_LIMIT = 100


@dataclass(frozen=True)
class Reason:
    text: str
    link: str | None = None
    required: bool = True
    fix: str | None = None
    # 單據種類（業務草稿）：沒有 `link` 時前端連到那種單據的清單頁
    kind: str | None = None

    def out(self) -> dict[str, Any]:
        out: dict[str, Any] = {"text": self.text, "link": self.link}
        if self.kind is not None:
            out["kind"] = self.kind
        return out


@dataclass(frozen=True)
class Documents:
    required: list[Reason]
    # 業務單據草稿（提醒，要勾選「日後處理」）：每種單據一條
    drafts: list[Reason]

    @property
    def ack_label(self) -> str | None:
        """「日後處理」的勾選文字；沒有業務草稿時 None。內容改變時需要重新勾選。"""
        if not self.drafts:
            return None
        what = "、".join(r.text for r in self.drafts)
        return f"本月還有 {what}，日後再處理"


def _key(company_id: uuid.UUID | str) -> uuid.UUID:
    return company_id if isinstance(company_id, uuid.UUID) else uuid.UUID(str(company_id))


def _month_end(yyyymm: str) -> Any:
    return docs.month_range(yyyymm)[1]


# --- 第 1 步：單據與入帳 ----------------------------------------------------------------------

_FAILED = text(
    "SELECT count(*) FROM acc_posting_log l"
    " JOIN evt_business_event e ON e.id = l.event_id"
    " WHERE l.company_id = :c AND l.status = 'failed' AND l.attempts > 0"
    " AND e.occurred_on < :end"
)
# 還沒被入帳讀取方處理的事件（游標之後）；讀取方每幾秒處理一次
_UNREAD = text(
    "SELECT count(*) FROM evt_business_event e"
    " WHERE e.company_id = :c AND e.occurred_on < :end"
    " AND e.seq > COALESCE((SELECT last_seq FROM evt_consumer_cursor"
    " WHERE consumer = :n AND company_id = :c), 0)"
)
_ORIGINAL_BEFORE_OPENING = text(
    "SELECT count(*) FROM acc_posting_log l JOIN evt_business_event e ON e.id = l.event_id"
    " WHERE l.company_id = :c AND l.status = 'skipped' AND l.code = :code"
    " AND e.occurred_on >= :start AND e.occurred_on < :end"
)
_DRAFT_VOUCHERS = text(
    "SELECT count(*) FROM acc_voucher WHERE company_id = :c AND period = :p AND status = 'draft'"
)


def documents(db: Session, company_id: uuid.UUID | str, yyyymm: str) -> Documents:
    cid = _key(company_id)
    end = _month_end(yyyymm)
    required: list[Reason] = []
    failed = int(db.execute(_FAILED, {"c": cid, "end": end}).scalar_one())
    if failed:
        required.append(
            Reason(f"還有 {failed} 筆入帳失敗", POSTING_PENDING_PATH, fix="去入帳待處理")
        )
    if posting_consumer.backfill_status(db, cid) == posting_consumer.DEAD:
        required.append(
            Reason(posting_consumer.BACKFILL_DEAD_SHORT, POSTING_PENDING_PATH, fix="去入帳待處理")
        )
    unread = int(db.execute(_UNREAD, {"c": cid, "end": end, "n": POSTING_CONSUMER}).scalar_one())
    if unread:
        required.append(Reason(f"還有 {unread} 筆單據正在等系統入帳，請稍後再看"))
    start = docs.month_range(yyyymm)[0]
    adjust = int(
        db.execute(
            _ORIGINAL_BEFORE_OPENING,
            {
                "c": cid,
                "code": posting_engine.CODE_ORIGINAL_BEFORE_OPENING,
                "start": start,
                "end": end,
            },
        ).scalar_one()
    )
    if adjust:
        required.append(
            Reason(
                f"本月有 {adjust} 筆作廢或折讓的原單據在開帳日之前，系統沒有自動沖回；"
                "請以調整傳票處理受影響的期初金額（例如應收帳款）",
                VOUCHERS_PATH,
                required=False,
                fix="新增調整傳票",
            )
        )
    drafts = int(db.execute(_DRAFT_VOUCHERS, {"c": cid, "p": yyyymm}).scalar_one())
    if drafts:
        required.append(
            Reason(f"還有 {drafts} 張傳票草稿還沒過帳", VOUCHERS_PATH, fix="看傳票草稿")
        )
    if periods.period_of(opening_date(db, cid)) == yyyymm:
        state, _voucher = opening.state_of(db, cid)
        if state == opening.DRAFT:
            required.append(
                Reason(
                    "期初餘額還沒完成（沒有期初餘額請選「從今天開始，沒有期初餘額」）",
                    OPENING_PATH,
                    fix="去期初餘額",
                )
            )
    required += [Reason(t) for t in preconditions.run(db, cid, yyyymm)]
    business = [
        Reason(f"{n} 張{docs.doc_table(kind).label}草稿", required=False, kind=kind)
        for kind, n in erp_api.draft_counts(db, cid, yyyymm).items()
    ]
    return Documents(required=required, drafts=business)


# --- 第 2 步：成本結算 ------------------------------------------------------------------------


def cost(db: Session, company_id: uuid.UUID | str, yyyymm: str) -> str:
    """成本結算的月份狀態（`costing.api.period_status`）。"""
    return costing_api.period_status(db, company_id, yyyymm)


def cost_reason() -> Reason:
    return Reason("成本還沒結算", COST_CLOSE_PATH, fix="去成本結算")


# --- 第 6 步：傳票確認 ------------------------------------------------------------------------

_PENDING_REVIEW = text(
    "SELECT count(*) FROM acc_voucher WHERE company_id = :c AND period = :p"
    " AND status = 'posted' AND review_status = 'pending'"
)
# 有委任記帳士：雲端版是 active 的事務所委任；自架版是直接指派、仍在公司的 bookkeeper 成員
# （雲端版不能直接指派 bookkeeper，見 `permissions.direct_roles`）
_HAS_BOOKKEEPER = text(
    "SELECT EXISTS (SELECT 1 FROM engagement WHERE company_id = :c AND status = 'active')"
    " OR EXISTS (SELECT 1 FROM membership m JOIN membership_role r"
    " ON r.company_id = m.company_id AND r.account_id = m.account_id"
    " WHERE m.company_id = :c AND m.status = 'active' AND r.role = 'bookkeeper')"
)


def has_bookkeeper(db: Session, company_id: uuid.UUID | str) -> bool:
    return bool(db.execute(_HAS_BOOKKEEPER, {"c": _key(company_id)}).scalar_one())


def pending_review(db: Session, company_id: uuid.UUID | str, yyyymm: str) -> int:
    return int(db.execute(_PENDING_REVIEW, {"c": _key(company_id), "p": yyyymm}).scalar_one())


# --- 第 7 步：數字檢查 ------------------------------------------------------------------------


class _Ledger:
    """到月底為止的累計餘額與本月發生額（`acc_balance`）。"""

    def __init__(self, db: Session, company_id: uuid.UUID, yyyymm: str) -> None:
        self.db = db
        self.company_id = company_id
        self.cal = common.Calendar(db, company_id)
        self.chart = common.Chart(db, company_id)
        self.through = self.cal.periods(None, self.cal.key(yyyymm))
        self.cumulative = common.sums(db, company_id, self.through)
        self.month = common.sums(db, company_id, [yyyymm] if yyyymm in self.through else [])
        self.roles = coa.role_map(db, company_id)

    def role_ids(self, *names: str) -> list[uuid.UUID]:
        return [self.roles[n] for n in names if n in self.roles]

    def debit_balance(self, account_ids: list[uuid.UUID], data: common.Sums | None = None) -> int:
        d, c = common.total(self.chart, self.cumulative if data is None else data, account_ids)
        return d - c

    def name(self, account_id: uuid.UUID) -> str:
        row = self.chart.get(account_id)
        return row.name if row is not None else ""


def _trial_balance(db: Session, company_id: uuid.UUID, yyyymm: str) -> Reason | None:
    # 不含決算調整時只排除本年度的 `yyyy13`（它在本月之後），所以這就是「到月底」的試算
    tb = books.trial_balance(
        db, company_id, yyyymm, yyyymm, basis=books.CUMULATIVE, include_adjustments=False
    )
    if tb["balanced"]:
        return None
    totals = tb["totals"]
    return Reason(
        f"試算不平衡：借方合計 {yuan(totals['debit'])} 元、貸方合計 {yuan(totals['credit'])} 元。"
        "這不應該發生，請聯絡系統管理員"
    )


def _cash_bank(ledger: _Ledger) -> list[Reason]:
    out: list[Reason] = []
    for aid in ledger.chart.expand(ledger.role_ids("cash", "bank")):
        row = ledger.chart.get(aid)
        if row is None or not row.postable:
            continue
        balance = ledger.debit_balance([aid])
        if balance < 0:
            out.append(
                Reason(
                    f"{row.name}月底是貸方餘額 {yuan(-balance)} 元（帳上的錢是負的），"
                    "可能漏記了收款或多記了付款",
                    required=False,
                )
            )
    return out


_PARTY_BALANCES = text(
    "SELECT party_kind, party_id, SUM(debit_total) AS d, SUM(credit_total) AS c"
    " FROM acc_balance WHERE company_id = :c AND period = ANY(:p) AND account_id = ANY(:a)"
    " AND party_id IS NOT NULL GROUP BY party_kind, party_id"
)


def _overpaid(ledger: _Ledger) -> list[Reason]:
    accounts = ledger.chart.expand(ledger.role_ids("ar"))
    if not accounts or not ledger.through:
        return []
    rows = ledger.db.execute(
        _PARTY_BALANCES, {"c": ledger.company_id, "p": ledger.through, "a": accounts}
    ).all()
    over = [(r.party_kind, r.party_id, int(r.c) - int(r.d)) for r in rows if r.c > r.d]
    if not over:
        return []
    names = display.party_names(ledger.db, ledger.company_id, {(k, p) for k, p, _ in over})
    return [
        Reason(
            f"{PARTY_KIND_LABELS.get(kind, '')} {names.get((kind, pid), '')} "
            f"溢付 {yuan(amount)} 元，可轉為預收或退款",
            required=False,
        )
        for kind, pid, amount in sorted(over, key=lambda o: names.get((o[0], o[1]), ""))
    ]


def _stock_values(ledger: _Ledger, payload: dict[str, Any]) -> list[Reason]:
    """存貨科目（依商品種類的角色）與成本結算的期末存貨；在製品與期末在製品。"""
    ending = payload.get("ending_inventory")
    cost_by_account: dict[uuid.UUID, int] = {}
    if isinstance(ending, dict):
        for item_type, by_kind in ending.items():
            role = ITEM_TYPE_ROLES.get(item_type)
            if role not in INVENTORY_ROLES or role not in ledger.roles:
                continue
            cents = sum(v for v in by_kind.values() if isinstance(v, int)) if by_kind else 0
            aid = ledger.roles[role]
            cost_by_account[aid] = cost_by_account.get(aid, 0) + cents
    out: list[Reason] = []
    for aid, cents in cost_by_account.items():
        book, cost_value = ledger.debit_balance([aid]), round_dollars(cents)
        if abs(book - cost_value) > INVENTORY_TOLERANCE:
            out.append(
                Reason(
                    f"{ledger.name(aid)}帳上 {yuan(book)} 元，成本結算的期末存貨是 "
                    f"{yuan(cost_value)} 元，差 {yuan(abs(book - cost_value))} 元",
                    required=False,
                )
            )
    wip_ending = payload.get("wip_ending_minor")
    if "wip" in ledger.roles and isinstance(wip_ending, int):
        aid = ledger.roles["wip"]
        book, cost_value = ledger.debit_balance([aid]), round_dollars(wip_ending)
        if abs(book - cost_value) > INVENTORY_TOLERANCE:
            out.append(
                Reason(
                    f"{ledger.name(aid)}帳上 {yuan(book)} 元，成本結算的期末在製品是 "
                    f"{yuan(cost_value)} 元，差 {yuan(abs(book - cost_value))} 元"
                    "（開帳時的在製品沒有輸入期初餘額、或月底成本傳票少了分錄時會這樣）",
                    required=False,
                )
            )
    return out


def _conversion(ledger: _Ledger, yyyymm: str) -> list[Reason]:
    """本月直接人工、製造費用的記帳金額與成本結算分攤的金額（`conversion.unallocated`）。"""
    left = conversion.unallocated(ledger.db, ledger.company_id, yyyymm)
    out: list[Reason] = []
    for cost_class, key in ((LABOR, "labor"), (OVERHEAD, "overhead")):
        diff = left[key]
        if abs(diff) <= CONVERSION_TOLERANCE:
            continue
        booked = sum(conversion.activity(ledger.db, ledger.company_id, yyyymm, cost_class).values())
        allocated = booked - diff
        label = COST_CLASS_LABELS[cost_class]
        if diff > 0:
            text_ = (
                f"本月{label}記帳 {yuan(booked)} 元，成本結算只分攤 {yuan(allocated)} 元，"
                f"差 {yuan(diff)} 元留在費用中"
            )
        else:
            text_ = (
                f"本月{label}記帳 {yuan(booked)} 元，成本結算分攤了 {yuan(allocated)} 元，"
                f"多分攤 {yuan(-diff)} 元"
            )
        out.append(Reason(text_, required=False))
    return out


def _rounding(ledger: _Ledger) -> list[Reason]:
    ids = ledger.role_ids("rounding")
    if not ids:
        return []
    net = ledger.debit_balance(ids, ledger.month)
    if abs(net) <= ROUNDING_LIMIT:
        return []
    return [
        Reason(
            f"{ledger.name(ids[0])}本月累積 {yuan(abs(net))} 元，超過 {ROUNDING_LIMIT} 元，"
            "可能有單據的金額算錯",
            required=False,
        )
    ]


def _suspense(ledger: _Ledger) -> list[Reason]:
    ids = ledger.role_ids("opening_suspense")
    if not ids:
        return []
    balance = ledger.debit_balance(ids)
    if balance == 0:
        return []
    return [
        Reason(
            f"{ledger.name(ids[0])}還有 {yuan(abs(balance))} 元餘額，請查明後轉到正確的科目",
            required=False,
        )
    ]


def _required_number_checks() -> tuple[Callable[[Session, uuid.UUID, str], Reason | None], ...]:
    """第 7 步必須通過的檢查（不通過就擋下結帳）。`numbers` 與 `numbers_blocking` 都只看這裡，
    新增必須的檢查只要加在這裡，月結的輕量版（`close_progress_light`）就不會漏掉。
    呼叫時才取函式（測試可以替換）。"""
    return (_trial_balance,)


def _required_numbers(db: Session, company_id: uuid.UUID, yyyymm: str) -> list[Reason]:
    out = []
    for check in _required_number_checks():
        found = check(db, company_id, yyyymm)
        if found is not None:
            assert found.required, "第 7 步必須的檢查要回傳必須的原因"
            out.append(found)
    return out


def numbers_blocking(db: Session, company_id: uuid.UUID | str, yyyymm: str) -> bool:
    """第 7 步是否擋下結帳：只算必須的檢查（`_required_number_checks`），不算提醒。"""
    return bool(_required_numbers(db, _key(company_id), yyyymm))


def numbers(
    db: Session, company_id: uuid.UUID | str, yyyymm: str, *, modules: tuple[str, ...]
) -> list[Reason]:
    cid = _key(company_id)
    reminders: list[Reason] = []
    ledger = _Ledger(db, cid, yyyymm)
    reminders += _cash_bank(ledger)
    reminders += _overpaid(ledger)
    if "inventory" in modules:
        payload = costing_api.closed_payload(db, cid, yyyymm)
        if payload is not None:
            reminders += _stock_values(ledger, payload)
            reminders += _conversion(ledger, yyyymm)
    reminders += _rounding(ledger)
    reminders += _suspense(ledger)
    # 必須的原因只能來自 `_required_number_checks`（輕量版只看那裡）
    if any(r.required for r in reminders):
        raise AssertionError("第 7 步的提醒不能是必須的原因，請加到 _required_number_checks")
    return _required_numbers(db, cid, yyyymm) + reminders


# --- 第 8 步：結帳摘要 ------------------------------------------------------------------------


def _figures(db: Session, company_id: uuid.UUID, period: str) -> dict[str, int]:
    report = statements.income_statement(
        db,
        company_id,
        period_from=period,
        period_to=period,
        compare_last_year=False,
        include_adjustments=False,
    )
    by_key = {s["key"]: s for s in report["sections"]}
    revenue = by_key["revenue"]["total"]["amount"]
    return {
        "revenue": revenue,
        "gross_profit": by_key["gross_profit"]["amount"],
        "net_income": report["net_income"],
    }


_FIGURE_LABELS = (("revenue", "營收"), ("gross_profit", "毛利"), ("net_income", "淨利"))


def _compare(now: int, before: int) -> str:
    if now == before:
        return "和上月相同"
    way = "多" if now > before else "少"
    return f"比上月{way} {yuan(abs(now - before))} 元"


def summary(db: Session, company_id: uuid.UUID | str, yyyymm: str) -> str:
    """「本月營收 320,000 元（比上月多 20,000 元）、毛利 …、淨利 …」；開帳月沒有上月可比。"""
    cid = _key(company_id)
    now = _figures(db, cid, yyyymm)
    prev = previous_month(yyyymm)
    before = _figures(db, cid, prev) if prev >= periods.period_of(opening_date(db, cid)) else None
    parts = []
    for key, label in _FIGURE_LABELS:
        part = f"{label} {yuan(now[key])} 元"
        if before is not None:
            part += f"（{_compare(now[key], before[key])}）"
        parts.append(part)
    return "本月" + "、".join(parts)


def previous_month(yyyymm: str) -> str:
    year, month = int(yyyymm[:4]), int(yyyymm[4:])
    return f"{year - 1:04d}12" if month == 1 else f"{year:04d}{month - 1:02d}"
