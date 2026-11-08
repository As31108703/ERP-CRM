"""會計測試的輔助：`AccUser` 在 `ErpUser` 之上加入會計的操作。

後續 Task 只新增方法，不改既有方法的行為。科目以「角色或代碼」指定：與科目代碼完全相同時
是那個科目，否則是身上有這個系統角色的科目（`system_roles`）。
"""

from typing import Any

from sqlalchemy import text

from tests.erp.helpers import ErpUser

ACC = "/api/v1/accounting"
ACC_SETTINGS = f"{ACC}/settings"
ACCOUNTS = f"{ACC}/accounts"
VOUCHERS = f"{ACC}/vouchers"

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

    def account_id(self, role: str) -> str:
        """角色或代碼對應的科目 id（代碼完全相同者優先）。"""
        items = self.accounts()
        for item in items:
            if item["code"] == role:
                return item["id"]
        found = [i["id"] for i in items if role in i.get("system_roles", [])]
        assert len(found) == 1, f"找不到角色或代碼 {role} 的科目"
        return found[0]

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
            "account_id": self.account_id(line[0]),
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
