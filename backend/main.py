import uvicorn

from src.app import create_app

app = create_app()

if __name__ == "__main__":
    # 每個請求由 RequestLogMiddleware 記一行（只有路由樣板），不另外記 uvicorn 的存取日誌
    uvicorn.run(app, host="0.0.0.0", port=8000, access_log=False)
