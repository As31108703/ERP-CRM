"""綠界物流替身的 HTTP 服務（只給端對端用）：
`python -m src.modules.logistics.providers.ecpay.stub_server --port 8080`。

- 綠界的路徑（`/Express/Create`、`/Express/map`、`/Helper/QueryLogisticsTradeInfo/V5`、列印）交給
  `EcpayLogisticsStub.handle`；
- `POST /_stub/mode {"mode", "message"?}` 切換模式（`ok`、`down`、`timeout_after_accept`；
  `mode == "reject_next"` 時以 `message` 退回下一個建單）。真的 HTTP 服務沒辦法模擬「連不上」與
  「處理完但逾時」：`down` 回 503、`timeout_after_accept` 處理完後回 504（正式程式把寫入類的 5xx
  當成不知道結果，和逾時相同）。
- `POST /_stub/notify {"code", "url"?, "origin"?, "account"?, "merchant_trade_no"?}` 送出有正確
  檢查碼的貨態通知，回 `{"status", "body", "url"}`。沒給 `url` 時用建單帶來的 `ServerReplyURL`
  （`stub.reply_url`）；`origin`（例如 `http://host.docker.internal:18381`）換掉網址的
  `scheme://主機:埠`，給在容器裡、而 ERP 後端跑在主機上的端對端用（compose 檔設定了
  `host.docker.internal`）。
- 參數不對（不認得的模式、缺 `code`、找不到物流訂單、`origin` 格式錯）回 422，送不出通知回 502，
  原因放在 `detail`。

`bootstrap.load()` 會匯入每個模組（裁定 R-28），所以這裡只定義 `create_app()` 工廠，匯入時不建立
任何服務；只有以 `python -m` 執行時才啟動。
"""

import argparse
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from fastapi import Body, FastAPI, HTTPException, Request, Response

from src.modules.logistics.providers.ecpay.stub import MODES, STUB_MERCHANT_ID, EcpayLogisticsStub


def _with_origin(url: str, origin: str) -> str:
    """把 `url` 的 `scheme://主機:埠` 換成 `origin`（路徑與查詢字串不變）。"""
    parts, base = urlsplit(url), urlsplit(origin)
    if base.scheme not in ("http", "https") or not base.netloc:
        raise ValueError("origin 格式不對")
    return urlunsplit((base.scheme, base.netloc, parts.path, parts.query, ""))


def create_app(stub: EcpayLogisticsStub | None = None) -> FastAPI:
    target = stub or EcpayLogisticsStub()
    app = FastAPI(title="綠界物流替身", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.stub = target

    @app.post("/_stub/mode")
    def set_mode(body: dict[str, Any] = Body(...)) -> dict[str, str]:  # noqa: B008
        mode = str(body.get("mode") or "")
        if mode == "reject_next":
            target.reject_next(str(body.get("message") or "替身：拒絕建單"))
            return {"mode": mode}
        if mode not in MODES:
            raise HTTPException(422, "不認得的模式")
        target.set_mode(mode)  # type: ignore[arg-type]
        return {"mode": mode}

    @app.post("/_stub/notify")
    def notify(body: dict[str, Any] = Body(...)) -> dict[str, Any]:  # noqa: B008
        account = str(body.get("account") or STUB_MERCHANT_ID)
        trade_no = body.get("merchant_trade_no")
        try:
            url = str(body.get("url") or target.reply_url(account, trade_no))
            if body.get("origin"):
                url = _with_origin(url, str(body["origin"]))
            reply = target.notify(url, account, str(body["code"]), merchant_trade_no=trade_no)
        except (KeyError, IndexError, ValueError):
            raise HTTPException(422, "缺少欄位或沒有這張物流訂單") from None
        except httpx.HTTPError:
            raise HTTPException(502, "送不出通知") from None
        return {"status": reply.status_code, "body": reply.text[:200], "url": url}

    @app.post("/{path:path}")
    async def call(path: str, request: Request) -> Response:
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
            content=reply.content,
            status_code=reply.status_code,
            media_type=reply.headers.get("content-type"),
        )

    return app


def main(argv: list[str] | None = None) -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="綠界物流替身")
    # 預設只聽本機；容器內（T18 的 compose）以 `--host 0.0.0.0` 執行
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args(argv)
    uvicorn.run(create_app(), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
