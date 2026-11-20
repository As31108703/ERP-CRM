FROM python:3.12.8 AS builder

WORKDIR /workdir

# https://github.com/hadolint/hadolint/wiki/DL4006
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
# goose 固定版本：安裝腳本與執行檔都取自同一個 tag，不跟著 master 變動
ARG GOOSE_VERSION=v3.26.0
RUN pip install --no-cache-dir uv==0.11.6 \
    && curl -fsSL "https://raw.githubusercontent.com/pressly/goose/${GOOSE_VERSION}/install.sh" \
    | sh -s "${GOOSE_VERSION}"

COPY pyproject.toml uv.lock ./

ENV UV_HTTP_TIMEOUT=600

RUN uv sync --frozen --no-install-project --no-dev

FROM python:3.12.8-slim AS prod

ENV TZ=Asia/Taipei

# 報表 PDF 的中文字型（settings.app.pdf_font 預設 /usr/share/fonts/truetype/arphic/uming.ttc）
RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-arphic-uming \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /workdir

COPY --from=builder /workdir/.venv/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin/goose /usr/local/bin/goose
COPY . .

# 開發用映像（DEV_IMAGE=1）才建立標記檔：自架版授權另外接受環境變數 LICENSE_TEST_PUBLIC_KEYS 的
# 測試公鑰。正式發行的映像不帶這個建置參數；`.dev-image` 列在 .dockerignore，主機上的標記檔
# 不會被複製進映像（preflight R-34）
ARG DEV_IMAGE=0
RUN if [ "${DEV_IMAGE}" = "1" ]; then touch /workdir/.dev-image; fi

ENTRYPOINT [ "/workdir/docker-entrypoint.sh" ]

CMD ["python", "main.py"]
