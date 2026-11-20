FROM node:22-alpine AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
RUN npm run build

FROM nginx:1.27-alpine
COPY nginx.conf /etc/nginx/conf.d/default.conf
# 可信任的前一層代理（TRUSTED_PROXIES）：容器啟動時重新產生；建置時先產生預設（不信任任何一層），
# 不經過映像的啟動腳本時 nginx 也能啟動
COPY --chmod=755 trusted-proxies.sh /docker-entrypoint.d/15-trusted-proxies.sh
RUN TRUSTED_PROXIES= /docker-entrypoint.d/15-trusted-proxies.sh
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 80
