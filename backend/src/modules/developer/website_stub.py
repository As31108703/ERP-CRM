"""官網測試替身（假的官網 webhook 接收器，只給端對端用）：
`python -m src.modules.developer.website_stub --port 8090`。

- `POST /hooks/<任意路徑>`：收 webhook，以這個路徑設定的密鑰（沒有時用預設密鑰）驗 `Erp-Signature`
  （與公開文件的 `verify.py` 相同的規則，`signing.verify`），記下 `{path, event_id, type, verified,
  data}`，一律回 200（驗不過的也記下，`verified` 是 false，讓測試看得出原因）；
- `POST /__stub/secret {"path", "secret"}`：設定某個路徑的密鑰（開發者頁建立 webhook 時只顯示一次的
  `whsec_…`）；每個端對端情境用自己的路徑，彼此不混；路徑不是 `/hooks/` 開頭或密鑰空白時回 422；
- `GET /received[?path=…]`：收到的事件（依收到順序）；`POST /__stub/reset` 清空；`GET /health`。

密鑰與事件只在記憶體，重新啟動就清空；不連資料庫、不讀 `.env`。預設密鑰可用
`--secret` 或環境變數 `WEBSITE_STUB_SECRET` 指定（只給手動測試）。

`bootstrap.load()` 會匯入每個模組（裁定 R-28），所以這裡只定義 `create_app()` 工廠，匯入時不建立
任何服務；只有以 `python -m` 執行時才啟動。
"""

import argparse
import json
import os
import threading
import time
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Request

from src.modules.developer import signing

# 記憶體裡最多留幾筆事件（替身長時間開著時不會一直長大）
MAX_EVENTS = 2000


def create_app(default_secret: str | None = None) -> FastAPI:
    app = FastAPI(title="官網測試替身", docs_url=None, redoc_url=None, openapi_url=None)
    lock = threading.Lock()
    secrets: dict[str, str] = {}
    received: list[dict[str, Any]] = []

    @app.get("/health")
    def health() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/__stub/secret")
    def set_secret(body: dict[str, Any] = Body(...)) -> dict[str, str]:  # noqa: B008
        path, secret = str(body.get("path") or ""), str(body.get("secret") or "")
        if not path.startswith("/hooks/") or not secret:
            raise HTTPException(422, "path 要以 /hooks/ 開頭，secret 不能是空的")
        with lock:
            secrets[path] = secret
        return {"path": path}

    @app.post("/__stub/reset")
    def reset() -> dict[str, bool]:
        with lock:
            secrets.clear()
            received.clear()
        return {"ok": True}

    @app.get("/received")
    def list_received(path: str | None = None) -> list[dict[str, Any]]:
        with lock:
            return [e for e in received if path is None or e["path"] == path]

    @app.post("/hooks/{rest:path}")
    async def hook(rest: str, request: Request) -> dict[str, bool]:
        path = f"/hooks/{rest}"
        raw = await request.body()
        with lock:
            secret = secrets.get(path, default_secret)
        verified = secret is not None and signing.verify(
            request.headers.get("erp-signature", ""), secret, raw, int(time.time())
        )
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = None
        data = payload.get("data") if isinstance(payload, dict) else None
        event = {
            "path": path,
            "event_id": request.headers.get("erp-event-id"),
            "type": request.headers.get("erp-event-type"),
            "verified": verified,
            "data": data,
        }
        with lock:
            received.append(event)
            del received[:-MAX_EVENTS]
        return {"ok": True}

    return app


def main(argv: list[str] | None = None) -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="官網測試替身（webhook 接收器）")
    # 預設只聽本機；容器內（docker-compose.channels-e2e.yaml）以 `--host 0.0.0.0` 執行
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--secret", default=os.environ.get("WEBSITE_STUB_SECRET") or None)
    args = parser.parse_args(argv)
    uvicorn.run(create_app(args.secret), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
