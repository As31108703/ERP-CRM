"""簽發自架版授權檔（離線工具，不在 backend 的建置內容、不進映像；細部設計 §5.4.1）。

用法（在 repo 根目錄，離線環境執行）：
    uv run --project backend python scripts/license/issue_license.py \\
        --private-key PATH --key-id K --licensee-name 好客商行 --tax-id 12345675 \\
        --plan 標準方案 --seats 5 --modules inventory,purchasing,sales \\
        --expires 2027-12-31 [--record-limit R] [--api-keys A] [--updates-until 2027-12-31] \\
        > erpcrm.license

- 私鑰從 `--private-key` 的路徑讀取（`gen_keypair.py` 產生的 PEM）；也可以不給參數，改用環境變數
  `LICENSE_PRIVATE_KEY_FILE` 指定路徑。私鑰不印出、不寫進任何檔案。
- `--plan` 是方案名稱，原樣印在客戶每個畫面的頁尾（例如「標準方案」）。
- `--updates-until` 預設等於 `--expires`（年度訂閱，細部設計 §5.4.2）。
- 授權文字輸出到標準輸出；不印授權內容的明細（含客戶名稱與統一編號）。

格式與後端驗證共用 `backend/src/modules/license/payload.py`（不依賴資料庫或設定）。
"""

import argparse
import base64
import os
import sys
import uuid
from datetime import UTC, date, datetime
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

BACKEND = Path(__file__).resolve().parents[2] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from src.core.problem import Problem  # noqa: E402
from src.modules.company import tax_id as tax_ids  # noqa: E402
from src.modules.license.keys import PUBLIC_KEYS_DIR  # noqa: E402
from src.modules.license.payload import (  # noqa: E402
    LicenseError,
    LicensePayload,
    assemble,
    dumps,
    parse,
)
from src.platform.registry import PRODUCTION_MODULES  # noqa: E402

PRIVATE_KEY_ENV = "LICENSE_PRIVATE_KEY_FILE"


def load_private_key(path: str | Path) -> Ed25519PrivateKey:
    key = serialization.load_pem_private_key(Path(path).read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("私鑰不是 Ed25519 金鑰")
    return key


def issue(
    private_key: Ed25519PrivateKey,
    *,
    key_id: str,
    licensee_name: str,
    tax_id: str,
    plan: str,
    seats: int | None,
    modules: list[str] | tuple[str, ...],
    expires: date,
    record_limit: int | None = None,
    api_keys: int | None = None,
    updates_until: date | None = None,
    license_id: str | None = None,
    issued_at: datetime | None = None,
    public_keys_dir: Path = PUBLIC_KEYS_DIR,
) -> str:
    """簽發一份授權，回傳授權檔文字。內容先以後端的解析規則檢查，格式不合時 ValueError：
    統一編號要通過檢查碼、模組鍵要是正式版的模組；`public_keys/<key_id>.pub` 存在時，私鑰必須
    與它成對（避免用錯私鑰簽出客戶驗不過的授權）。"""
    try:
        tax_ids.validate(tax_id.strip())
    except Problem:
        raise ValueError("統一編號不正確（8 碼數字，檢查碼不符）") from None
    unknown = sorted({m.strip() for m in modules if m.strip()} - set(PRODUCTION_MODULES))
    if unknown:
        raise ValueError(
            f"不認得的模組：{', '.join(unknown)}（可用：{', '.join(PRODUCTION_MODULES)}）"
        )
    _check_key_pair(private_key, key_id, public_keys_dir)
    payload = LicensePayload(
        license_id=license_id or str(uuid.uuid4()),
        licensee_name=licensee_name.strip(),
        licensee_tax_id=tax_id.strip(),
        plan=plan.strip(),
        seats=seats,
        record_limit=record_limit,
        modules=tuple(m.strip() for m in modules if m.strip()),
        api_keys=api_keys,
        issued_at=(issued_at or datetime.now(UTC)).replace(microsecond=0),
        expires_at=expires,
        updates_until=updates_until or expires,
        key_id=key_id,
    )
    if payload.updates_until > payload.expires_at:
        raise ValueError("--updates-until 不能晚於 --expires")
    body = dumps(payload)
    text = assemble(body, private_key.sign(body))
    # 簽出來的授權要能被後端解析（欄位型別、長度、金鑰代號格式）
    parse(text)
    return text


def _check_key_pair(private_key: Ed25519PrivateKey, key_id: str, directory: Path) -> None:
    """`directory/<key_id>.pub` 存在時，私鑰的公鑰必須與它相同。"""
    path = directory / f"{key_id}.pub"
    if not path.is_file():
        return
    raw = private_key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    if path.read_text(encoding="ascii").strip() != base64.b64encode(raw).decode("ascii"):
        raise ValueError(f"私鑰與 {path.name} 的公鑰不成對，請確認金鑰代號與私鑰檔")


def _modules(value: str) -> list[str]:
    return [m.strip() for m in value.split(",") if m.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="簽發自架版授權檔（輸出到標準輸出）")
    parser.add_argument("--private-key", help=f"私鑰檔路徑（或環境變數 {PRIVATE_KEY_ENV}）")
    parser.add_argument("--key-id", required=True)
    parser.add_argument("--licensee-name", required=True)
    parser.add_argument("--tax-id", required=True)
    parser.add_argument("--plan", required=True, help="方案名稱，印在頁尾，例如「標準方案」")
    parser.add_argument("--seats", required=True, type=int)
    parser.add_argument("--record-limit", type=int)
    parser.add_argument("--modules", required=True, type=_modules, help="模組鍵，逗號分隔")
    parser.add_argument("--api-keys", type=int)
    parser.add_argument("--expires", required=True, type=date.fromisoformat)
    parser.add_argument("--updates-until", type=date.fromisoformat)
    args = parser.parse_args(argv)
    key_path = args.private_key or os.environ.get(PRIVATE_KEY_ENV)
    if not key_path:
        print(f"錯誤：請以 --private-key 或環境變數 {PRIVATE_KEY_ENV} 指定私鑰檔", file=sys.stderr)
        return 1
    try:
        key = load_private_key(key_path)
        text = issue(
            key,
            key_id=args.key_id,
            licensee_name=args.licensee_name,
            tax_id=args.tax_id,
            plan=args.plan,
            seats=args.seats,
            modules=args.modules,
            expires=args.expires,
            record_limit=args.record_limit,
            api_keys=args.api_keys,
            updates_until=args.updates_until,
        )
    except LicenseError as exc:
        print(f"錯誤：授權內容不符格式（{exc.code}），請檢查參數", file=sys.stderr)
        return 1
    except ValueError as exc:
        # 參數檢查的訊息不含金鑰內容；讀私鑰失敗的 ValueError 也只是格式說明
        print(f"錯誤：{exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"錯誤：無法讀取私鑰檔（{type(exc).__name__}）", file=sys.stderr)
        return 1
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
