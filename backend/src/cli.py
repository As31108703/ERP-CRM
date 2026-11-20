"""正式模式的命令列工具：`python -m src.cli <子命令>`。

- `create-owner --email E --name N --company C --tax-id T [--industry retail|manufacturing]`：
  自架版第一次啟動時建立老闆帳號與公司（統一編號必填，一個統一編號就是一家公司）。
  密碼從標準輸入讀取（終端機時以不回顯的方式詢問），不接受命令列參數，
  避免出現在行程列表與 shell 歷史；
- `reset-password EMAIL`：沒有寄信設定時，印出一次性重設密碼連結（1 小時內有效）；
- `invite-link EMAIL --role R [--role R ...]`：沒有寄信設定時，印出加入公司的邀請連結
  （7 天內有效）；自架版只有一家公司，邀請一律加入這家公司；
- `platform-operator create --email E --name N`：雲端版建立第一位平台管理員（只能在還沒有任何
  有效的平台管理員時執行，之後由管理員在平台後台邀請）。密碼同樣從標準輸入讀取；印出兩步驟驗證的
  設定網址（只印這一次，不寫進日誌）；
- `jobs run-once [--kind K]`：執行一筆到期的背景工作（自架版與除錯用，子專案 2 §5.18），
  印出執行數；兩種模式都可以用，模擬模式只執行宣告 `simulation=True` 的種類；
- `upgrade [--yes]`：先備份、確認備份可讀，再套用資料庫更新並驗證（子專案 6 §5.4.3，
  `src/modules/ops/upgrade.py`）。結束碼：成功 0、失敗 1、前置檢查拒絕 2；
  `upgrade --mark-restored`：用備份還原後，把失敗的升級紀錄標記為已還原；
- `verify [--database restore_drill]`：資料驗證（庫存餘額、傳票借貸、稽核與只能新增的 trigger、
  未套用的 migration），只印代碼與計數；有任何一項不通過時結束碼 1。`--database restore_drill`
  改為檢查還原演練的資料庫（`backup drill --keep` 留下的）；
- `backup run`：做一份每日備份（`src/modules/ops/backup.py`，有設定 `APP__BACKUP__ENCRYPTION_KEY`
  時加密），並清除過期的備份；
- `backup decrypt SRC --out DST`：把加密的備份解密成 `pg_restore` 可以讀的檔案（不連資料庫）；
- `backup drill [--keep]`：還原演練：把最新的每日備份還原到演練資料庫（主資料庫名稱 +
  `_restore_drill`）並檢查，結果寫進 `ops_drill_log`，結束時刪掉演練資料庫（`--keep` 時留著給
  `verify --database restore_drill`）；失敗時結束碼 1；
- `ops daemon --only backup|drill`：常駐，每天 02:30 備份或 04:00 還原演練（台北時間）；
- `diagnose --out PATH`：產生去識別化的診斷包（zip，`src/modules/ops/diagnose.py`），印出每個
  檔案的摘要；不含資料內容、密碼或金鑰；
- `license reset-clock`：自架版。伺服器時鐘曾被調到未來又改回來、系統因此以未來的時間判斷授權
  而唯讀時，把看過的最晚時間重設為現在（寫平台稽核）。只有主機上的維運人員能執行，沒有對應的
  網頁或 API；
- `rotate-secret [--dry-run]`：換上新的 `APP__SECRET_KEY`（舊的放進 `APP__SECRET_KEYS_PREVIOUS`）
  後，把所有登記的加密欄位改用新金鑰重新加密（`src/modules/ops/rotate.py`，可以中斷、可以重複
  執行）；只印欄位名稱與筆數，不印金鑰或明文。有解不開的資料時結束碼 1，仍有舊金鑰的密文時
  結束碼 2。只在主機上執行，沒有對應的網頁或 API。

連結的網址開頭是 `APP__PUBLIC_URL`；沒有設定時只印出路徑。
連結只印到標準輸出給執行的人，不寫進日誌。
"""

import argparse
import getpass
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy.exc import OperationalError
from sqlmodel import Session, col, select

from src import bootstrap
from src.config.settings import Settings
from src.core import clock, logs
from src.core.db import make_engine
from src.core.problem import Problem
from src.modules.auth import passwords, service, tokens
from src.modules.auth.entity import AccountRow
from src.modules.company import service as company_service
from src.modules.license import state as license_state
from src.modules.ops import backup as ops_backup
from src.modules.ops import crypto as ops_crypto
from src.modules.ops import daemon as ops_daemon
from src.modules.ops import diagnose as ops_diagnose
from src.modules.ops import drill as ops_drill
from src.modules.ops import pgtools
from src.modules.ops import rotate as ops_rotate
from src.modules.ops import upgrade as ops_upgrade
from src.modules.ops import verify as ops_verify
from src.modules.platform_admin import operators as platform_operators
from src.platform import audit, jobs
from src.platform.context import WorkspaceRow
from src.platform.instance import check_instance


class CliError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@contextmanager
def session_for(settings: Settings) -> Iterator[Session]:
    """連到設定的資料庫；先確認資料庫的模式標記與 APP__MODE 相符。"""
    engine = make_engine(settings)
    try:
        check_instance(engine, settings)
        with Session(engine, expire_on_commit=False) as db:
            yield db
    finally:
        engine.dispose()


def create_owner_account(
    db: Session, settings: Settings, email: str, name: str, password: str
) -> AccountRow:
    """建立已驗證的老闆帳號（由管理者在主機上建立，不需要驗證信）。呼叫端負責提交。"""
    address, key = service.parse_email(email)
    display_name = service.parse_display_name(name)
    passwords.check_policy(password)
    now = clock.utcnow()
    account_id = service.insert_account(
        db,
        now,
        email=address,
        key=key,
        display_name=display_name,
        password_hash=passwords.hash_password(password),
        verified=True,
    )
    if account_id is None:
        raise Problem(409, "account_exists", "這個 email 已經有帳號")
    account = db.get(AccountRow, account_id)
    assert account is not None
    return account


def create_company(
    db: Session,
    settings: Settings,
    account: AccountRow,
    name: str,
    tax_id: str,
    industry: str = "retail",
) -> None:
    """以老闆身分建立公司（自架版已有公司時 409 single_company）。呼叫端負責提交。

    與網頁建立公司相同，在同一個交易寫入稽核紀錄（沒有 IP 與 User-Agent）。"""
    now = clock.utcnow()
    company = company_service.create_company(
        db, settings, account.id, tax_id=tax_id, name=name, industry=industry, now=now
    )
    fields = {
        "company_name": company.company_name,
        "tax_id": company.tax_id,
        "industry": company.industry,
    }
    audit.record(
        SimpleNamespace(db=db, now=now),
        "company.create",
        "company",
        str(company.id),
        audit.diff({}, fields, frozenset()),
        company_id=company.id,
        account_id=account.id,
    )


def _read_password() -> str:
    if sys.stdin.isatty():
        first = getpass.getpass("密碼（至少 12 個字元）：")
        second = getpass.getpass("再輸入一次：")
        if first != second:
            raise CliError("password_mismatch", "兩次輸入的密碼不同")
        return first
    return sys.stdin.readline().rstrip("\r\n")


def _account(db: Session, email: str) -> AccountRow:
    _address, key = service.parse_email(email)
    account = service.account_by_key(db, key)
    if account is None or account.disabled_at is not None:
        raise CliError("account_missing", "找不到這個帳號")
    return account


def _print_link(settings: Settings, purpose: tokens.Purpose, token: str, note: str) -> None:
    link = tokens.link(service.public_origin(settings), purpose, token)
    print(note)
    print(link)
    if not service.public_origin(settings):
        print("（未設定 APP__PUBLIC_URL，請在路徑前加上網站網址）")


def _create_owner(args: argparse.Namespace, settings: Settings) -> None:
    if settings.app.deployment != "self_hosted":
        raise CliError("not_available", "create-owner 只用於自架版；雲端版請由網頁註冊")
    password = _read_password()
    with session_for(settings) as db:
        account = create_owner_account(db, settings, args.email, args.name, password)
        create_company(db, settings, account, args.company, args.tax_id, args.industry)
        db.commit()
    print("已建立老闆帳號與公司，請用 email 與密碼登入。")


def _reset_password(args: argparse.Namespace, settings: Settings) -> None:
    with session_for(settings) as db:
        account = _account(db, args.email)
        token = tokens.issue(db, "reset_password", clock.utcnow(), account_id=account.id)
        db.commit()
    _print_link(settings, "reset_password", token, "重設密碼連結（1 小時內有效，只能使用一次）：")


def _invite_link(args: argparse.Namespace, settings: Settings) -> None:
    if settings.app.deployment != "self_hosted":
        raise CliError("not_available", "invite-link 只用於自架版；雲端版請由公司設定寄出邀請")
    roles = company_service.parse_roles(args.role, settings)
    email, key = service.parse_email(args.email)
    with session_for(settings) as db:
        company = db.exec(
            select(WorkspaceRow).where(
                col(WorkspaceRow.tax_id).is_not(None), col(WorkspaceRow.archived_at).is_(None)
            )
        ).first()
        if company is None:
            raise CliError("company_missing", "尚未建立公司，請先執行 create-owner")
        now = clock.utcnow()
        row, token = company_service.issue_invitation(
            db, company, email=email, key=key, roles=roles, invited_by=None, now=now
        )
        # 命令列沒有操作的帳號；受邀人的 email 是個資，只記已變更
        audit.record(
            SimpleNamespace(db=db, now=now),
            "company.invite",
            "invitation",
            str(row.id),
            audit.diff({}, {"email": email, "roles": roles}, frozenset({"email"})),
            company_id=company.id,
            account_id=None,
        )
        db.commit()
    _print_link(settings, "invite", token, "邀請連結（7 天內有效，只能使用一次）：")


def _platform_operator_create(args: argparse.Namespace, settings: Settings) -> None:
    if settings.app.deployment != "cloud":
        raise CliError("not_available", "平台管理後台只用於雲端版")
    password = _read_password()
    with session_for(settings) as db:
        # 已有平台管理員時 409 admin_exists（結束碼 1「已有平台管理員，請由管理員邀請」）
        _operator, uri = platform_operators.create_first_admin(
            db, settings, email=args.email, name=args.name, password=password
        )
        db.commit()
    print("已建立平台管理員。請用驗證器 App（例如 Google Authenticator）掃描或手動輸入以下網址：")
    print(uri)
    print(
        "這個網址只顯示這一次，請不要轉傳或截圖保存。手機遺失時無法自行重設，"
        "請由另一位平台管理員邀請新帳號，再停用原本的帳號。"
    )


def _jobs_run_once(args: argparse.Namespace, settings: Settings) -> None:
    engine = make_engine(settings)
    try:
        check_instance(engine, settings)
        count = jobs.run_once(engine, settings, kind=args.kind, worker_id="cli")
    finally:
        engine.dispose()
    print(f"執行了 {count} 筆背景工作")


def _upgrade(args: argparse.Namespace, settings: Settings) -> int:
    if args.mark_restored:
        return ops_upgrade.mark_restored(settings)
    if not args.yes:
        if not sys.stdin.isatty():
            print("請加上 --yes 確認升級（會先備份資料庫，再套用資料庫更新）", file=sys.stderr)
            return ops_upgrade.EXIT_REFUSED
        answer = input("升級前會先備份資料庫，再套用資料庫更新。確定要升級嗎？（y/N）")
        if answer.strip().casefold() not in ("y", "yes"):
            print("已取消升級")
            return ops_upgrade.EXIT_REFUSED
    return ops_upgrade.run(settings)


# `verify --database` 接受的名稱 → 資料庫（呼叫時才讀，演練資料庫名稱只有一個來源）
VERIFY_DATABASES = ("restore_drill",)


def _verify(args: argparse.Namespace, settings: Settings) -> int:
    target = settings
    if args.database == "restore_drill":
        name = ops_drill.check_database(ops_drill.drill_database(settings), settings)
        target = ops_drill.drill_settings(settings, name)
        print(f"檢查還原演練的資料庫（{name}）")
    try:
        with session_for(target) as db:
            results = ops_verify.run_checks(db)
            tables = len(ops_verify.table_counts(db))
    except OperationalError:
        if target is settings:
            raise
        # 只說明原因，不印連線錯誤（含主機與資料庫名稱）
        raise CliError(
            "drill_missing",
            "還原演練的資料庫不存在或連不上（演練結束時會刪除），"
            "請先執行 python -m src.cli backup drill --keep",
        ) from None
    for result in results:
        print(f"{result.code}：{'通過' if result.ok else '不通過'}（{result.count}）")
    print(f"資料表：{tables} 張")
    return 0 if all(r.ok for r in results) else 1


def _checked_engine(settings: Settings) -> None:
    """確認資料庫的模式標記與 APP__MODE 相符（備份與演練之前）。"""
    engine = make_engine(settings)
    try:
        check_instance(engine, settings)
    finally:
        engine.dispose()


def _backup_run(args: argparse.Namespace, settings: Settings) -> int:
    _checked_engine(settings)
    ops_daemon.install_sigterm()
    try:
        path = ops_backup.run_backup(settings, clock.utcnow())
    except (ops_backup.BackupError, ops_crypto.BackupCryptoError) as exc:
        raise CliError("backup_failed", str(exc)) from None
    except pgtools.ToolError as exc:
        raise CliError("backup_failed", pgtools.safe_message(exc, settings)) from None
    print(f"已備份：{path}")
    return 0


def _backup_decrypt(args: argparse.Namespace, settings: Settings) -> int:
    keys = ops_crypto.configured_keys(settings.app.backup)
    if not keys:
        raise CliError("backup_key_missing", "沒有設定 APP__BACKUP__ENCRYPTION_KEY，無法解密")
    source, target = os.path.abspath(args.src), os.path.abspath(args.out)
    if os.path.lexists(target):
        raise CliError("output_exists", "輸出檔已存在，請指定新的檔名")
    try:
        ops_crypto.decrypt_file(Path(source), Path(target), keys)
    except ops_crypto.BackupCryptoError as exc:
        raise CliError("backup_decrypt_failed", str(exc)) from None
    except OSError as exc:
        raise CliError("backup_decrypt_failed", f"無法讀寫檔案（{exc.strerror}）") from None
    print(f"已解密：{target}")
    print("解密後的檔案含公司資料，用完請刪除。")
    return 0


def _backup_drill(args: argparse.Namespace, settings: Settings) -> int:
    _checked_engine(settings)
    ops_daemon.install_sigterm()
    result = ops_drill.run_drill(settings, clock.utcnow(), keep=args.keep)
    if result.unreachable:
        raise CliError("drill_failed", result.message)
    print(result.message)
    if result.kept:
        print(
            f"演練資料庫 {result.database} 留著供 verify --database restore_drill 檢查；"
            "裡面是明文的完整資料，檢查完請再執行一次 backup drill（不加 --keep）刪除"
        )
    for check in result.checks:
        print(f"{check['code']}：{'通過' if check['ok'] else '不通過'}（{check['count']}）")
    for table, (expected, actual) in result.count_diff.items():
        print(f"{table}：備份當下 {expected}，還原後 {actual}")
    return 0 if result.ok else 1


def _ops_daemon(args: argparse.Namespace, settings: Settings) -> int:
    logs.configure(settings, process="ops")
    _checked_engine(settings)
    ops_daemon.install_sigterm()
    ops_daemon.run(settings, args.only)
    return 0


def _diagnose(args: argparse.Namespace, settings: Settings) -> int:
    target = os.path.abspath(args.out)
    if os.path.lexists(target):
        raise CliError("output_exists", "輸出檔已存在，請指定新的檔名")
    with session_for(settings) as db:
        content, files = ops_diagnose.build_bundle(db, settings, clock.utcnow())
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(content)
    print(f"已產生診斷包：{target}")
    for item in files:
        print(f"- {item['name']}：{item['summary']}")
    print("診斷包不會自動傳給任何人，需要時請自行寄給客服。")
    return 0


def _rotate_secret(args: argparse.Namespace, settings: Settings) -> int:
    engine = make_engine(settings)
    try:
        check_instance(engine, settings)
        result = ops_rotate.run(engine, settings, dry_run=args.dry_run)
    except ops_rotate.RotateError as exc:
        raise CliError("rotate_mismatch", str(exc)) from None
    finally:
        engine.dispose()
    for line in ops_rotate.report(result):
        print(line)
    return result.exit_code


def _license_reset_clock(args: argparse.Namespace, settings: Settings) -> None:
    if settings.app.deployment != "self_hosted":
        raise CliError("not_available", "license reset-clock 只用於自架版")
    with session_for(settings) as db:
        license_state.reset_clock(db)
        db.commit()
    print("已把授權看過的最晚時間重設為現在。")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m src.cli", description="星軌 ERP-CRM 正式模式工具"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    owner = sub.add_parser("create-owner", help="自架版：建立第一個老闆帳號與公司")
    owner.add_argument("--email", required=True)
    owner.add_argument("--name", required=True, help="顯示名稱")
    owner.add_argument("--company", required=True, help="公司名稱")
    owner.add_argument("--tax-id", required=True, help="統一編號（8 碼）")
    owner.add_argument(
        "--industry", default="retail", help="產業範本：retail（零售）或 manufacturing（製造）"
    )
    owner.set_defaults(run=_create_owner)

    reset = sub.add_parser("reset-password", help="印出一次性重設密碼連結")
    reset.add_argument("email")
    reset.set_defaults(run=_reset_password)

    invite = sub.add_parser("invite-link", help="印出加入公司的邀請連結")
    invite.add_argument("email")
    invite.add_argument(
        "--role",
        action="append",
        required=True,
        help="角色，可重複：owner、accountant、sales、warehouse、bookkeeper",
    )
    invite.set_defaults(run=_invite_link)

    platform = sub.add_parser("platform-operator", help="雲端版：平台管理後台的營運人員")
    platform_sub = platform.add_subparsers(dest="platform_command", required=True)
    first = platform_sub.add_parser("create", help="建立第一位平台管理員")
    first.add_argument("--email", required=True)
    first.add_argument("--name", required=True, help="顯示名稱")
    first.set_defaults(run=_platform_operator_create)

    jobs_parser = sub.add_parser("jobs", help="背景工作")
    jobs_sub = jobs_parser.add_subparsers(dest="jobs_command", required=True)
    run_once = jobs_sub.add_parser("run-once", help="執行一筆到期的背景工作")
    run_once.add_argument("--kind", default=None, help="只執行這個種類")
    run_once.set_defaults(run=_jobs_run_once, any_mode=True)

    upgrade = sub.add_parser("upgrade", help="先備份再套用資料庫更新並驗證")
    upgrade.add_argument("--yes", action="store_true", help="不詢問，直接升級")
    upgrade.add_argument(
        "--mark-restored",
        action="store_true",
        help="已用備份還原：把失敗的升級紀錄標記為已還原",
    )
    upgrade.set_defaults(run=_upgrade)

    verify = sub.add_parser("verify", help="資料驗證（只印代碼與計數）")
    verify.add_argument(
        "--database",
        choices=VERIFY_DATABASES,
        default=None,
        help="restore_drill：檢查還原演練的資料庫",
    )
    verify.set_defaults(run=_verify)

    backup_parser = sub.add_parser("backup", help="每日備份、解密與還原演練")
    backup_sub = backup_parser.add_subparsers(dest="backup_command", required=True)
    backup_run = backup_sub.add_parser("run", help="做一份每日備份並清除過期的備份")
    backup_run.set_defaults(run=_backup_run)
    decrypt = backup_sub.add_parser("decrypt", help="把加密的備份解密成 pg_restore 可以讀的檔案")
    decrypt.add_argument("src", help="加密的備份檔（.dump.enc）")
    decrypt.add_argument("--out", required=True, help="解密後的檔案（不能已存在）")
    decrypt.set_defaults(run=_backup_decrypt)
    drill_parser = backup_sub.add_parser("drill", help="還原演練：還原最新的每日備份並檢查")
    drill_parser.add_argument(
        "--keep",
        action="store_true",
        help="演練結束後留著演練資料庫，供 verify --database restore_drill 檢查（預設刪除）",
    )
    drill_parser.set_defaults(run=_backup_drill)

    ops_parser = sub.add_parser("ops", help="維運常駐程序")
    ops_sub = ops_parser.add_subparsers(dest="ops_command", required=True)
    daemon_parser = ops_sub.add_parser("daemon", help="依排程執行備份或還原演練")
    daemon_parser.add_argument(
        "--only",
        required=True,
        choices=tuple(ops_daemon.SCHEDULE),
        help="backup：每天 02:30 備份；drill：每天 04:00 還原演練（台北時間）",
    )
    daemon_parser.set_defaults(run=_ops_daemon)

    diagnose = sub.add_parser("diagnose", help="產生去識別化的診斷包")
    diagnose.add_argument("--out", required=True, help="診斷包（zip）的路徑（不能已存在）")
    diagnose.set_defaults(run=_diagnose)

    rotate = sub.add_parser("rotate-secret", help="所有加密欄位改用目前的 APP__SECRET_KEY 重新加密")
    rotate.add_argument("--dry-run", action="store_true", help="只統計，不寫入資料庫")
    rotate.set_defaults(run=_rotate_secret)

    license_parser = sub.add_parser("license", help="自架版授權")
    license_sub = license_parser.add_subparsers(dest="license_command", required=True)
    reset_clock = license_sub.add_parser(
        "reset-clock", help="時鐘曾被調到未來又改回來時，把看過的最晚時間重設為現在"
    )
    reset_clock.set_defaults(run=_license_reset_clock)
    return parser


def main(argv: list[str] | None = None, *, settings: Settings | None = None) -> int:
    args = _parser().parse_args(argv)
    # 與 API 相同的模組登記：建立公司的掛鉤（開帳日）與正式版模組都要登記好
    bootstrap.load()
    try:
        settings = settings or Settings()
        if settings.app.mode != "production" and not getattr(args, "any_mode", False):
            raise CliError("not_available", "命令列工具只用於正式模式（APP__MODE=production）")
        result = args.run(args, settings)
    except (CliError, Problem) as exc:
        print(f"錯誤（{exc.code}）：{exc.message}", file=sys.stderr)
        return 1
    # 大部分子命令成功時不回傳；upgrade、verify、rotate-secret、backup 等回傳自己的結束碼
    return result if isinstance(result, int) else 0


if __name__ == "__main__":
    sys.exit(main())
