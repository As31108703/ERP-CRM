"""公開文件的 webhook 簽章範例（Python、PHP、Node.js）對同一組向量的檢查，不需要資料庫。

用法：
    python3 scripts/check_webhook_examples.py              # 沒有 php 或 node 時略過該語言
    python3 scripts/check_webhook_examples.py --require-php --require-node  # CI：缺任一種就失敗

向量以標準函式庫的 HMAC-SHA256 自行產生（與後端 `developer.signing` 相同的規則，但不匯入後端），
涵蓋：正確、輪換中的兩個 v1、密鑰錯、逾時、時間戳在未來超過容忍範圍、本文被改、標頭格式錯。三種語言的結果都要與預期相同。
後端測試 `tests/erp/developer/test_docs_examples.py` 另以後端的簽章程式產生向量做同樣的檢查。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

EXAMPLES = Path(__file__).resolve().parents[1] / "frontend/src/modules/developer/docs/examples"
T = 1_793_679_776
BODY = b'{"type":"order.shipped","data":{"order":{"external_order_id":"W1001"}}}'


def _header(t: int, secrets: list[str], body: bytes) -> str:
    sigs = [
        hmac.new(s.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest() for s in secrets
    ]
    return ",".join([f"t={t}", *(f"v1={v}" for v in sigs)])


def vectors() -> list[tuple[str, str, bytes, int, bool]]:
    good = _header(T, ["whsec_new"], BODY)
    rotated = _header(T, ["whsec_new", "whsec_old"], BODY)
    return [
        (good, "whsec_new", BODY, T + 10, True),
        (rotated, "whsec_old", BODY, T, True),
        (good, "whsec_other", BODY, T, False),
        (good, "whsec_new", BODY, T + 301, False),
        (good, "whsec_new", BODY, T - 301, False),
        (good, "whsec_new", BODY + b" ", T, False),
        ("v1=abc", "whsec_new", BODY, T, False),
    ]


def _cases() -> str:
    return json.dumps(
        [[h, s, base64.b64encode(b).decode("ascii"), now] for h, s, b, now, _ in vectors()]
    )


def check_python() -> list[bool]:
    verify = runpy.run_path(str(EXAMPLES / "verify.py"))["verify_erp_signature"]
    return [bool(verify(h, s, b, now)) for h, s, b, now, _ in vectors()]


def check_php(php: str) -> list[bool]:
    script = (
        "require $argv[1];"
        "$out = [];"
        "foreach (json_decode(file_get_contents('php://stdin'), true) as $c) {"
        "  $out[] = verify_erp_signature($c[0], $c[1], base64_decode($c[2]), $c[3]);"
        "}"
        "echo json_encode($out);"
    )
    run = subprocess.run(
        [php, "-r", script, "--", str(EXAMPLES / "verify.php")],
        input=_cases(),
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(run.stdout)


def check_node(node: str) -> list[bool]:
    script = (
        "const { verifyErpSignature } = await import(process.argv[1]);"
        "let input = '';"
        "for await (const chunk of process.stdin) input += chunk;"
        "const out = JSON.parse(input).map((c) =>"
        "  verifyErpSignature(c[0], c[1], Buffer.from(c[2], 'base64').toString('utf8'), c[3]));"
        "console.log(JSON.stringify(out));"
    )
    run = subprocess.run(
        [node, "--input-type=module", "-e", script, (EXAMPLES / "verify.js").as_uri()],
        input=_cases(),
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(run.stdout)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--require-php", action="store_true")
    parser.add_argument("--require-node", action="store_true")
    args = parser.parse_args()
    expected = [v[-1] for v in vectors()]
    failed = False
    results = {"python": check_python()}
    php = shutil.which("php")
    if php is None:
        if args.require_php:
            print("php：找不到 php（CI 需要先安裝 php-cli）")
            return 1
        print("php：略過（測試機沒有 php）")
    else:
        results["php"] = check_php(php)
    node = shutil.which("node")
    if node is None:
        if args.require_node:
            print("node：找不到 node（CI 需要先安裝 Node.js）")
            return 1
        print("node：略過（測試機沒有 node）")
    else:
        results["node"] = check_node(node)
    for lang, got in results.items():
        ok = got == expected
        failed |= not ok
        print(f"{lang}：{'OK' if ok else f'不符，預期 {expected}，實際 {got}'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
