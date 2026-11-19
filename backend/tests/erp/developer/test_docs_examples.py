"""公開文件範例的驗證（子專案 5 Task 18）：

- `test_python_example_against_sandbox`：照快速開始（`docs/examples/quickstart.sh`）的每一個 curl
  步驟（從檔案解析出方法、路徑與本文，文件改了測試跟著改），以 TestClient 對模擬模式的沙盒執行；
  收到的 webhook 以公開的 `verify.py` 驗證簽章。
- `test_php_example`：同一組簽章向量以公開的 `verify.php` 驗證（測試機沒有 php 時略過；CI 會安裝
  php-cli 執行，裁定「php in CI」）。
"""

import base64
import json
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine

from src.modules.developer import signing
from src.modules.developer.webhooks import WEBHOOK_EVENTS
from tests.conftest import TEST_SECRET_KEY
from tests.erp.developer.helpers import DEV, Receiver, run_jobs
from tests.erp.developer.open_helpers import ALL_SCOPES, VERIFY_PY, verify_erp_signature
from tests.erp.einvoice.conftest import _einvoice_hooks, _simulated_provider  # noqa: F401
from tests.helpers import ApiClient, stocked_product

EXAMPLES = VERIFY_PY.parent
QUICKSTART = EXAMPLES / "quickstart.sh"
VERIFY_PHP = EXAMPLES / "verify.php"
HOOK = "http://hooks.example.com/erp/webhook"
# 快速開始的品項是範例商品編號，換成沙盒工作區真正的商品編號（文件也這樣要求）
EXAMPLE_CODE = "A001"

_CURL = re.compile(r"^curl -sS (?P<rest>.*?)(?=^\S|\Z)", re.MULTILINE | re.DOTALL)


def quickstart_steps() -> list[dict[str, Any]]:
    """快速開始的 curl 步驟：`{method, path, idempotency_key, body}`（路徑不含 `$API`）。"""
    text = QUICKSTART.read_text(encoding="utf-8")
    steps = []
    for m in _CURL.finditer(text):
        rest = m.group("rest")
        method = "POST" if "-X POST" in rest else "GET"
        url = re.search(r'"\$API(?P<path>[^"]*)"', rest)
        assert url is not None, rest
        key = re.search(r'-H "Idempotency-Key: (?P<k>[^"]+)"', rest)
        body = re.search(r"-d '(?P<b>.*?)'", rest, re.DOTALL)
        steps.append(
            {
                "method": method,
                "path": url.group("path"),
                "idempotency_key": key.group("k") if key else None,
                "body": json.loads(body.group("b")) if body else None,
            }
        )
    return steps


def test_quickstart_has_every_step():
    """解析得到的步驟就是文件上的五個 API 呼叫（避免解析失敗時測試什麼都沒跑）。"""
    assert [(s["method"], s["path"].split("?")[0]) for s in quickstart_steps()] == [
        ("GET", "/products"),
        ("POST", "/orders"),
        ("GET", "/orders/W1001"),
        ("POST", "/sandbox/orders/W1001/simulate"),
        ("GET", "/events"),
    ]


@pytest.fixture
def sandbox_ui(make_client: Callable[..., TestClient]) -> ApiClient:
    ui = ApiClient(make_client(secret_key=SecretStr(TEST_SECRET_KEY)))
    ui.setup()
    stocked_product(ui, [(5, 100)])
    return ui


def test_python_example_against_sandbox(sandbox_ui: ApiClient, db_engine: Engine):
    ui = sandbox_ui
    res = ui.mutate("POST", f"{DEV}/keys", {"name": "快速開始", "scopes": ALL_SCOPES})
    assert res.status_code == 200, res.text
    token = res.json()["reveal"]["key"]
    assert token.startswith("erp_test_")
    res = ui.mutate("POST", f"{DEV}/webhooks", {"url": HOOK, "events": list(WEBHOOK_EVENTS)})
    assert res.status_code == 200, res.text
    secret = res.json()["reveal"]["secret"]
    receiver = Receiver().install()

    app = ui.client.app
    settings = app.state.settings  # type: ignore[attr-defined]
    api = TestClient(app, base_url="http://testserver")
    code: str | None = None
    for step in quickstart_steps():
        headers = {"Authorization": f"Bearer {token}"}
        if step["idempotency_key"]:
            headers["Idempotency-Key"] = step["idempotency_key"]
        url = "/api/open/v1" + step["path"]
        if step["method"] == "GET":
            res = api.get(url, headers=headers)
        else:
            body = json.loads(json.dumps(step["body"]).replace(EXAMPLE_CODE, code or EXAMPLE_CODE))
            res = api.post(url, json=body, headers=headers)
        assert res.status_code in (200, 201), (step["path"], res.text)
        if step["path"] == "/products":
            code = res.json()["items"][0]["code"]
        run_jobs(db_engine, settings)

    events = api.get(
        "/api/open/v1/events",
        params={"since": "2000-01-01T00:00:00Z"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert events.status_code == 200, events.text
    # webhook：建單與模擬出貨各一則，簽章以公開的 verify.py 驗證
    verify = verify_erp_signature()
    now = int(time.time())
    assert [json.loads(r.content)["type"] for r in receiver.requests] == [
        "order.accepted",
        "order.shipped",
    ]
    for request in receiver.requests:
        assert verify(request.headers["Erp-Signature"], secret, request.content, now)
        assert not verify(request.headers["Erp-Signature"], "whsec_wrong", request.content, now)


def _vectors() -> list[tuple[str, str, bytes, int, bool]]:
    """（標頭、密鑰、原始本文、現在時間、預期）：正確、輪換中的兩個 v1、密鑰錯、
    逾時（過去與未來）、本文被改、格式錯。"""
    body = b'{"type":"order.shipped","data":{"order":{"external_order_id":"W1001"}}}'
    t = 1_793_679_776
    good = signing.signature_header(t, ["whsec_new"], body)
    rotated = signing.signature_header(t, ["whsec_new", "whsec_old"], body)
    return [
        (good, "whsec_new", body, t + 10, True),
        (rotated, "whsec_old", body, t, True),
        (good, "whsec_other", body, t, False),
        (good, "whsec_new", body, t + 301, False),
        (good, "whsec_new", body, t - 301, False),
        (good, "whsec_new", body + b" ", t, False),
        ("v1=abc", "whsec_new", body, t, False),
    ]


def test_python_vectors():
    verify = verify_erp_signature()
    for header, secret, body, now, expected in _vectors():
        assert verify(header, secret, body, now) is expected, header


def test_php_example():
    php = shutil.which("php")
    if php is None:
        pytest.skip("測試機沒有 php")
    script = (
        "require $argv[1];"
        "$cases = json_decode(file_get_contents('php://stdin'), true);"
        "$out = [];"
        "foreach ($cases as $c) {"
        "  $out[] = verify_erp_signature($c[0], $c[1], base64_decode($c[2]), $c[3]);"
        "}"
        "echo json_encode($out);"
    )
    vectors = _vectors()
    payload = json.dumps(
        [[h, s, _b64(b), now] for h, s, b, now, _expected in vectors], ensure_ascii=False
    )
    result = subprocess.run(
        [php, "-r", script, "--", str(Path(VERIFY_PHP))],
        input=payload,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert json.loads(result.stdout) == [expected for *_rest, expected in vectors]


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")
