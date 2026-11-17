"""年度封存包、保存年限、會計作業說明與匯出全部年度封存包（Task 21，細部設計 §5.16）。"""

import hashlib
import io
import json
import os
import zipfile
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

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
    # 下載檔名帶公司統一編號，記帳士下載好幾家的檔案不會同名（T22 R-m2）
    tax_id = owner.view()["company"]["tax_id"]
    assert [a["file_name"] for a in data["actions"]] == [
        f"{tax_id}_全部年度封存包.zip",
        f"{tax_id}_會計作業說明.pdf",
    ]
    row = next(y for y in data["items"] if y["fiscal_year"] == 2025)
    assert row["archive_ready"] is False
    assert row["retention"] == {"vouchers_until": "2030-12-31", "books_until": "2035-12-31"}
    res = owner.get(f"{ARCHIVES}/manual.pdf")
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/pdf"
    assert res.content.startswith(b"%PDF")
    assert quote(f"{tax_id}_會計作業說明.pdf") in res.headers["content-disposition"]
    # 還沒年結：沒有封存包可以匯出、也沒有年度封存包可以下載
    assert error(owner.post(f"{ARCHIVES}/export-all", {})) == (409, "archive_empty")
    assert error(owner.get(f"{YEARS}/2025/archive.zip")) == (404, "record_missing")

    assert close_year(owner, 2025).status_code == 200
    export_id = owner.ok(owner.post(f"{ARCHIVES}/export-all", {}))["result"]
    res = owner.get(f"{ARCHIVES}/exports/{export_id}")
    assert res.status_code == 200
    assert quote(f"{tax_id}_全部年度封存包.zip") in res.headers["content-disposition"]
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
    # 過期的匯出檔由每日清理刪除；匯出用的暫存檔已改名，沒有留下
    root = Path(erp_app.app.state.settings.app.storage_dir)
    assert list((root / "archive-exports").rglob(".build-*")) == []
    [exported] = list((root / "archive-exports").glob("*/*/*.zip"))
    # 檔案的修改時間是真正的現在（不是測試固定的時間）
    later = datetime.now(UTC) + package.EXPORT_TTL * 2
    assert package.purge_exports(str(root), later, set()) == 1
    assert not exported.exists()


def test_rename_failure_recovery_and_rebuild(
    acc_owner: AccUser, prod_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """年結提交後改名失敗：暫存檔就是封存包，每日清理不刪，下載時放回原位；檔案真的不見時
    「重新產生封存包」只重做檔案，不動傳票（I-1）。"""
    owner = acc_owner
    company = ready_2025(owner, prod_engine)
    target = tmp_path / "archives" / company / "2025.zip"
    real_replace = package.os.replace
    calls = {"n": 0}

    def flaky(src: object, dst: object) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("磁碟滿了")
        real_replace(src, dst)  # type: ignore[arg-type]

    monkeypatch.setattr(package.os, "replace", flaky)
    assert close_year(owner, 2025).status_code == 200
    assert calls["n"] == 1 and not target.exists()
    [kept] = list(target.parent.glob(".build-*.zip"))
    # 不相干的舊暫存檔照樣清掉，雜湊相符的不刪
    stray = target.parent / ".build-stray.zip"
    stray.write_bytes(b"junk")
    later = datetime.now(UTC) + package.EXPORT_TTL * 2
    with Session(prod_engine) as db:
        keep = package.closed_manifest_hashes(db)
    assert package.purge_exports(str(tmp_path), later, keep) == 1
    assert kept.exists() and not stray.exists()
    # 下載時放回原位
    res = owner.get(f"{YEARS}/2025/archive.zip")
    assert res.status_code == 200, res.text
    assert target.is_file() and not kept.exists()
    with prod_engine.connect() as conn:
        stored = conn.execute(
            text("SELECT manifest_sha256 FROM acc_year WHERE fiscal_year = 2025")
        ).scalar_one()
    assert package.manifest_sha_of(target) == stored
    data = owner.ok(owner.get(f"{YEARS}/2025"))
    assert data["archive_ready"] is True
    assert [a["verb"] for a in data["actions"]] == ["reopen"]

    # 檔案真的不見：年度顯示沒有封存包，可以重新產生
    target.unlink()
    assert error(owner.get(f"{YEARS}/2025/archive.zip"))[1] == "file_missing"
    data = owner.ok(owner.get(f"{YEARS}/2025"))
    assert data["archive_ready"] is False
    assert [a["verb"] for a in data["actions"]] == ["reopen", "rebuild_archive"]
    assert data["actions"][1]["label"] == "重新產生封存包"
    with prod_engine.connect() as conn:
        vouchers_before = conn.execute(text("SELECT count(*) FROM acc_voucher")).scalar_one()
    res = owner.post(f"{YEARS}/2025/rebuild_archive", {})
    assert res.status_code == 200, res.text
    assert owner.get(f"{YEARS}/2025/archive.zip").status_code == 200
    with prod_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM acc_voucher")).scalar_one() == (
            vouchers_before
        )
        new_hash = conn.execute(
            text("SELECT manifest_sha256 FROM acc_year WHERE fiscal_year = 2025")
        ).scalar_one()
        changes = conn.execute(
            text(
                "SELECT changes FROM audit_log WHERE target_kind = 'acc_year'"
                " AND target_id = '2025' ORDER BY id DESC LIMIT 1"
            )
        ).scalar_one()
    assert package.manifest_sha_of(target) == new_hash
    assert changes["manifest_sha256"] == {"from": stored, "to": new_hash}
    assert [a["verb"] for a in owner.ok(owner.get(f"{YEARS}/2025"))["actions"]] == ["reopen"]
    # 還沒年結的年度不能重新產生
    assert error(owner.post(f"{YEARS}/2026/rebuild_archive", {}))[1] in {
        "year_not_closed",
        "record_missing",
    }


def test_export_replay_snapshot_and_promotion_race(
    acc_owner: AccUser, prod_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """匯出：重送不再合成、合成後已年結的年度變了 409（R-m2）；放回原位時被別的請求搶先也算有
    封存包（R-m1）。"""
    owner = acc_owner
    company = ready_2025(owner, prod_engine)
    assert close_year(owner, 2025).status_code == 200
    exports = tmp_path / "archive-exports" / company
    real_prepare = package.prepare_export
    calls = {"n": 0}

    def counting(*args: object) -> package.PreparedExport:
        calls["n"] += 1
        return real_prepare(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(package, "prepare_export", counting)
    first = owner.ok(owner.post(f"{ARCHIVES}/export-all", {}, key="export-once"))["result"]
    again = owner.post(f"{ARCHIVES}/export-all", {}, key="export-once")
    assert again.status_code == 200 and again.json()["result"] == first
    assert again.json().get("replayed") is True
    assert calls["n"] == 1

    # 合成之後（取得鎖之前）已年結的年度或雜湊變了：409，暫存檔刪掉
    def stale(*args: object) -> package.PreparedExport:
        out = real_prepare(*args)  # type: ignore[arg-type]
        return package.PreparedExport(path=out.path, snapshot=((2025, "0" * 64),))

    monkeypatch.setattr(package, "prepare_export", stale)
    res = owner.post(f"{ARCHIVES}/export-all", {})
    assert error(res) == (409, "archive_changed")
    assert "請再匯出一次" in res.json()["error"]["message"]
    assert list(exports.rglob(".build-*")) == []
    assert len(list(exports.glob("*/*.zip"))) == 1

    # 放回原位時另一個請求剛好先放好了：改名失敗但目標檔已相符，照樣有封存包
    target = tmp_path / "archives" / company / "2025.zip"
    tmp = target.parent / ".build-race.zip"
    os.replace(target, tmp)
    real_replace = package.os.replace

    def raced(src: object, dst: object) -> None:
        real_replace(src, dst)  # type: ignore[arg-type]
        raise FileNotFoundError(src)

    monkeypatch.setattr(package.os, "replace", raced)
    assert owner.ok(owner.get(f"{YEARS}/2025"))["archive_ready"] is True
    monkeypatch.setattr(package.os, "replace", real_replace)
    assert target.is_file() and not tmp.exists()
    assert owner.get(f"{YEARS}/2025/archive.zip").status_code == 200
