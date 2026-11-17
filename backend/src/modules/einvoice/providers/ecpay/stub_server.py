"""綠界替身的 HTTP 服務（只給端對端用）：
`python -m src.modules.einvoice.providers.ecpay.stub_server --port 8080`。

- `POST /B2CInvoice/<動作>`、`POST /B2BInvoice/<動作>` 交給 `EcpayStub.handle`；
- `POST /__stub/mode {"mode", "code"?, "message"?}` 切換替身模式。真的 HTTP 服務沒辦法模擬
  「連不上」與「處理完但逾時」：`down` 回 503、`timeout_after_commit` 處理完後回 504
  （正式程式把寫入類的 5xx 當成不知道結果，和逾時相同）。

`bootstrap.load()` 會匯入每個模組，所以這裡只定義 `create_app()` 工廠，匯入時不建立任何
服務；只有以 `python -m` 執行時才啟動。
"""

import argparse
from typing import Any

import httpx
from fastapi import Body, FastAPI, Request, Response

from src.modules.einvoice.providers.ecpay.stub import MODES, EcpayStub


def create_app(stub: EcpayStub | None = None) -> FastAPI:
    target = stub or EcpayStub()
    app = FastAPI(title="綠界電子發票替身", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.stub = target

    @app.post("/__stub/mode")
    def set_mode(body: dict[str, Any] = Body(...)) -> dict[str, str]:  # noqa: B008
        mode = str(body.get("mode") or "")
        if mode not in MODES:
            return {"error": "不認得的模式"}
        code = body.get("code")
        target.set_mode(
            mode,  # type: ignore[arg-type]
            code=int(code) if code is not None else None,
            message=body.get("message"),
        )
        return {"mode": mode}

    @app.post("/B2CInvoice/{action}")
    @app.post("/B2BInvoice/{action}")
    async def call(action: str, request: Request) -> Response:
        forwarded = httpx.Request(
            "POST", str(request.url), content=await request.body(), headers=request.headers.raw
        )
        try:
            reply = target.handle(forwarded)
        except httpx.ConnectError:
            return Response(status_code=503)
        except httpx.ReadTimeout:
            return Response(status_code=504)
        return Response(
            content=reply.content, status_code=reply.status_code, media_type="application/json"
        )

    return app


def main(argv: list[str] | None = None) -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="綠界電子發票替身")
    parser.add_argument("--host", default="0.0.0.0")  # noqa: S104  (容器內對其他服務開放)
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args(argv)
    uvicorn.run(create_app(), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
