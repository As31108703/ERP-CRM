"""產生簽發自架版授權用的 Ed25519 金鑰對（離線工具，不在 backend 的建置內容、不進映像）。

用法（在 repo 根目錄，離線環境執行）：
    uv run --project backend python scripts/license/gen_keypair.py --key-id k2027 --out-dir DIR

- `DIR/<key_id>.key`：私鑰（PEM、PKCS#8，不加密），檔案權限 600。只放在簽發用的離線環境，
  不放伺服器、不進 repo。
- `DIR/<key_id>.pub`：公鑰（一行 base64），放進 `backend/src/modules/license/public_keys/`。
- 標準輸出印出公鑰的 base64（公鑰不是機密）；私鑰內容不印出。

已有同名檔案時拒絕覆寫。
"""

import argparse
import base64
import os
import re
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

KEY_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


def generate(key_id: str, out_dir: Path) -> tuple[Path, Path, str]:
    """寫出 (私鑰檔, 公鑰檔, 公鑰 base64)。"""
    if not KEY_ID_RE.fullmatch(key_id):
        raise ValueError("金鑰代號只能用英數字、_ 與 -，最長 64 字")
    out_dir.mkdir(parents=True, exist_ok=True)
    private_path = out_dir / f"{key_id}.key"
    public_path = out_dir / f"{key_id}.pub"
    if private_path.exists() or public_path.exists():
        raise FileExistsError(f"{private_path} 或 {public_path} 已存在，不覆寫")
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    raw_public = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    public_b64 = base64.b64encode(raw_public).decode("ascii")
    # 建立時就只有擁有者可讀寫（不先以預設權限建立再改）
    fd = os.open(private_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(pem)
    os.chmod(private_path, 0o600)
    public_path.write_text(public_b64 + "\n", encoding="ascii")
    return private_path, public_path, public_b64


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="產生簽發授權用的 Ed25519 金鑰對")
    parser.add_argument("--key-id", required=True, help="金鑰代號（授權內容的 key_id）")
    parser.add_argument("--out-dir", required=True, type=Path, help="輸出目錄")
    args = parser.parse_args(argv)
    try:
        private_path, public_path, public_b64 = generate(args.key_id, args.out_dir)
    except (ValueError, FileExistsError) as exc:
        print(f"錯誤：{exc}", file=sys.stderr)
        return 1
    print(f"公鑰（{args.key_id}）：{public_b64}")
    print(f"公鑰檔：{public_path}（放進 backend/src/modules/license/public_keys/）")
    print(f"私鑰檔：{private_path}（權限 600）")
    print("提醒：私鑰只放在離線環境，不要放伺服器、不要進 repo、不要傳給任何人。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
