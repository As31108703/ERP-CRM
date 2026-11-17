"""會計測試的輔助：`AccUser` 在 `ErpUser` 之上加入會計的操作。

後續 Task 只新增方法，不改既有方法的行為。科目以「角色或代碼」指定：與科目代碼完全相同時
是那個科目，否則是身上有這個系統角色的科目（`system_roles`）。
"""

import base64
import uuid
from datetime import date, datetime
from typing import Any

import httpx
from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.platform import events
from tests.erp.helpers import OPENINGS, ErpUser, erp_ctx

ACC = "/api/v1/accounting"
ACC_SETTINGS = f"{ACC}/settings"
ACCOUNTS = f"{ACC}/accounts"
BANK_ACCOUNTS = f"{ACC}/bank-accounts"
VOUCHERS = f"{ACC}/vouchers"
OPENING = f"{ACC}/opening"
OPENING_ITEMS = f"{OPENING}/open-items"
RECEIPTS = f"{ACC}/receipts"
PAYMENTS = f"{ACC}/payments"
SETTLEMENTS = f"{ACC}/settlements"
CHECKS = f"{ACC}/checks"
OPEN_ITEMS = f"{ACC}/open-items"
BAD_DEBTS = f"{ACC}/bad-debts"
PARTY_BALANCE = f"{ACC}/party-balance"
EXPENSES = f"{ACC}/expenses"
EXPENSE_CATEGORIES = f"{ACC}/expense-categories"
INPUT_DOCS = f"{ACC}/input-docs"
ATTACHMENTS = f"{ACC}/attachments"
BANK_STATEMENTS = f"{ACC}/bank-statements"
BANK_LINES = f"{ACC}/bank-lines"
PAYOUTS = f"{ACC}/payouts"
PAYOUTS_STATEMENTS = f"{PAYOUTS}/statements"
CHANNEL_SETTLEMENTS = f"{ACC}/channel-settlements"
# 銀行對帳單測試檔的表頭（與匯入種類的欄位名稱完全相同，上傳後直接辨識）
STATEMENT_HEADER = ["交易日", "摘要", "支出", "存入", "餘額", "備註", "對方帳號"]

# 每列為（角色或代碼, 借, 貸），第 4 項可選往來對象 id
VoucherLine = tuple[str, int, int] | tuple[str, int, int, str]


class AccUser(ErpUser):
    """正式模式的使用者，加上會計的操作。"""

    def ready_books(self, industry: str = "retail", **kw: Any) -> str:
        """建立公司（啟用 accounting，並切換到這家公司），回傳公司 id。"""
        return self.ready(industry, **kw)

    def acc_settings(self) -> dict[str, Any]:
        return self.ok(self.get(ACC_SETTINGS))

    def accounts(self) -> list[dict[str, Any]]:
        return self.ok(self.get(f"{ACCOUNTS}?include_archived=true"))["items"]

    def acc_account_id(self, role: str) -> str:
        """角色或代碼對應的科目 id（代碼完全相同者優先）。

        （Task 1 原本叫 `account_id`，但 `User.account_id` 是登入帳號 id 的屬性，會蓋掉同名
        方法，所以改名。）"""
        items = self.accounts()
        for item in items:
            if item["code"] == role:
                return item["id"]
        found = [i["id"] for i in items if role in i.get("system_roles", [])]
        assert len(found) == 1, f"找不到角色或代碼 {role} 的科目"
        return found[0]

    def account(self, code: str) -> dict[str, Any]:
        """代碼對應的科目列（含封存的）。"""
        found = [i for i in self.accounts() if i["code"] == code]
        assert len(found) == 1, f"找不到代碼 {code} 的科目"
        return found[0]

    def add_child(self, parent_code: str, name: str, **fields: Any) -> dict[str, Any]:
        """在代碼為 `parent_code` 的科目下新增子科目，回傳寫入回應（含 `moved_roles`）。"""
        body = {"parent_id": self.account(parent_code)["id"], "name": name, **fields}
        return self.ok(self.post(ACCOUNTS, body))

    def bank_account(
        self, bank_code: str = "012", account_no: str = "1234-5678-9012", **fields: Any
    ) -> str:
        """新增銀行帳戶，回傳銀行帳戶 id（顯示名稱預設「台北富邦活存」）。"""
        body = {
            "bank_code": bank_code,
            "account_no": account_no,
            "display_name": "台北富邦活存",
            **fields,
        }
        return self.create_doc(BANK_ACCOUNTS, body)

    def bank_accounts(self) -> list[dict[str, Any]]:
        return self.ok(self.get(f"{BANK_ACCOUNTS}?include_archived=true"))["items"]

    def bank_account_code(self, bank_id: str) -> str:
        """銀行帳戶自動建立的科目代碼（`bank` 角色母科目的細項，由系統編號）。"""
        [row] = [b for b in self.bank_accounts() if b["id"] == bank_id]
        return row["account_code"]

    def role_account(self, role: str) -> dict[str, Any]:
        """身上有這個系統角色的科目列（含餘額）。"""
        account_id = self.acc_account_id(role)
        [row] = [a for a in self.accounts() if a["id"] == account_id]
        return row

    def party_kind(self, party_id: str) -> str:
        """往來對象 id 的種類：通路帳號為 `channel`，crm 紀錄依集合（customers → customer）。"""
        with self.engine.connect() as conn:
            channel = conn.execute(
                text("SELECT 1 FROM sal_channel_account WHERE id = :i"), {"i": party_id}
            ).first()
            if channel is not None:
                return "channel"
            collection = conn.execute(
                text("SELECT collection FROM crm_record WHERE id = :i"), {"i": party_id}
            ).scalar_one()
        return collection.removesuffix("s")

    def voucher_line(self, line: VoucherLine) -> dict[str, Any]:
        out: dict[str, Any] = {
            "account_id": self.acc_account_id(line[0]),
            "debit": line[1],
            "credit": line[2],
        }
        if len(line) == 4:
            party = line[3]
            out["party_kind"] = self.party_kind(party)
            out["party_id"] = party
        return out

    def post_voucher(
        self,
        date: str,
        lines: list[VoucherLine],
        summary: str = "測試",
        period: str | None = None,
    ) -> str:
        """新增並過帳一張手動傳票，回傳傳票 id。"""
        body: dict[str, Any] = {
            "voucher_date": date,
            "summary": summary,
            "lines": [self.voucher_line(line) for line in lines],
        }
        if period is not None:
            body["period"] = period
        voucher_id = self.create_doc(VOUCHERS, body)
        res = self.verb(VOUCHERS, voucher_id, "post")
        assert res.status_code == 200, res.text
        return voucher_id

    # --- 傳票核心（Task 4） --------------------------------------------------------------

    def books(self, opening: str = "2026-10-01", industry: str = "retail") -> str:
        """建立公司並把開帳日設在 `opening`（測試用固定的月份，不受今天日期影響）。"""
        company = self.ready_books(industry)
        self.set_opening(opening)
        return company

    def voucher_body(
        self, date: str, lines: list[VoucherLine], summary: str = "測試"
    ) -> dict[str, Any]:
        return {
            "voucher_date": date,
            "summary": summary,
            "lines": [self.voucher_line(line) for line in lines],
        }

    def draft_voucher(self, date: str, lines: list[VoucherLine], summary: str = "測試") -> str:
        return self.create_doc(VOUCHERS, self.voucher_body(date, lines, summary))

    def try_post_voucher(
        self, date: str, lines: list[VoucherLine], summary: str = "測試"
    ) -> httpx.Response:
        """建立草稿後過帳，回傳過帳的回應（給檢查錯誤的測試）。"""
        voucher_id = self.draft_voucher(date, lines, summary)
        return self.post(f"{VOUCHERS}/{voucher_id}/post", {})

    def voucher(self, voucher_id: str) -> dict[str, Any]:
        return self.doc(VOUCHERS, voucher_id)

    def lock_period(
        self,
        period: str,
        *,
        label: str = "記帳士 王小明",
        role: str | None = "bookkeeper",
        at: datetime | None = None,
    ) -> None:
        """直接把總帳期間設為鎖定（月結的 Task 之前用）。`at` 預設為台北時間 12/05 10:00。"""
        when = at or datetime.fromisoformat("2026-12-05T10:00:00+08:00")
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO acc_period (company_id, period, status, locked_at,"
                    " locked_by_label, locked_by_role, updated_at)"
                    " VALUES (:c, :p, 'locked', :at, :label, :role, now())"
                    " ON CONFLICT (company_id, period) DO UPDATE SET status = 'locked',"
                    " locked_at = :at, locked_by_label = :label, locked_by_role = :role"
                ),
                {"c": self.company_id, "p": period, "at": when, "label": label, "role": role},
            )

    # --- 期初餘額（Task 5） --------------------------------------------------------------

    def opening(self) -> dict[str, Any]:
        return self.ok(self.get(OPENING))

    def save_opening(self, lines: list[tuple[str, int, int]]) -> httpx.Response:
        """存期初餘額草稿：每列（角色或代碼, 借, 貸），帶目前的 row_version。"""
        body = {
            "lines": [
                {"account_id": self.acc_account_id(a), "debit": d, "credit": c} for a, d, c in lines
            ]
        }
        version = self.opening()["row_version"]
        return self.patch(OPENING, body, record_version=version)

    def post_opening(self, suspense: bool | None = None) -> httpx.Response:
        body = {} if suspense is None else {"suspense": suspense}
        return self.post(f"{OPENING}/post", body)

    def add_opening_item(
        self,
        side: str,
        party_id: str | None,
        open_amount: int,
        *,
        doc_no: str = "OPENING",
        doc_date: str = "2026-10-20",
        original_amount: int | None = None,
        **fields: Any,
    ) -> httpx.Response:
        body: dict[str, Any] = {
            "side": side,
            "party_id": party_id,
            "doc_no": doc_no,
            "doc_date": doc_date,
            "original_amount": original_amount or open_amount,
            "open_amount": open_amount,
            **fields,
        }
        return self.post(OPENING_ITEMS, body)

    def stock_opening(self, minor: int, item_type: str = "goods") -> str:
        """過帳一張庫存期初開帳單：一個 `item_type` 的商品，數量 1、成本 `minor` 分。"""
        item = self.item(f"期初{item_type}", item_type=item_type)
        body = {
            "lines": [
                {
                    "item_id": item,
                    "warehouse_id": self.main_warehouse(),
                    "qty": "1",
                    "unit_cost_minor": minor,
                }
            ]
        }
        return self.post_doc(OPENINGS, body)

    # --- 自動入帳（Task 6） ----------------------------------------------------------------

    def posting_pending(self) -> list[dict[str, Any]]:
        """入帳待處理清單（`GET /accounting/posting/pending` 的 items）。"""
        return self.ok(self.get(f"{POSTING}/pending"))["items"]

    # --- 應收應付（Task 9） --------------------------------------------------------------

    def post_entry(self, date: str, lines: list[dict[str, Any]], summary: str = "測試") -> str:
        """新增並過帳一張手動傳票；`lines` 每列是 `{role, debit?, credit?, party?, due_date?}`。"""
        body_lines = []
        for line in lines:
            out: dict[str, Any] = {
                "account_id": self.acc_account_id(line["role"]),
                "debit": line.get("debit", 0),
                "credit": line.get("credit", 0),
            }
            if line.get("party") is not None:
                out["party_kind"] = self.party_kind(line["party"])
                out["party_id"] = line["party"]
            if line.get("due_date") is not None:
                out["due_date"] = line["due_date"]
            body_lines.append(out)
        body = {"voucher_date": date, "summary": summary, "lines": body_lines}
        voucher_id = self.create_doc(VOUCHERS, body)
        res = self.verb(VOUCHERS, voucher_id, "post")
        assert res.status_code == 200, res.text
        return voucher_id

    def voucher_item(self, voucher_id: str, role: str | None = None) -> str:
        """傳票過帳時建立的未沖項目 id（有多筆時以角色指定科目）。"""
        sql = (
            "SELECT i.id, i.account_id FROM acc_open_item i JOIN acc_voucher_line l"
            " ON l.company_id = i.company_id AND l.id = i.origin_voucher_line_id"
            " WHERE l.voucher_id = :v"
        )
        with self.engine.connect() as conn:
            rows = conn.execute(text(sql), {"v": voucher_id}).all()
        if role is not None:
            account = self.acc_account_id(role)
            rows = [r for r in rows if str(r.account_id) == account]
        assert len(rows) == 1, rows
        return str(rows[0].id)

    def receivable(
        self, customer: str, amount: int, date: str = "2026-11-01", due: str | None = None
    ) -> str:
        """手動記一筆客戶的應收（借應收、貸銷貨收入），回傳未沖項目 id。"""
        voucher = self.post_entry(
            date,
            [
                {"role": "ar", "debit": amount, "party": customer, "due_date": due or date},
                {"role": "sales_revenue", "credit": amount},
            ],
        )
        return self.voucher_item(voucher)

    def payable(
        self, supplier: str | None, amount: int, date: str = "2026-11-01", due: str | None = None
    ) -> str:
        """手動記一筆應付（借進貨費用、貸應付；沒有供應商時貸其他應付），回傳未沖項目 id。"""
        role = "ap" if supplier is not None else "other_payable"
        voucher = self.post_entry(
            date,
            [
                {"role": "purchase_expense", "debit": amount},
                {"role": role, "credit": amount, "party": supplier, "due_date": due or date},
            ],
        )
        return self.voucher_item(voucher)

    def open_item(self, item_id: str) -> dict[str, Any]:
        with self.engine.connect() as conn:
            row = conn.execute(
                text("SELECT * FROM acc_open_item WHERE id = :i"), {"i": item_id}
            ).one()
        return dict(row._mapping)

    def doc_voucher_lines(
        self, base: str, doc_id: str, index: int = 0
    ) -> dict[tuple[str, str], int]:
        """單據第 `index` 張傳票的明細：{(科目 id, "debit"|"credit"): 金額}（同科目同邊合計）。"""
        voucher_id = self.doc(base, doc_id)["vouchers"][index]["id"]
        out: dict[tuple[str, str], int] = {}
        for line in self.voucher(voucher_id)["lines"]:
            side = "debit" if line["debit"] else "credit"
            key = (line["account"]["id"], side)
            out[key] = out.get(key, 0) + (line["debit"] or line["credit"])
        return out

    def bank_sub_account(self, bank_id: str) -> str:
        """銀行帳戶的科目 id。"""
        [row] = [b for b in self.bank_accounts() if b["id"] == bank_id]
        return row["account_id"]

    # --- 費用、進項憑證與附件（Task 10） ----------------------------------------------------

    def expense_body(self, account: str, amount: int, **fields: Any) -> dict[str, Any]:
        """費用單的 body：`account` 是角色或代碼；預設收據、現金付、11/05。"""
        body: dict[str, Any] = {
            "doc_date": "2026-11-05",
            "account_id": self.acc_account_id(account),
            "description": "測試費用",
            "amount": amount,
            "evidence": "receipt",
            "paid": "paid",
            "pay_from": "cash",
            "attachment_ids": [],
        }
        body.update(fields)
        return body

    def expense(self, account: str, amount: int, *, post: bool = True, **fields: Any) -> str:
        """新增（預設並確認）一張費用單，回傳費用單 id。"""
        expense_id = self.create_doc(EXPENSES, self.expense_body(account, amount, **fields))
        if post:
            res = self.verb(EXPENSES, expense_id, "post")
            assert res.status_code == 200, res.text
        return expense_id

    def upload(self, data: bytes, file_name: str = "發票.jpg") -> httpx.Response:
        content = base64.b64encode(data).decode("ascii")
        return self.post(ATTACHMENTS, {"file_name": file_name, "content_base64": content})

    def input_docs(self, vat_period: str = "11512") -> dict[str, Any]:
        return self.ok(self.get(f"{INPUT_DOCS}?vat_period={vat_period}"))

    # --- 銀行對帳（Task 15） ----------------------------------------------------------------

    def statement_csv(
        self, rows: list[list[Any]], header: list[str] | None = None, encoding: str = "utf-8-sig"
    ) -> bytes:
        """對帳單 CSV：每列（交易日, 摘要, 支出, 存入, 餘額[, 備註[, 對方帳號]]）。"""
        lines = [header or STATEMENT_HEADER, *[[str(c) for c in r] for r in rows]]
        return "\n".join(",".join(cells) for cells in lines).encode(encoding)

    def import_statement(
        self,
        rows: list[list[Any]],
        bank_id: str | None = None,
        *,
        file_name: str = "對帳單.csv",
    ) -> str:
        """上傳並確認一份對帳單（表頭用 `STATEMENT_HEADER`），回傳對帳單 id。"""
        params = {"bank_account_id": bank_id} if bank_id else {}
        batch = self.upload_import(
            "bank_statement", self.statement_csv(rows), params, file_name=file_name
        )
        res = self.import_verb(batch, "confirm")
        assert res.status_code == 200, res.text
        return self.import_batch(batch)["result"]["statement_id"]

    def statement(self, statement_id: str) -> dict[str, Any]:
        return self.ok(self.get(f"{BANK_STATEMENTS}/{statement_id}"))

    def statement_line(self, statement_id: str, txn_date: str, amount: int) -> dict[str, Any]:
        """對帳單上交易日與金額相符的那一筆明細（要恰好一筆）。"""
        found = [
            line
            for line in self.statement(statement_id)["lines"]
            if line["txn_date"] == txn_date and line["amount"] == amount
        ]
        assert len(found) == 1, found
        return found[0]

    # --- 平台撥款（Task 16） ----------------------------------------------------------------

    def ingest_payout(self, body: dict[str, Any]) -> str:
        """以 `POST /payouts/statements`（`payout.ingest`）寫入撥款資料，回傳撥款資料 id。"""
        return self.create_doc(PAYOUTS_STATEMENTS, body)

    def payout(self, statement_id: str) -> dict[str, Any]:
        return self.ok(self.get(f"{PAYOUTS}/{statement_id}"))

    def payout_verb(
        self, statement_id: str, verb: str, body: dict[str, Any] | None = None
    ) -> httpx.Response:
        return self.post(f"{PAYOUTS}/{statement_id}/{verb}", body if body is not None else {})

    def clearing_account(self, name: str) -> dict[str, Any]:
        """通路待撥款細項（科目名稱「{通路名稱}待撥款」）的科目列（含餘額）。"""
        found = [a for a in self.accounts() if a["name"] == name]
        assert len(found) == 1, found
        return found[0]


# --- 自動入帳（Task 6） -----------------------------------------------------------------------

POSTING = f"{ACC}/posting"
POSTING_CONSUMER = "accounting.posting"


def emit_test_event(
    engine: Engine,
    settings: Settings,
    company_id: str,
    event_type: str,
    payload: dict[str, Any],
    *,
    doc: tuple[str, str, str | None] | None = None,
    occurred_on: date | None = None,
    reverses_event_id: int | None = None,
    actor_account_id: str | uuid.UUID | None = None,
) -> int:
    """直接寫入一筆業務事件（測試用），回傳事件 id。`doc` 是（單據種類, id, 單號）；
    `occurred_on` 預設今天（台北）；`actor_account_id` 是觸發的人（系統身分代表他寫入）。"""
    with erp_ctx(engine, settings, company_id) as ctx:
        ctx.actor_kind = "system"
        ctx.on_behalf_of_account_id = (
            uuid.UUID(str(actor_account_id)) if actor_account_id is not None else None
        )
        ref = events.DocRef(doc[0], uuid.UUID(doc[1]), doc[2]) if doc is not None else None
        return events.emit(
            ctx,
            event_type,
            ref,
            payload,
            reverses_event_id=reverses_event_id,
            occurred_on=occurred_on or ctx.now.astimezone(events.TAIPEI).date(),
        )


def consume_all(engine: Engine, settings: Settings) -> int:
    """讓入帳讀取方處理完所有還沒處理的事件，回傳處理的筆數。"""
    total = 0
    while (done := events.consume(engine, POSTING_CONSUMER, settings=settings)) > 0:
        total += done
    return total


def posting_logs(engine: Engine, event_id: int | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM acc_posting_log"
    params: dict[str, Any] = {}
    if event_id is not None:
        sql += " WHERE event_id = :e"
        params["e"] = event_id
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql + " ORDER BY seq"), params)]


# --- 平台撥款（Task 16） ----------------------------------------------------------------------


def channel_shipments(
    engine: Engine,
    settings: Settings,
    company_id: str,
    channel_id: str,
    orders: list[tuple[str, int]],
    occurred_on: date,
) -> None:
    """直接寫入通路出貨事件（每筆（平台訂單編號, 含稅總額），應稅 5%）並入帳：每筆在
    （通路帳號, 平台訂單編號）產生一筆應收。"""
    for no, total in orders:
        net = round(total / 1.05)
        payload = {
            "order_id": str(uuid.uuid4()),
            "customer_id": None,
            "channel_account_id": channel_id,
            "channel_order_no": no,
            "payment_status": "unpaid",
            "due_date": occurred_on.isoformat(),
            "net_by_tax": {"taxable": net, "zero_rated": 0, "exempt": 0},
            "tax": total - net,
            "total": total,
            "deposit_applied": {"net": 0, "tax": 0},
        }
        doc = ("sal_shipment", str(uuid.uuid4()), f"SH-{no}")
        emit_test_event(
            engine,
            settings,
            company_id,
            "sales.shipment_posted",
            payload,
            doc=doc,
            occurred_on=occurred_on,
        )
    consume_all(engine, settings)
