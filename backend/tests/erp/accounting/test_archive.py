"""年度封存包、保存年限、會計作業說明與匯出全部年度封存包（Task 21，細部設計 §5.16）。"""

import hashlib
import io
import json
import zipfile
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.modules.erp.accounting.archive import package
from src.modules.erp.accounting.closing import year as closing_year
from tests.erp.accounting.helpers import ACC, AccUser
from tests.erp.accounting.year_helpers import (
    ARCHIVES,
    YEARS,
    close_year,
    pin,
    ready_2025,
)
from tests.erp.helpers import add_member
from tests.prod_helpers import CLOUD_MAIL, SITE, TAX_IDS, error

JPG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"\x01" * 64
PDFS = {
    "帳簿/日記簿.pdf",
    "帳簿/總分類帳.pdf",
    "帳簿/明細分類帳.pdf",
    "報表/試算表.pdf",
    "報表/損益表.pdf",
    "報表/資產負債表.pdf",
    "報表/權益變動表.pdf",
}


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    pin(monkeypatch)


@pytest.fixture
def erp_app(make_prod_client: Callable[..., TestClient], tmp_path: Path) -> TestClient:
    # 雲端版（可以有好幾家公司，測試別家公司拿不到這家公司的封存包）
    return make_prod_client(
        deployment="cloud", mail=CLOUD_MAIL, public_url=SITE, storage_dir=str(tmp_path)
    )


def _attach(owner: AccUser, voucher_id: str) -> str:
    attachment = owner.ok(owner.upload(JPG, "租金收據.jpg"))["result"]
    body = {"owner_kind": "voucher", "owner_id": voucher_id, "attachment_id": attachment}
    assert owner.post(f"{ACC}/attachments/link", body).status_code == 200
    return attachment


def test_package_manifest_and_audit(
    acc_owner: AccUser, prod_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    owner = acc_owner
    company = ready_2025(owner, prod_engine)
    rent = owner.ok(owner.get(f"{ACC}/vouchers?period=202506"))["items"][0]["id"]
    _attach(owner, rent)
    target = tmp_path / "archives" / company / "2025.zip"

    # 年結命令在封存包產生之後失敗：交易回滾，不留下封存包或暫存檔
    def broken(*_a: object, **_k: object) -> None:
        raise RuntimeError("稽核紀錄寫不進去")

    monkeypatch.setattr(closing_year.audit, "note", broken)
    with pytest.raises(RuntimeError):
        close_year(owner, 2025)
    monkeypatch.undo()
    pin(monkeypatch)
    assert not target.exists()
    assert not target.parent.exists() or list(target.parent.iterdir()) == []
    assert owner.ok(owner.get(f"{YEARS}/2025"))["status"] == "open"

    assert close_year(owner, 2025).status_code == 200
    assert target.is_file()
    assert [p.name for p in target.parent.iterdir()] == ["2025.zip"]
    res = owner.get(f"{YEARS}/2025/archive.zip")
    assert res.status_code == 200, res.text
    assert res.headers["content-type"] == "application/zip"
    assert res.content == target.read_bytes()
    with zipfile.ZipFile(io.BytesIO(res.content)) as zf:
        names = set(zf.namelist())
        manifest_bytes = zf.read("manifest.json")
        manifest = json.loads(manifest_bytes)
        contents = {name: zf.read(name) for name in names}
    assert PDFS <= names
    assert all(contents[p].startswith(b"%PDF") for p in PDFS)
    assert {"傳票/傳票.csv", "傳票/傳票明細.csv"} <= names
    [attached] = [n for n in names if n.startswith("原始憑證/")]
    assert contents[attached] == JPG and attached.endswith("租金收據.jpg")
    assert {f["path"] for f in manifest["files"]} == names - {"manifest.json"}
    for f in manifest["files"]:
        assert hashlib.sha256(contents[f["path"]]).hexdigest() == f["sha256"]
        assert len(contents[f["path"]]) == f["size"]
    assert manifest["fiscal_year"] == 2025
    assert manifest["generated_by"] and manifest["generated_at"].startswith("2026-02-10")
    assert manifest["coa_template"]
    vouchers_csv = contents["傳票/傳票.csv"].decode("utf-8-sig")
    assert "結帳傳票" in vouchers_csv and "年底提列折舊" in vouchers_csv
    # 稽核紀錄有 manifest 的雜湊
    digest = hashlib.sha256(manifest_bytes).hexdigest()
    with prod_engine.connect() as conn:
        changes = conn.execute(
            text(
                "SELECT changes FROM audit_log WHERE target_kind = 'acc_year'"
                " AND target_id = '2025' ORDER BY id DESC LIMIT 1"
            )
        ).scalar_one()
    assert changes["manifest_sha256"]["to"] == digest
    assert package.retention(date(2025, 12, 31)) == {
        "vouchers_until": date(2030, 12, 31),
        "books_until": date(2035, 12, 31),
    }
    # 檔案被換掉時不給下載
    target.write_bytes(b"not a zip")
    assert error(owner.get(f"{YEARS}/2025/archive.zip")) == (404, "file_missing")


def test_manual_pdf_and_export_all(
    acc_owner: AccUser,
    make_prod_client: Callable[..., TestClient],
    erp_app: TestClient,
    prod_engine: Engine,
):
    owner = acc_owner
    company = ready_2025(owner, prod_engine)
    data = owner.ok(owner.get(ARCHIVES))
    assert [a["verb"] for a in data["actions"]] == ["export_all", "manual"]
    assert [a["label"] for a in data["actions"]] == ["匯出全部年度封存包", "下載會計作業說明"]
    row = next(y for y in data["items"] if y["fiscal_year"] == 2025)
    assert row["archive_ready"] is False
    assert row["retention"] == {"vouchers_until": "2030-12-31", "books_until": "2035-12-31"}
    res = owner.get(f"{ARCHIVES}/manual.pdf")
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/pdf"
    assert res.content.startswith(b"%PDF")
    # 還沒年結：沒有封存包可以匯出、也沒有年度封存包可以下載
    assert error(owner.post(f"{ARCHIVES}/export-all", {})) == (409, "archive_empty")
    assert error(owner.get(f"{YEARS}/2025/archive.zip")) == (404, "record_missing")

    assert close_year(owner, 2025).status_code == 200
    export_id = owner.ok(owner.post(f"{ARCHIVES}/export-all", {}))["result"]
    res = owner.get(f"{ARCHIVES}/exports/{export_id}")
    assert res.status_code == 200
    [name] = [
        y["archive_file_name"]
        for y in owner.ok(owner.get(ARCHIVES))["items"]
        if y["fiscal_year"] == 2025
    ]
    with zipfile.ZipFile(io.BytesIO(res.content)) as zf:
        assert zf.namelist() == [name]
        assert zf.read(name) == owner.get(f"{YEARS}/2025/archive.zip").content
    # 只有建立匯出檔的帳號可以下載
    accountant = AccUser(erp_app.app, prod_engine, "acct@example.com")
    add_member(prod_engine, accountant, company, "accountant")
    assert error(accountant.get(f"{ARCHIVES}/exports/{export_id}")) == (404, "record_missing")
    assert accountant.get(f"{YEARS}/2025/archive.zip").status_code == 200
    assert error(owner.get(f"{ARCHIVES}/exports/not-an-id")) == (404, "record_missing")
    # 別家公司看不到這家公司的年度與封存包
    other = AccUser(erp_app.app, prod_engine, "other@example.com")
    other.ready_books(tax_id=TAX_IDS[1])
    assert error(other.get(f"{YEARS}/2025/archive.zip")) == (404, "record_missing")
    assert error(other.get(f"{ARCHIVES}/exports/{export_id}")) == (404, "record_missing")
    # 過期的匯出檔由每日清理刪除
    root = Path(erp_app.app.state.settings.app.storage_dir)
    [exported] = list((root / "archive-exports").glob("*/*/*.zip"))
    # 檔案的修改時間是真正的現在（不是測試固定的時間）
    later = datetime.now(UTC) + package.EXPORT_TTL * 2
    assert package.purge_exports(str(root), later) == 1
    assert not exported.exists()
