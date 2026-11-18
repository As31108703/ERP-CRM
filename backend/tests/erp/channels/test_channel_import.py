"""平台報表上傳、預檢與背景寫入（子專案 5 Task 7，Review Focus 1、5）。

用真正的蝦皮轉接器（不用 `fake_platform`，裁定 R-16）與 `tests/fixtures/channels` 的測試檔。
"""

import threading
import uuid
from collections.abc import Iterator, Sequence
from typing import Any, ClassVar

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.core.problem import Problem
from src.modules.channels import ingest as ingest_module
from src.modules.channels.adapters.base import FileKind
from src.modules.channels.imports import commit_job, detect
from src.modules.channels.imports.commit_job import JOB_KIND
from src.modules.channels.unified import UnifiedOrder
from src.platform import jobs
from src.platform.context import CommandContext
from tests.erp.channels import fixture_builder as fb
from tests.erp.channels.helpers import ChnUser, FakeAdapter, registered
from tests.erp.helpers import add_member
from tests.prod_helpers import TAX_IDS, error

BIG5 = "shopee_orders_big5.csv"
BOM = "shopee_orders_utf8bom.csv"
XLSX = "shopee_orders.xlsx"
ORDER_IDS = [o["source"]["external_order_id"] for o in fb.EXPECTED]
HEADLINE = "這是蝦皮訂單報表，共 5 筆：新訂單 5 筆、已存在 0 筆（其中 0 筆狀態有更新）"


def _file(name: str) -> bytes:
    return (fb.FIXTURES / name).read_bytes()


@pytest.fixture
def shop(chn_owner: ChnUser) -> ChnUser:
    chn_owner.ready_channels()
    chn_owner.channel_account("shopee", "蝦皮旗艦店")
    for code in ("A001", "A002", "A003"):
        chn_owner.item(code)
    return chn_owner


def _count(user: ChnUser, table: str) -> int:
    column = "company_id" if table in ("evt_business_event", "imp_batch") else "workspace_id"
    rows = user.rows(f"SELECT count(*) AS n FROM {table} WHERE {column} = :c", c=user.company_id)
    return int(rows[0]["n"])


def _upload(user: ChnUser, name: str = BIG5, account: str | None = None) -> dict[str, Any]:
    return user.ok(user.upload_report(_file(name), name, account))


def _confirm(user: ChnUser, batch_id: str) -> None:
    user.ok(user.confirm_import(batch_id))


def _progress(user: ChnUser, batch_id: str) -> dict[str, Any]:
    return user.import_summary(batch_id)["progress"]


def test_detect_without_choosing_platform(shop: ChnUser):
    account = shop.last_channel_account_id
    out = _upload(shop, BIG5)
    assert out["channel_account_id"] == account
    assert out["import_kind"] == "channel_orders_shopee"
    assert out["label"] == "蝦皮訂單報表"
    summary = shop.import_summary(out["batch_id"])
    assert summary["headline"] == HEADLINE
    assert summary["sentence"] == "會新增 5 筆訂單，1 筆需要你處理"
    assert summary["channel_account"] == {"id": account, "display_name": "蝦皮旗艦店"}
    assert summary["orders"] == {
        "total": 5,
        "new": 5,
        "existing": 0,
        "status_update": 0,
        "older_skipped": 0,
        "attention": 1,
        "skipped": 0,
    }
    assert summary["unparsable_rows"] == 0
    (item,) = summary["attention_items"]
    assert item["code"] == "sku_missing" and item["external_order_id"] == "2411010004DDDD"
    assert item["level"] == "warning"
    assert "貼紙" in item["text"]["problem"] and item["text"]["fix"]
    assert summary["progress"] is None and summary["previous_upload"] is None

    for name in (BOM, XLSX):
        other = shop.import_summary(_upload(shop, name)["batch_id"])
        assert other["headline"] == HEADLINE
        assert other["orders"] == summary["orders"]
        assert other["attention_items"] == summary["attention_items"]


def test_preview_writes_nothing(shop: ChnUser):
    events = _count(shop, "evt_business_event")
    _upload(shop)
    assert _count(shop, "channel_order") == 0
    assert _count(shop, "sal_order") == 0
    assert _count(shop, "evt_business_event") == events == 0


def _run_concurrently(user: ChnUser) -> None:
    errors: list[BaseException] = []

    def worker(name: str) -> None:
        try:
            while jobs.run_once(user.engine, user.app_settings, kind=JOB_KIND, worker_id=name):
                pass
        except BaseException as exc:  # pragma: no cover - 失敗時讓測試看到
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors


def test_reupload_and_concurrent_commit_single_order(shop: ChnUser):
    first = _upload(shop)["batch_id"]
    _confirm(shop, first)
    assert _progress(shop, first)["status"] == "queued"
    shop.run_jobs()
    assert _progress(shop, first) == {"status": "done", "total": 5, "done": 5, "failed": 0}
    assert _count(shop, "channel_order") == 5
    assert _count(shop, "sal_order") == 4
    assert shop.attention_count()["total"] == 1
    account = shop.channel_account_view(shop.last_channel_account_id or "")
    assert account["last_import_at"] is not None

    again = _upload(shop)["batch_id"]
    summary = shop.import_summary(again)
    assert summary["previous_upload"]["by_name"] == "測試帳號"
    assert summary["orders"]["existing"] == 5 and summary["orders"]["new"] == 0
    assert summary["headline"].startswith("這是蝦皮訂單報表，共 5 筆：新訂單 0 筆、已存在 5 筆")
    _confirm(shop, again)
    shop.run_jobs()
    assert _count(shop, "channel_order") == 5
    assert _count(shop, "sal_order") == 4

    # 同一份檔案建兩個批次、同時確認，兩個工作程序同時寫入
    batches = [_upload(shop, XLSX)["batch_id"], _upload(shop, BOM)["batch_id"]]
    for batch_id in batches:
        _confirm(shop, batch_id)
    _run_concurrently(shop)
    for batch_id in batches:
        assert _progress(shop, batch_id)["done"] == 5
    per_order = shop.rows(
        "SELECT external_order_id, count(*) AS n, count(sales_order_id) AS so "
        "FROM channel_order WHERE workspace_id = :c GROUP BY external_order_id",
        c=shop.company_id,
    )
    assert sorted(r["external_order_id"] for r in per_order) == sorted(ORDER_IDS)
    assert all(r["n"] == 1 for r in per_order)
    assert sum(r["so"] for r in per_order) == 4
    assert _count(shop, "sal_order") == 4


def test_resume_after_crash(shop: ChnUser, monkeypatch: pytest.MonkeyPatch):
    batch_id = _upload(shop)["batch_id"]
    _confirm(shop, batch_id)
    real = ingest_module.ingest
    failed: list[str] = []

    def flaky(ctx: CommandContext, order: UnifiedOrder) -> Any:
        if order.source.external_order_id == ORDER_IDS[2] and not failed:
            failed.append(order.source.external_order_id)
            raise RuntimeError("模擬工作程序當掉")
        return real(ctx, order)

    monkeypatch.setattr(ingest_module, "ingest", flaky)
    shop.run_jobs()
    assert failed == [ORDER_IDS[2]]
    assert _progress(shop, batch_id) == {"status": "running", "total": 5, "done": 2, "failed": 0}
    status = shop.rows("SELECT status, last_error FROM bg_job WHERE kind = :k", k=JOB_KIND)
    assert [r["status"] for r in status] == ["failed"]
    # 等退避時間到（直接把工作改成現在可執行）再跑一次
    with shop.engine.begin() as conn:
        conn.execute(text("UPDATE bg_job SET run_after = now() WHERE kind = :k"), {"k": JOB_KIND})
    shop.run_jobs()
    assert _progress(shop, batch_id) == {"status": "done", "total": 5, "done": 5, "failed": 0}
    assert _count(shop, "channel_order") == 5
    assert _count(shop, "sal_order") == 4
    revisions = shop.rows(
        "SELECT count(*) AS n FROM channel_order_revision WHERE workspace_id = :c",
        c=shop.company_id,
    )
    assert revisions[0]["n"] == 5


def test_ambiguous_account_requires_choice(shop: ChnUser):
    second = shop.channel_account("shopee", "蝦皮二店")
    res = shop.upload_report(_file(BIG5), BIG5)
    assert error(res) == (409, "channel_account_required")
    body = res.json()["error"]
    assert body["message"] == "這份蝦皮報表是哪個賣場的？請選擇"
    assert body["detail"]["kind"] == "shopee"
    assert {a["display_name"] for a in body["detail"]["accounts"]} == {"蝦皮旗艦店", "蝦皮二店"}
    assert _count(shop, "imp_batch") == 0
    chosen = _upload(shop, BIG5, second)
    assert chosen["channel_account_id"] == second


class _SettlementAdapter(FakeAdapter):
    HEADERS: ClassVar[tuple[str, ...]] = ("撥款編號", "撥款日期", "撥款金額")

    def detect(self, header: Sequence[str], filename: str) -> FileKind | None:
        if set(self.HEADERS) <= {h.strip() for h in header}:
            return self.file_kinds()[0]
        return None


@pytest.fixture
def settlement_kind() -> Iterator[FakeAdapter]:
    fk = FileKind("settlement", "momo_store", "settlement_momo_store", "測試撥款報表")
    adapter = _SettlementAdapter("momo_store", ("file_settlement",), file_kinds=[fk])
    with registered(adapter):
        yield adapter


def test_unknown_and_settlement_files(shop: ChnUser, settlement_kind: FakeAdapter):
    res = shop.upload_report("名稱,數量\r\n茶葉,1\r\n".encode(), "random.csv")
    assert error(res) == (422, "file_kind_unknown")
    assert "訂單報表" in res.json()["error"]["message"]
    csv = fb.csv_text([list(_SettlementAdapter.HEADERS), ["P001", "2026-11-01", "100"]])
    res = shop.upload_report(csv.encode("utf-8"), "payout.csv")
    assert error(res) == (409, "file_is_settlement")
    assert _count(shop, "imp_batch") == 0


def test_other_company_account_hidden(shop: ChnUser, erp_app: TestClient, prod_engine: Engine):
    other = ChnUser(erp_app.app, prod_engine, "other@example.com")
    other.ready_channels(tax_id=TAX_IDS[1])
    foreign = other.channel_account("shopee", "別家的蝦皮")
    res = shop.upload_report(_file(BIG5), BIG5, foreign)
    assert error(res) == (404, "record_missing")
    res = shop.upload_report(_file(BIG5), BIG5, str(uuid.uuid4()))
    assert error(res) == (404, "record_missing")
    website = shop.channel_account("website", "官網")
    res = shop.upload_report(_file(BIG5), BIG5, website)
    assert error(res) == (404, "record_missing")
    assert _count(shop, "imp_batch") == 0
    # 別家公司的批次摘要也是 404
    batch_id = _upload(other, BIG5)["batch_id"]
    res = shop.get(f"/api/v1/channels/imports/{batch_id}/summary")
    assert error(res) == (404, "import_batch_missing")


def test_upload_permission(shop: ChnUser, erp_app: TestClient, prod_engine: Engine):
    accountant = ChnUser(erp_app.app, prod_engine, "accountant@example.com")
    add_member(prod_engine, accountant, shop.company_id or "", "accountant")
    res = accountant.upload_report(_file(BIG5), BIG5)
    assert error(res) == (403, "permission_denied")
    batch_id = _upload(shop)["batch_id"]
    # 會計可以看預檢摘要（channels:read），但不能確認
    assert accountant.import_summary(batch_id)["headline"] == HEADLINE
    assert error(accountant.confirm_import(batch_id)) == (403, "permission_denied")


def test_archived_account_is_row_error(shop: ChnUser):
    account = shop.last_channel_account_id or ""
    with shop.engine.begin() as conn:
        conn.execute(
            text("UPDATE sal_channel_account SET archived_at = now() WHERE id = :a"),
            {"a": account},
        )
    batch_id = _upload(shop, BIG5, account)["batch_id"]
    summary = shop.import_summary(batch_id)
    assert summary["orders"]["new"] == 0 and summary["orders"]["attention"] == 5
    assert {i["code"] for i in summary["attention_items"]} == {"record_archived"}
    assert {i["level"] for i in summary["attention_items"]} == {"error"}
    assert error(shop.confirm_import(batch_id)) == (409, "import_unresolved")


def test_skipping_one_row_skips_whole_order(shop: ChnUser):
    batch_id = _upload(shop)["batch_id"]
    # 第 3 列是第一張訂單的第二個商品：略過它，整張訂單都不匯入
    shop.ok(shop.post(f"/api/v1/imports/batches/{batch_id}/skip", {"rows": [3], "skip": True}))
    summary = shop.import_summary(batch_id)
    assert summary["orders"]["skipped"] == 1 and summary["orders"]["new"] == 4
    assert summary["sentence"] == "會新增 4 筆訂單，1 筆需要你處理"
    _confirm(shop, batch_id)
    shop.run_jobs()
    assert _progress(shop, batch_id)["total"] == 4
    ids = {
        r["external_order_id"]
        for r in shop.rows(
            "SELECT external_order_id FROM channel_order WHERE workspace_id = :c", c=shop.company_id
        )
    }
    assert ORDER_IDS[0] not in ids and len(ids) == 4


def _jobs_due(user: ChnUser) -> None:
    """把失敗的工作改成現在可執行（略過退避等待）。"""
    with user.engine.begin() as conn:
        conn.execute(text("UPDATE bg_job SET run_after = now() WHERE kind = :k"), {"k": JOB_KIND})


def _outcomes(user: ChnUser, batch_id: str) -> list[tuple[str, str | None]]:
    rows = user.rows(
        "SELECT status, outcome FROM channel_import_order WHERE batch_id = :b ORDER BY seq",
        b=batch_id,
    )
    return [(r["status"], r["outcome"]) for r in rows]


def test_uploader_removed_still_ingests(shop: ChnUser, erp_app: TestClient, prod_engine: Engine):
    """修正輪 1 I-1：上傳的人在背景寫入前被移出公司，改以純系統身分寫入。"""
    clerk = ChnUser(erp_app.app, prod_engine, "clerk@example.com")
    add_member(prod_engine, clerk, shop.company_id or "", "sales")
    batch_id = _upload(clerk)["batch_id"]
    _confirm(clerk, batch_id)
    with shop.engine.begin() as conn:
        params = {"c": shop.company_id, "a": str(clerk.account_id)}
        conn.execute(
            text("DELETE FROM membership_role WHERE company_id = :c AND account_id = :a"), params
        )
        conn.execute(
            text("DELETE FROM membership WHERE company_id = :c AND account_id = :a"), params
        )
    shop.run_jobs()
    assert _progress(shop, batch_id) == {"status": "done", "total": 5, "done": 5, "failed": 0}
    assert _count(shop, "sal_order") == 4


def test_detection_read_has_row_cap(shop: ChnUser, monkeypatch: pytest.MonkeyPatch):
    """修正輪 1 I-2：鎖外辨識讀檔時就有列數上限（超過 422，不建立批次）。"""
    monkeypatch.setattr(detect, "MAX_ROWS", 0)
    monkeypatch.setattr(detect, "HEADER_SCAN_ROWS", 3)
    res = shop.upload_report(_file(BIG5), BIG5)
    assert error(res) == (422, "payload_invalid")
    assert _count(shop, "imp_batch") == 0


def test_replay_after_command_committed(shop: ChnUser, monkeypatch: pytest.MonkeyPatch):
    """修正輪 1 M-6：命令已提交、作業紀錄還沒寫就當掉 → 重跑時回放收據，不重複寫入。"""
    batch_id = _upload(shop)["batch_id"]
    _confirm(shop, batch_id)
    real = commit_job._record
    crashed: list[int] = []

    def flaky(engine: Any, batch: Any, seq: int, **kw: Any) -> None:
        if seq == 3 and kw.get("ok") and not crashed:
            crashed.append(seq)
            raise RuntimeError("模擬標記前當掉")
        real(engine, batch, seq, **kw)

    monkeypatch.setattr(commit_job, "_record", flaky)
    shop.run_jobs()
    assert crashed == [3]
    assert _progress(shop, batch_id)["done"] == 2
    _jobs_due(shop)
    shop.run_jobs()
    assert _progress(shop, batch_id) == {"status": "done", "total": 5, "done": 5, "failed": 0}
    assert _outcomes(shop, batch_id)[2] == ("done", "replayed")
    revisions = shop.rows(
        "SELECT count(*) AS n FROM channel_order_revision WHERE workspace_id = :c",
        c=shop.company_id,
    )
    assert revisions[0]["n"] == 5
    assert _count(shop, "channel_order") == 5


def test_transient_problem_retries(shop: ChnUser, monkeypatch: pytest.MonkeyPatch):
    """修正輪 1 M-2：死結轉成的 429 讓工作重試，不記成永久失敗。"""
    batch_id = _upload(shop)["batch_id"]
    _confirm(shop, batch_id)
    real = ingest_module.ingest
    raised: list[str] = []

    def flaky(ctx: CommandContext, order: UnifiedOrder) -> Any:
        if order.source.external_order_id == ORDER_IDS[1] and not raised:
            raised.append(order.source.external_order_id)
            raise Problem(429, "rate_limit", "系統忙碌中")
        return real(ctx, order)

    monkeypatch.setattr(ingest_module, "ingest", flaky)
    shop.run_jobs()
    assert _progress(shop, batch_id)["failed"] == 0
    _jobs_due(shop)
    shop.run_jobs()
    assert _progress(shop, batch_id) == {"status": "done", "total": 5, "done": 5, "failed": 0}


def test_last_attempt_finishes_progress(shop: ChnUser, monkeypatch: pytest.MonkeyPatch):
    """修正輪 1 M-3：最後一次嘗試仍失敗的訂單記為 failed，進度走到 done，不會一直是 running。"""
    batch_id = _upload(shop)["batch_id"]
    _confirm(shop, batch_id)
    real = ingest_module.ingest

    def broken(ctx: CommandContext, order: UnifiedOrder) -> Any:
        if order.source.external_order_id == ORDER_IDS[2]:
            raise RuntimeError("程式錯誤")
        return real(ctx, order)

    monkeypatch.setattr(ingest_module, "ingest", broken)
    with shop.engine.begin() as conn:
        conn.execute(text("UPDATE bg_job SET max_attempts = 2 WHERE kind = :k"), {"k": JOB_KIND})
    shop.run_jobs()
    assert _progress(shop, batch_id)["status"] == "running"
    _jobs_due(shop)
    shop.run_jobs()
    assert _progress(shop, batch_id) == {"status": "done", "total": 5, "done": 4, "failed": 1}
    errors = shop.rows(
        "SELECT error FROM channel_import_order WHERE batch_id = :b AND status = 'failed'",
        b=batch_id,
    )
    assert errors[0]["error"].startswith("RuntimeError")


class _GreedyAdapter(FakeAdapter):
    """認得任何有「訂單編號」欄的檔案（製造辨識有多個候選的情況）。"""

    def detect(self, header: Sequence[str], filename: str) -> FileKind | None:
        return self.file_kinds()[0] if "訂單編號" in {h.strip() for h in header} else None


def test_ambiguous_detection_then_choose_kind(shop: ChnUser):
    """修正輪 M3：辨識有多個候選 → 409 列出候選（後端的報表名稱）；帶 `import_kind` 重送時只問
    那個轉接器，不符合 → 422。"""
    fk = FileKind("orders", "pchome_24h", "channel_orders_pchome_24h", "測試用的寬鬆報表")
    with registered(_GreedyAdapter("pchome_24h", ("file_orders",), file_kinds=[fk])):
        res = shop.upload_report(_file(BIG5), BIG5)
        assert error(res) == (409, "file_kind_ambiguous")
        candidates = res.json()["error"]["detail"]["candidates"]
        assert sorted((c["import_kind"], c["label"]) for c in candidates) == [
            ("channel_orders_pchome_24h", "測試用的寬鬆報表"),
            ("channel_orders_shopee", "蝦皮訂單報表"),
        ]
        assert _count(shop, "imp_batch") == 0
        out = shop.ok(shop.upload_report_as(_file(BIG5), BIG5, "channel_orders_shopee"))
        assert out["import_kind"] == "channel_orders_shopee"
        assert shop.import_summary(out["batch_id"])["headline"] == HEADLINE
    # 選定的報表種類與檔案不符
    res = shop.upload_report_as(_file(BIG5), BIG5, "channel_orders_momo_store")
    assert error(res) == (422, "file_kind_mismatch")
    assert "mo店+ E106 訂單總覽" in res.json()["error"]["message"]
    # 不是登記中的報表種類
    res = shop.upload_report_as(_file(BIG5), BIG5, "channel_orders_nope")
    assert error(res) == (422, "payload_invalid")
    assert _count(shop, "imp_batch") == 1
