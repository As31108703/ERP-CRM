"""電子發票測試的輔助：`EinvUser` 在 `AccUser` 之上加入電子發票的操作。

後續 Task 只新增方法，不改既有方法的行為。
"""

import uuid
from typing import Any

from fastapi import FastAPI
from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.modules.erp import invoice_requests
from src.platform import jobs, pipeline
from src.platform.context import CommandContext
from tests.erp.accounting.helpers import AccUser
from tests.erp.system_helpers import EMIT

SELLER = {
    "seller_name": "測試商行有限公司",
    "seller_address": "臺北市中正區重慶南路一段 1 號",
    "person_in_charge": "王大明",
    "phone": "02-2345-6789",
}
# run_jobs 的上限：超過表示工作一直重新排入（測試寫錯或程式無窮重試）
MAX_JOBS = 500


class EinvUser(AccUser):
    """正式模式的使用者，加上電子發票的操作。"""

    def __init__(self, app: FastAPI, engine: Engine, email: str, *, create: bool = True) -> None:
        super().__init__(app, engine, email, create=create)
        self.app_settings: Settings = app.state.settings

    def ready_einvoice(self, industry: str = "retail", live: bool = True) -> str:
        """建立公司（啟用 einvoice），直接寫入賣方資料與設定狀態，回傳公司 id。

        `live=True` 為已啟用（`live`，測試與正式連線都確認過）；`live=False` 為設定中
        （`testing`：賣方資料已填，還沒切換為正式），發票會建立但暫不送出。"""
        company_id = self.ready_books(industry)
        status = "live" if live else "testing"
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE einvoice_setting SET seller_name = :seller_name, "
                    "seller_address = :seller_address, person_in_charge = :person_in_charge, "
                    "phone = :phone, status = :status, test_ok_at = now(), "
                    "live_ok_at = CASE WHEN :live THEN now() END, "
                    "activated_at = CASE WHEN :live THEN now() END, "
                    "activated_by = CASE WHEN :live THEN CAST(:account AS uuid) END, "
                    "row_version = row_version + 1, updated_at = now() "
                    "WHERE company_id = :c"
                ),
                {
                    **SELLER,
                    "status": status,
                    "live": live,
                    "account": str(self.account_id),
                    "c": company_id,
                },
            )
        return company_id

    def make_request(
        self,
        kind: str,
        content: dict[str, Any],
        *,
        source_kind: str = "shipment",
        source_id: uuid.UUID | None = None,
    ) -> int:
        """以系統身分寫入一筆子專案 2 的發票請求（同交易呼叫已登記的處理器），回傳請求 id。

        沒給 `source_id` 時產生新的 uuid，單號依來源種類產生（裁定 R-7）。"""
        assert self.company_id is not None, "請先建立公司"
        assert source_kind in invoice_requests.SOURCE_KINDS
        source = source_id or uuid.uuid4()
        doc_no = f"{source_kind[:2].upper()}-T-{source.hex[:8]}"

        def handler(ctx: CommandContext, _payload: dict[str, Any]) -> str:
            row = invoice_requests.create(
                ctx,
                kind=kind,
                source_kind=source_kind,
                source_id=source,
                source_doc_no=doc_no,
                content=content,
            )
            return str(row.id)

        result = pipeline.run_system(
            self.engine,
            self.app_settings,
            company_id=uuid.UUID(self.company_id),
            action=EMIT,
            handler=handler,
            payload={},
            key=uuid.uuid4().hex,
        )
        assert result.result is not None
        return int(result.result)

    def run_jobs(self, kind: str | None = None) -> int:
        """反覆執行背景工作直到沒有可執行的工作，回傳執行的件數。"""
        total = 0
        while jobs.run_once(self.engine, self.app_settings, kind=kind):
            total += 1
            assert total <= MAX_JOBS, "背景工作一直沒有做完"
        return total

    def invoice(self, invoice_id: uuid.UUID | str) -> dict[str, Any]:
        """發票主檔的資料列（直接讀資料庫）。"""
        with self.engine.connect() as conn:
            row = (
                conn.execute(text("SELECT * FROM einvoice WHERE id = :i"), {"i": str(invoice_id)})
                .mappings()
                .one()
            )
        return dict(row)
