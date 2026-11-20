"""通路與開發者資料的保存期限（子專案 5 Task 17）：個資遮蔽、確認匯入暫存、對外事件、選店工作
階段、API 金鑰收據、進站通知，以及確認匯入的進度清理（T7 M-3）。"""

import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.modules.channels import retention
from src.modules.channels.imports.commit_job import JOB_KIND
from src.modules.channels.privacy import mask_person
from src.modules.channels.unified import UnifiedOrder, parse_order
from src.modules.developer import retention as dev_retention
from src.platform import jobs
from src.platform.integrations import inbound
from src.platform.purge import delete_in_batches
from tests.erp.channels import fixture_builder as fb
from tests.erp.channels.helpers import ChnUser
from tests.erp.developer.helpers import HOOK_URL, Receiver
from tests.erp.developer.open_helpers import OpenUser
from tests.erp.logistics.ecpay_helpers import ecpay_account, ecpay_stub
from tests.prod_helpers import TAX_IDS


def _run(user: ChnUser, kind: str) -> None:
    """排入並執行一次排程工作，確認成功。"""
    with Session(user.engine) as db:
        job_id = jobs.insert_job(db, kind, {}, company_id=None)
        db.commit()
    assert jobs.run_once(user.engine, user.app_settings, kind=kind) == 1
    [job] = user.rows("SELECT status, last_error FROM bg_job WHERE id = :i", i=job_id)
    assert job == {"status": "done", "last_error": None}


def _age(engine: Engine, sql: str, **params: Any) -> None:
    with engine.begin() as conn:
        conn.execute(text(sql), params)


def test_mask_person_rules():
    assert mask_person(
        {"name": "王小明", "phone": "0912345678", "email": "a@example.com", "address": "臺北市"}
    ) == {"name": "王○○", "phone": "*******678", "email": None, "address": None}
    store = {"brand": "FAMIC2C", "store_id": "006598", "store_name": "全家門市"}
    assert mask_person({"name": "陳", "phone": "02-2345-6789", "cvs": store}) == {
        "name": "陳○○",
        "phone": "*******789",
        "cvs": store,
    }
    # 遮蔽過的再遮蔽一次結果不變（審查 m-8）
    once = mask_person({"name": "王小明", "phone": "0912345678", "email": "a@example.com"})
    assert mask_person(once) == once
    short = mask_person({"phone": "12"})
    assert mask_person(short) == short == {"phone": "**"}
    assert mask_person({"name": None, "phone": "12", "account_name": "buyer01"}) == {
        "name": None,
        "phone": "**",
        "account_name": None,
    }


# --- 個資遮蔽 -------------------------------------------------------------------------------


@pytest.fixture
def shop(chn_owner: ChnUser) -> ChnUser:
    chn_owner.ready_channels()
    chn_owner.channel_account("shopee", "蝦皮旗艦店")
    return chn_owner


def _closed(user: ChnUser, external_order_id: str) -> tuple[str, UnifiedOrder]:
    """待付款再取消（兩筆修訂），含買家備註與載具號碼，回傳 (平台訂單 id, 取消的那份內容)。"""
    extra = {
        "note": "請在晚上送達",
        "invoice_hint": {"carrier_type": "3J0002", "carrier_id": "/ABC1234"},
        "buyer": {"email": "buyer@example.com"},
    }
    source = {"external_order_id": external_order_id}
    user.ingest(user.unified(source=source, status="pending_payment", **extra))
    cancelled = user.unified(source=source, status="cancelled", **extra)
    user.ingest(cancelled)
    [row] = user.rows(
        "SELECT id FROM channel_order WHERE external_order_id = :e", e=external_order_id
    )
    return str(row["id"]), cancelled


def _closed_order(user: ChnUser, external_order_id: str) -> str:
    return _closed(user, external_order_id)[0]


def _order(user: ChnUser, order_id: str) -> dict[str, Any]:
    [row] = user.rows("SELECT * FROM channel_order WHERE id = :i", i=order_id)
    return row


def _revisions(user: ChnUser, order_id: str) -> list[dict[str, Any]]:
    return [
        r["unified"]
        for r in user.rows(
            "SELECT unified FROM channel_order_revision WHERE channel_order_id = :i ORDER BY id",
            i=order_id,
        )
    ]


def _assert_masked(unified: dict[str, Any]) -> None:
    assert unified["recipient"]["name"] == "王○○"
    assert unified["recipient"]["phone"].endswith("678")
    assert unified["recipient"]["phone"].startswith("*")
    assert unified["recipient"]["address"] is None
    assert unified["buyer"] == {
        "account_name": None,
        "name": "王○○",
        "phone": "*******678",
        "email": None,
    }
    assert unified["note"] is None
    assert unified["invoice_hint"] == {
        "buyer_tax_id": None,
        "carrier_type": "3J0002",
        "carrier_id": None,
        "npoban": None,
    }
    # 金額、明細與來源不動
    assert unified["amounts"]["order_total"] == 360
    assert len(unified["lines"]) == 2


def test_purge_pii_after_180_days(shop: ChnUser):
    young = _closed_order(shop, "ORD-179")
    old, resend = _closed(shop, "ORD-181")
    open_order = shop.unified(source={"external_order_id": "ORD-OPEN"}, status="pending_payment")
    shop.ingest(open_order)
    _age(
        shop.engine,
        "UPDATE channel_order SET updated_at = now() - interval '179 days' "
        "WHERE external_order_id = 'ORD-179'",
    )
    _age(
        shop.engine,
        "UPDATE channel_order SET updated_at = now() - interval '181 days' "
        "WHERE external_order_id IN ('ORD-181', 'ORD-OPEN')",
    )
    young_before = _order(shop, young)
    old_before = _order(shop, old)

    _run(shop, retention.PII_KIND)

    assert _order(shop, young) == young_before
    assert _revisions(shop, young)[0]["recipient"]["address"] == "臺北市中正區重慶南路一段 1 號"
    # 還沒結案的訂單不動
    [still_open] = shop.rows(
        "SELECT unified, pii_masked_at FROM channel_order WHERE external_order_id = 'ORD-OPEN'"
    )
    assert still_open["pii_masked_at"] is None
    assert still_open["unified"]["recipient"]["name"] == "王小明"

    masked = _order(shop, old)
    assert masked["pii_masked_at"] is not None
    assert masked["updated_at"] == old_before["updated_at"]
    assert masked["row_version"] == old_before["row_version"] + 1
    assert masked["raw_digest"] == old_before["raw_digest"]
    _assert_masked(masked["unified"])
    revisions = _revisions(shop, old)
    assert len(revisions) == 2
    for unified in revisions:
        _assert_masked(unified)
    # 遮蔽後仍是合法的統一訂單；畫面照常讀得到
    parse_order(masked["unified"], row_no=0)
    detail = shop.channel_order(old)
    assert "重慶南路" not in str(detail) and "0912345678" not in str(detail)
    # 稽核：系統身分、只記「已變更」與遮蔽時間，不留個資
    [log] = shop.rows(
        "SELECT actor_kind, target_kind, target_id, changes FROM audit_log WHERE event = :e",
        e=retention.MASK,
    )
    assert (log["actor_kind"], log["target_kind"], log["target_id"]) == (
        "system",
        "channel_order",
        old,
    )
    assert log["changes"]["unified"] == {"changed": True}
    assert set(log["changes"]) == {"unified", "pii_masked_at"}
    assert "王小明" not in str(log["changes"])

    # 再跑一次不變
    _run(shop, retention.PII_KIND)
    assert _order(shop, old) == masked
    assert len(shop.rows("SELECT id FROM audit_log WHERE event = :e", e=retention.MASK)) == 1

    # 平台再送同樣的內容：內容雜湊相同，個資不會寫回來
    shop.ingest(resend)
    assert shop.last_outcome.result == "unchanged"
    assert _order(shop, old)["unified"]["recipient"]["name"] == "王○○"
    # 內容真的改變而重新採用：清除遮蔽時間，等結案 180 天後再遮蔽
    shop.ingest(resend.model_copy(update={"note": "改了備註"}))
    assert shop.last_outcome.result == "updated"
    assert _order(shop, old)["pii_masked_at"] is None


def test_revision_guard_allows_only_masking(shop: ChnUser):
    order = _closed_order(shop, "ORD-G1")
    [rev] = shop.rows(
        "SELECT id FROM channel_order_revision WHERE channel_order_id = :i ORDER BY id LIMIT 1",
        i=order,
    )
    # 買家備註與載具號碼可以清空
    _age(
        shop.engine,
        "UPDATE channel_order_revision SET unified = jsonb_set(jsonb_set(unified, '{note}', "
        "'null'), '{invoice_hint,carrier_id}', 'null') WHERE id = :r",
        r=rev["id"],
    )
    for sql in (
        # 發票資訊的其他鍵、金額、狀態都不能改；也不能刪
        "UPDATE channel_order_revision SET unified = jsonb_set(unified, "
        "'{invoice_hint,carrier_type}', '\"CQ0001\"') WHERE id = :r",
        "UPDATE channel_order_revision SET unified = unified - 'invoice_hint' WHERE id = :r",
        "UPDATE channel_order_revision SET unified = jsonb_set(unified, '{amounts,order_total}', "
        "'1') WHERE id = :r",
        "UPDATE channel_order_revision SET note = '改寫' WHERE id = :r",
        "DELETE FROM channel_order_revision WHERE id = :r",
        # 遮蔽的欄位只能改成遮蔽後的樣子（審查 m-4）：備註、載具號碼只能清空，
        # 買方與收件人的姓名、電話只能是遮蔽後的格式，不能加新的鍵、不能改超商門市
        "UPDATE channel_order_revision SET unified = jsonb_set(unified, '{note}', '\"別的內容\"') "
        "WHERE id = :r",
        "UPDATE channel_order_revision SET unified = jsonb_set(unified, "
        "'{invoice_hint,carrier_id}', '\"/XYZ9999\"') WHERE id = :r",
        "UPDATE channel_order_revision SET unified = jsonb_set(unified, '{buyer,name}', "
        "'\"李四\"') WHERE id = :r",
        "UPDATE channel_order_revision SET unified = jsonb_set(unified, '{recipient,phone}', "
        "'\"0987654321\"') WHERE id = :r",
        "UPDATE channel_order_revision SET unified = jsonb_set(unified, '{recipient,address}', "
        "'\"新地址\"') WHERE id = :r",
        "UPDATE channel_order_revision SET unified = jsonb_set(unified, '{buyer,extra}', "
        "'null') WHERE id = :r",
        "UPDATE channel_order_revision SET unified = jsonb_set(unified, '{recipient,cvs}', "
        '\'{"brand": "x"}\') WHERE id = :r',
    ):
        with pytest.raises(DBAPIError, match="只有個資遮蔽|不能刪除"), shop.engine.begin() as conn:
            conn.execute(text(sql), {"r": rev["id"]})
    # mask_person 的結果可以寫入
    _age(
        shop.engine,
        "UPDATE channel_order_revision SET unified = jsonb_set(jsonb_set(unified, "
        "'{recipient}', CAST(:p AS jsonb)), '{buyer}', CAST(:b AS jsonb)) WHERE id = :r",
        r=rev["id"],
        p=json.dumps(
            mask_person(
                {"name": "王小明", "phone": "0912345678", "address": "臺北市重慶南路一段 1 號"}
            ),
            ensure_ascii=False,
        ),
        b=json.dumps(
            mask_person(
                {
                    "account_name": "buyer01",
                    "name": "王小明",
                    "phone": "0912345678",
                    "email": "buyer@example.com",
                }
            ),
            ensure_ascii=False,
        ),
    )
    [kept] = shop.rows("SELECT unified FROM channel_order_revision WHERE id = :r", r=rev["id"])
    assert kept["unified"]["recipient"]["name"] == "王○○"
    assert kept["unified"]["note"] is None
    assert kept["unified"]["invoice_hint"]["carrier_id"] is None
    assert kept["unified"]["invoice_hint"]["carrier_type"] == "3J0002"


# --- 確認匯入的暫存與進度 ---------------------------------------------------------------------


@pytest.fixture
def importer(shop: ChnUser) -> ChnUser:
    for code in ("A001", "A002", "A003"):
        shop.item(code)
    return shop


def _confirmed_batch(user: ChnUser) -> str:
    data = (fb.FIXTURES / "shopee_orders_big5.csv").read_bytes()
    batch = user.ok(user.upload_report(data, "shopee_orders_big5.csv"))["batch_id"]
    user.ok(user.confirm_import(batch))
    return str(batch)


def _staging(user: ChnUser, batch: str) -> int:
    rows = user.rows("SELECT count(*) AS n FROM channel_import_order WHERE batch_id = :b", b=batch)
    return int(rows[0]["n"])


def test_purge_blobs_and_events(importer: ChnUser):
    batch = _confirmed_batch(importer)
    importer.run_jobs()
    assert importer.import_summary(batch)["progress"]["status"] == "done"
    assert _staging(importer, batch) == 5
    orders = importer.rows("SELECT count(*) AS n FROM channel_order")[0]["n"]

    # 寫完 6 天：還在
    _age(
        importer.engine,
        "UPDATE channel_import_progress SET finished_at = now() - interval '6 days' "
        "WHERE batch_id = :b",
        b=batch,
    )
    _run(importer, retention.BLOBS_KIND)
    assert _staging(importer, batch) == 5

    # 寫完超過 7 天：暫存列刪除，批次的檔案雜湊與訂單都在
    _age(
        importer.engine,
        "UPDATE channel_import_progress SET finished_at = now() - interval '8 days' "
        "WHERE batch_id = :b",
        b=batch,
    )
    _run(importer, retention.BLOBS_KIND)
    assert _staging(importer, batch) == 0
    [imp] = importer.rows("SELECT file_sha256 FROM imp_batch WHERE id = :b", b=batch)
    assert imp["file_sha256"]
    assert importer.rows("SELECT count(*) AS n FROM channel_order")[0]["n"] == orders
    assert importer.import_summary(batch)["progress"]["done"] == 5


def test_import_sweep_marks_dead_progress(importer: ChnUser):
    batch = _confirmed_batch(importer)
    # 工作還在排隊：不動
    _age(
        importer.engine,
        "UPDATE channel_import_progress SET status = 'running', "
        "updated_at = now() - interval '1 hour' WHERE batch_id = :b",
        b=batch,
    )
    _run(importer, retention.SWEEP_KIND)
    assert importer.import_summary(batch)["progress"]["status"] == "running"

    # 租期逾時、次數用完而變成 dead（T7 M-3）
    _age(
        importer.engine,
        "UPDATE bg_job SET status = 'dead', attempts = max_attempts, "
        "last_error = :e WHERE kind = :k",
        e=jobs.LEASE_EXPIRED,
        k=JOB_KIND,
    )
    _run(importer, retention.SWEEP_KIND)
    progress = importer.import_summary(batch)["progress"]
    assert progress == {"status": "done", "total": 5, "done": 0, "failed": 5}
    items = importer.rows(
        "SELECT status, error FROM channel_import_order WHERE batch_id = :b", b=batch
    )
    assert {(i["status"], i["error"]) for i in items} == {("failed", retention.ABORTED)}
    [row] = importer.rows(
        "SELECT finished_at FROM channel_import_progress WHERE batch_id = :b", b=batch
    )
    assert row["finished_at"] is not None
    # 再跑一次不變
    _run(importer, retention.SWEEP_KIND)
    assert importer.import_summary(batch)["progress"] == progress


# --- 開發者：對外事件、選店工作階段、金鑰收據；進站通知 -----------------------------------------


@pytest.fixture
def web(erp_app: Any, prod_engine: Engine) -> OpenUser:
    user = OpenUser(erp_app.app, prod_engine, "owner@example.com")
    user.ready_open()
    user.item("A001", qty_on_hand=100, price_cents=15000)
    return user


def test_purge_events_sessions_and_receipts(web: OpenUser):
    Receiver(lambda _r: httpx.Response(500, text="down")).install()
    web.open_hook(HOOK_URL)
    assert web.create_order().status_code == 201
    web.dispatch()
    events = web.outbound()
    assert events
    assert web.rows("SELECT count(*) AS n FROM webhook_delivery")[0]["n"] > 0
    old_event = events[0]["id"]
    _age(
        web.engine,
        "UPDATE outbound_event SET created_at = now() - interval '31 days' WHERE id = :i",
        i=old_event,
    )
    fresh = [e["id"] for e in events[1:]]
    # 金鑰收據：一張超過 24 小時
    receipts = web.rows("SELECT seq FROM receipt WHERE api_key_id IS NOT NULL ORDER BY seq")
    assert receipts
    _age(
        web.engine,
        "UPDATE receipt SET created_at = now() - interval '25 hours' WHERE seq = :s",
        s=receipts[0]["seq"],
    )
    # 選店工作階段：用過 8 天、過期 8 天、過期 6 天
    ecpay_stub()
    account = ecpay_account(web)
    for used, expires in (("8 days", "8 days"), (None, "8 days"), (None, "6 days")):
        _age(
            web.engine,
            "INSERT INTO cvs_map_session (workspace_id, id, token_hash, logistics_account_id, "
            "sub_type, return_url, expires_at, used_at, store, created_at) VALUES (:w, :i, :h, "
            ":a, 'FAMIC2C', 'https://shop.example.com/back', now() - CAST(:e AS interval), "
            "now() - CAST(:u AS interval), CASE WHEN CAST(:u AS text) IS NULL THEN NULL "
            "ELSE '{}'::jsonb END, now() - interval '9 days')",
            w=web.company_id,
            i=str(uuid.uuid4()),
            h=os.urandom(32),
            a=account,
            e=expires,
            u=used,
        )

    _run(web, dev_retention.KIND)

    ids = {e["id"] for e in web.outbound()}
    assert old_event not in ids and set(fresh) <= ids
    assert (
        web.rows("SELECT count(*) AS n FROM webhook_delivery WHERE event_id = :i", i=old_event)[0][
            "n"
        ]
        == 0
    )
    kept = web.rows("SELECT seq FROM receipt WHERE api_key_id IS NOT NULL ORDER BY seq")
    assert receipts[0]["seq"] not in {r["seq"] for r in kept}
    assert len(kept) == len(receipts) - 1
    [session] = web.rows("SELECT used_at FROM cvs_map_session")
    assert session["used_at"] is None


def test_purge_inbound(chn_owner: ChnUser):
    chn_owner.ready_channels()
    for days in (31, 29):
        _age(
            chn_owner.engine,
            "INSERT INTO inbound_event (workspace_id, source, dedup_key, received_at, body, "
            "processed_at) VALUES (:w, 'ecpay_logistics', :k, now() - CAST(:d AS interval), "
            "'{}'::jsonb, now())",
            w=chn_owner.company_id,
            k=f"k{days}",
            d=f"{days} days",
        )
    for days in (91, 89):
        _age(
            chn_owner.engine,
            "INSERT INTO inbound_reject (source, day, count) VALUES ('ecpay_logistics', "
            "CAST(now() - CAST(:d AS interval) AS date), 3)",
            d=f"{days} days",
        )
    _run(chn_owner, inbound.PURGE_KIND)
    assert [r["dedup_key"] for r in chn_owner.rows("SELECT dedup_key FROM inbound_event")] == [
        "k29"
    ]
    assert len(chn_owner.rows("SELECT day FROM inbound_reject")) == 1


def test_purge_events_runs_in_simulation(db_engine: Engine, test_settings: Settings):
    """模擬模式也排程與執行（沙盒的事件、選店連結與金鑰收據）；通路的排程只在正式模式。"""
    runnable = jobs._runnable(test_settings, None)
    assert dev_retention.KIND in runnable
    assert retention.PII_KIND not in runnable
    with Session(db_engine) as db:
        assert set(dev_retention.purge(db, clock.utcnow())) == {
            "outbound_event",
            "cvs_map_session",
            "dev_sandbox_cvs_session",
            "receipt",
        }
        db.rollback()


# --- 修正輪 1：模組關閉也遮蔽、不會被一家公司佔滿 -----------------------------------------------


def _disable_channels(user: ChnUser) -> None:
    _age(
        user.engine,
        "UPDATE workspace SET modules = array_remove(modules, 'channels') WHERE id = :c",
        c=user.company_id,
    )


def _age_all(user: ChnUser, days: int) -> None:
    _age(
        user.engine,
        "UPDATE channel_order SET updated_at = now() - CAST(:d AS interval) "
        "WHERE workspace_id = :c",
        d=f"{days} days",
        c=user.company_id,
    )


def test_purge_pii_open_order_after_365_days(shop: ChnUser):
    """從未結案的訂單在建立 365 天後也遮蔽（子專案 6 Task 20，preflight R-47）；狀態不變。"""
    extra = {
        "note": "請在晚上送達",
        "invoice_hint": {"carrier_type": "3J0002", "carrier_id": "/ABC1234"},
        "buyer": {"email": "buyer@example.com"},
    }
    old = shop.unified(
        source={"external_order_id": "ORD-OPEN-OLD"}, status="pending_payment", **extra
    )
    young = shop.unified(
        source={"external_order_id": "ORD-OPEN-NEW"}, status="pending_payment", **extra
    )
    shop.ingest(old)
    shop.ingest(young)
    _age(
        shop.engine,
        "UPDATE channel_order SET created_at = now() - interval '366 days' "
        "WHERE external_order_id = 'ORD-OPEN-OLD'",
    )
    _age(
        shop.engine,
        "UPDATE channel_order SET created_at = now() - interval '364 days' "
        "WHERE external_order_id = 'ORD-OPEN-NEW'",
    )

    _run(shop, retention.PII_KIND)

    [masked] = shop.rows("SELECT * FROM channel_order WHERE external_order_id = 'ORD-OPEN-OLD'")
    assert masked["pii_masked_at"] is not None
    assert masked["status"] == "pending_payment"
    _assert_masked(masked["unified"])
    for revision in _revisions(shop, str(masked["id"])):
        _assert_masked(revision)
    [kept] = shop.rows(
        "SELECT unified, pii_masked_at FROM channel_order WHERE external_order_id = 'ORD-OPEN-NEW'"
    )
    assert kept["pii_masked_at"] is None
    assert kept["unified"]["recipient"]["name"] == "王小明"


def test_purge_pii_open_order_counts_from_placed_at(shop: ChnUser):
    """R-47 的 365 天從訂單日期（下單時間，`placed_at`）算：剛匯入、但兩年前下單的未結案訂單照樣
    遮蔽，與當事人查找的單據日期相同（T20 修正 m-3）。"""
    placed = (clock.utcnow() - timedelta(days=400)).replace(microsecond=0)
    old = shop.unified(
        source={"external_order_id": "ORD-PLACED-OLD"}, status="pending_payment", placed_at=placed
    )
    shop.ingest(old)
    assert retention.ordered_at({"placed_at": placed.isoformat()}, clock.utcnow()) == placed
    _run(shop, retention.PII_KIND)
    [row] = shop.rows(
        "SELECT pii_masked_at, status FROM channel_order WHERE external_order_id = 'ORD-PLACED-OLD'"
    )
    assert row["pii_masked_at"] is not None and row["status"] == "pending_payment"


def test_ordered_at_function_ignores_non_iso_and_session_settings(shop: ChnUser):
    """T20 n-1：`erpcrm_channel_ordered_at` 是 IMMUTABLE（索引用），只轉換 `YYYY-MM-DD` 開頭的
    下單時間；`today`、`now` 這類特殊值與 `01/02/2026` 一律當成解析不了，結果也不受連線的
    DateStyle 與時區影響。"""
    created = datetime(2027, 1, 1, tzinfo=UTC)
    with shop.engine.connect() as conn:
        conn.execute(text("SET datestyle = 'SQL, DMY'"))
        conn.execute(text("SET timezone = 'America/New_York'"))

        def ordered(placed: object) -> datetime:
            # 以 epoch 取回：連線的 DateStyle 改成 SQL 時驅動程式讀不了時間字串
            epoch = conn.execute(
                text("SELECT extract(epoch FROM erpcrm_channel_ordered_at(CAST(:u AS jsonb), :c))"),
                {"u": json.dumps({"placed_at": placed}), "c": created},
            ).scalar_one()
            return datetime.fromtimestamp(float(epoch), UTC)

        assert ordered("2026-01-02T03:04:05+08:00") == datetime(2026, 1, 1, 19, 4, 5, tzinfo=UTC)
        assert ordered("2026-01-02 03:04:05") == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
        for placed in ("today", "now", "epoch", "yesterday", "01/02/2026", "2026-13-45", None):
            assert ordered(placed) == created, placed


def test_purge_pii_open_pass_has_cursor(shop: ChnUser, monkeypatch: pytest.MonkeyPatch):
    """未結案 365 天的那一段也從上一次停下的位置繼續：一直遮蔽失敗的舊訂單比每次上限還多，
    較新的到期訂單照樣輪得到（T20 修正 m-2）。"""
    monkeypatch.setattr(retention, "PII_MAX", 2)
    original = retention.mask_handler
    ids = []
    for n in range(4):
        shop.ingest(
            shop.unified(source={"external_order_id": f"ORD-OPEN-{n}"}, status="pending_payment")
        )
        [row] = shop.rows(
            "SELECT id FROM channel_order WHERE external_order_id = :e", e=f"ORD-OPEN-{n}"
        )
        ids.append(str(row["id"]))
        _age(
            shop.engine,
            "UPDATE channel_order SET created_at = now() - CAST(:d AS interval), "
            "unified = jsonb_set(unified, '{placed_at}', "
            "to_jsonb(now() - CAST(:d AS interval))) WHERE id = :i",
            d=f"{400 - n} days",
            i=row["id"],
        )
    stuck, young = ids[:3], ids[3]
    _failing_for(monkeypatch, set(stuck))
    _run(shop, retention.PII_KIND)
    assert _order(shop, young)["pii_masked_at"] is None
    _run(shop, retention.PII_KIND)
    assert _order(shop, young)["pii_masked_at"] is not None
    assert all(_order(shop, o)["pii_masked_at"] is None for o in stuck)
    monkeypatch.setattr(retention, "mask_handler", original)
    _run(shop, retention.PII_KIND)
    _run(shop, retention.PII_KIND)
    assert all(_order(shop, o)["pii_masked_at"] is not None for o in stuck)


def test_purge_pii_runs_with_module_off(shop: ChnUser):
    """保存期限的義務：公司關閉通路模組也照樣遮蔽並留稽核（審查 I-1）。"""
    order = _closed_order(shop, "ORD-OFF")
    _age_all(shop, 181)
    _disable_channels(shop)
    _run(shop, retention.PII_KIND)
    masked = _order(shop, order)
    assert masked["pii_masked_at"] is not None
    _assert_masked(masked["unified"])
    for unified in _revisions(shop, order):
        _assert_masked(unified)
    [log] = shop.rows(
        "SELECT actor_kind, target_id FROM audit_log WHERE event = :e", e=retention.MASK
    )
    assert (log["actor_kind"], log["target_id"]) == ("system", order)


def test_purge_pii_no_starvation(
    shop: ChnUser, erp_app: Any, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    """依 `updated_at` 由舊到新、不分公司：關閉模組、到期訂單比每次上限還多的公司，不會讓其他
    公司永遠輪不到（審查 I-1）。"""
    monkeypatch.setattr(retention, "PII_MAX", 2)
    disabled = [_closed_order(shop, f"ORD-D{n}") for n in range(3)]
    _age_all(shop, 200)
    _disable_channels(shop)
    other = ChnUser(erp_app.app, prod_engine, "other@example.com")
    other.ready_channels(tax_id=TAX_IDS[1])
    other.channel_account("shopee", "另一家的賣場")
    mine = _closed_order(other, "ORD-B1")
    _age_all(other, 190)

    _run(shop, retention.PII_KIND)
    assert sum(_order(shop, o)["pii_masked_at"] is not None for o in disabled) == 2
    _run(shop, retention.PII_KIND)
    assert all(_order(shop, o)["pii_masked_at"] is not None for o in disabled)
    assert _order(other, mine)["pii_masked_at"] is not None


def test_mask_person_non_ascii_digits(chn_owner: ChnUser):
    """全形數字與其他文字的數字：遮蔽後只留 ASCII 的末三碼，資料庫的遮蔽檢查也接受
    （最終審查 I-1）。"""
    full_width = mask_person({"name": "王小明", "phone": "０９１２－３４５－６７８"})
    assert full_width == {"name": "王○○", "phone": "*******678"}
    # 阿拉伯－印度數字不是 ASCII 數字，NFKC 也不會轉換：不留任何數字
    arabic = mask_person({"phone": "٠٩١٢٣٤٥٦٧٨"})
    assert arabic == {"phone": None}
    mixed = mask_person({"phone": "09١٢345678"})
    assert mixed == {"phone": "*****678"}
    # 已遮蔽、但寫成全形：轉成 ASCII
    assert mask_person({"phone": "＊＊＊６７８"}) == {"phone": "***678"}
    with chn_owner.engine.connect() as conn:
        for original, masked in (
            ({"name": "王小明", "phone": "０９１２－３４５－６７８"}, full_width),
            ({"phone": "٠٩١٢٣٤٥٦٧٨"}, arabic),
            ({"phone": "09١٢345678"}, mixed),
        ):
            ok = conn.execute(
                text("SELECT channel_masked_party(CAST(:n AS jsonb), CAST(:o AS jsonb))"),
                {"n": json.dumps(masked), "o": json.dumps(original)},
            ).scalar_one()
            assert ok is True


def test_purge_pii_full_width_phone(shop: ChnUser):
    """電話是全形數字的訂單照樣遮蔽，修訂紀錄的檢查也通過（最終審查 I-1）。"""
    source = {"external_order_id": "ORD-FW"}
    party = {"name": "王小明", "phone": "０９１２３４５６７８"}
    shop.ingest(shop.unified(source=source, status="pending_payment", recipient=party))
    shop.ingest(shop.unified(source=source, status="cancelled", recipient=party))
    [row] = shop.rows("SELECT id FROM channel_order WHERE external_order_id = 'ORD-FW'")
    order = str(row["id"])
    _age_all(shop, 181)
    _run(shop, retention.PII_KIND)
    masked = _order(shop, order)
    assert masked["pii_masked_at"] is not None
    assert masked["unified"]["recipient"]["phone"] == "*******678"
    for unified in _revisions(shop, order):
        assert unified["recipient"]["phone"] == "*******678"


def _failing_for(monkeypatch: pytest.MonkeyPatch, bad: set[str]) -> None:
    """讓 `bad` 裡的訂單在遮蔽時拋出非 Problem 的例外（模擬資料庫拒絕或程式錯誤）。"""
    real = retention.mask_handler

    def handler(order_id: uuid.UUID, cutoff: Any) -> Any:
        if str(order_id) in bad:

            def boom(_ctx: Any, _payload: dict[str, Any]) -> str:
                raise RuntimeError("王小明 0912345678")

            return boom
        return real(order_id, cutoff)

    monkeypatch.setattr(retention, "mask_handler", handler)


def test_purge_pii_continues_after_unexpected_error(shop: ChnUser, monkeypatch: pytest.MonkeyPatch):
    """一張訂單遮蔽失敗（非 Problem 的例外）只記公司 id 與例外種類，其他訂單照樣遮蔽，
    工作本身成功（最終審查 I-1）。"""
    bad = _closed_order(shop, "ORD-BAD")
    good = _closed_order(shop, "ORD-GOOD")
    _age_all(shop, 181)
    _failing_for(monkeypatch, {bad})
    messages: list[str] = []
    handler_id = retention.logger.add(lambda m: messages.append(str(m)), level="INFO")
    try:
        _run(shop, retention.PII_KIND)
    finally:
        retention.logger.remove(handler_id)
    assert _order(shop, bad)["pii_masked_at"] is None
    assert _order(shop, good)["pii_masked_at"] is not None
    joined = "\n".join(messages)
    assert "RuntimeError" in joined and shop.company_id in joined
    assert "王小明" not in joined and "0912345678" not in joined


def test_purge_pii_archived_company(shop: ChnUser):
    """已封存公司的訂單照樣遮蔽並留稽核（保存期限的義務，最終審查 I-2）。"""
    order = _closed_order(shop, "ORD-ARC")
    _age_all(shop, 181)
    _age(shop.engine, "UPDATE workspace SET archived_at = now() WHERE id = :c", c=shop.company_id)
    _run(shop, retention.PII_KIND)
    masked = _order(shop, order)
    assert masked["pii_masked_at"] is not None
    _assert_masked(masked["unified"])
    [log] = shop.rows(
        "SELECT actor_kind, target_id FROM audit_log WHERE event = :e", e=retention.MASK
    )
    assert (log["actor_kind"], log["target_id"]) == ("system", order)


def test_archived_company_refuses_other_system_commands(shop: ChnUser):
    """已封存的公司只能執行 `module_exempt` 的系統命令；其他系統命令照樣 404。"""
    from src.core.problem import Problem
    from src.modules.developer.delivery import AUTO_DISABLE
    from src.platform import pipeline

    _age(shop.engine, "UPDATE workspace SET archived_at = now() WHERE id = :c", c=shop.company_id)
    with pytest.raises(Problem) as exc:
        pipeline.run_system(
            shop.engine,
            shop.app_settings,
            company_id=uuid.UUID(shop.company_id),
            action=AUTO_DISABLE,
            handler=lambda _ctx, _payload: None,
            payload={},
            key="archived-check",
        )
    assert (exc.value.status, exc.value.code) == (404, "company_missing")


def test_purge_pii_fairness_keyset(
    shop: ChnUser, erp_app: Any, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    """一家公司排在最前面、一直遮蔽失敗的訂單比每次上限還多，其他公司的訂單照樣輪得到：
    候選從上一次停下的 `(updated_at, id)` 之後繼續（最終審查 I-2）。"""
    monkeypatch.setattr(retention, "PII_MAX", 2)
    original = retention.mask_handler
    stuck = [_closed_order(shop, f"ORD-S{n}") for n in range(3)]
    _age_all(shop, 200)
    _failing_for(monkeypatch, set(stuck))
    other = ChnUser(erp_app.app, prod_engine, "fair@example.com")
    other.ready_channels(tax_id=TAX_IDS[1])
    other.channel_account("shopee", "另一家的賣場")
    mine = _closed_order(other, "ORD-F1")
    _age_all(other, 190)

    _run(shop, retention.PII_KIND)
    assert _order(other, mine)["pii_masked_at"] is None
    _run(shop, retention.PII_KIND)
    # 第二次從上一次停下的位置之後繼續：越過失敗的那幾張，輪到另一家公司
    assert _order(other, mine)["pii_masked_at"] is not None
    assert all(_order(shop, o)["pii_masked_at"] is None for o in stuck)
    # 到尾端之後再從頭開始：失敗的訂單之後照樣會再試
    monkeypatch.setattr(retention, "mask_handler", original)
    _run(shop, retention.PII_KIND)
    _run(shop, retention.PII_KIND)
    assert all(_order(shop, o)["pii_masked_at"] is not None for o in stuck)


def test_delete_in_batches(chn_owner: ChnUser):
    """分批刪除直到沒有符合的列（審查 m-7）。"""
    chn_owner.ready_channels()
    for n in range(5):
        _age(
            chn_owner.engine,
            "INSERT INTO inbound_reject (source, day, count) VALUES ('test', "
            "CAST(now() - CAST(:d AS interval) AS date), 1)",
            d=f"{100 + n} days",
        )
    with Session(chn_owner.engine) as db:
        deleted = delete_in_batches(db, "inbound_reject", "source = :s", {"s": "test"}, batch=2)
    assert deleted == 5
    assert chn_owner.rows("SELECT day FROM inbound_reject") == []
