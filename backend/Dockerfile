FROM python:3.12.8 AS builder

WORKDIR /workdir

# https://github.com/hadolint/hadolint/wiki/DL4006
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
# goose 固定版本：安裝腳本與執行檔都取自同一個 tag，不跟著 master 變動
ARG GOOSE_VERSION=v3.26.0
RUN pip install --no-cache-dir uv==0.11.6 \
    && curl -fsSL "https://raw.githubusercontent.com/pressly/goose/${GOOSE_VERSION}/install.sh" \
    | sh -s "${GOOSE_VERSION}"

# PostgreSQL 官方 apt 套件庫（PGDG）的簽章金鑰：以指紋比對後才使用（preflight R-33）
ARG PGDG_KEY_FINGERPRINT=B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8
RUN curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc -o /tmp/pgdg.asc \
    && test "$(gpg --show-keys --with-colons /tmp/pgdg.asc | awk -F: '$1 == "fpr" { print $10; exit }')" \
        = "${PGDG_KEY_FINGERPRINT}" \
    && gpg --dearmor -o /pgdg.gpg /tmp/pgdg.asc

COPY pyproject.toml uv.lock ./

ENV UV_HTTP_TIMEOUT=600

RUN uv sync --frozen --no-install-project --no-dev

FROM python:3.12.8-slim AS prod

ENV TZ=Asia/Taipei

# 報表 PDF 的中文字型（settings.app.pdf_font 預設 /usr/share/fonts/truetype/arphic/uming.ttc）；
# 自架版升級與備份用的 pg_dump／pg_restore 16（bookworm 內建的是 15，無法備份 16 的伺服器），
# 取自 PGDG 套件庫，金鑰在 builder 階段比對過指紋
COPY --from=builder /pgdg.gpg /usr/share/keyrings/pgdg.gpg
RUN echo "deb [signed-by=/usr/share/keyrings/pgdg.gpg] https://apt.postgresql.org/pub/repos/apt bookworm-pgdg main" \
        > /etc/apt/sources.list.d/pgdg.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends fonts-arphic-uming postgresql-client-16 \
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

# 發行版本與發行日期（升級時與授權的可升級期限比對；src/version.py 從環境變數讀取，
# 不改寫原始碼）。沒有指定時是 dev，不比對期限
ARG RELEASE=dev
ARG RELEASE_DATE=
# 發行日期打錯時建置失敗（否則升級時無法比對授權的可升級期限）
RUN if [ -n "${RELEASE_DATE}" ]; then \
        python -c "import datetime, sys; datetime.date.fromisoformat(sys.argv[1])" "${RELEASE_DATE}" \
        || { echo "RELEASE_DATE 必須是 YYYY-MM-DD" >&2; exit 1; }; \
    fi
ENV ERPCRM_RELEASE=${RELEASE} \
    ERPCRM_RELEASE_DATE=${RELEASE_DATE}

ENTRYPOINT [ "/workdir/docker-entrypoint.sh" ]

CMD ["python", "main.py"]
