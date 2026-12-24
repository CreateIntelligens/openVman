# syntax=docker/dockerfile:1.7

# 產出的 JS 與 CPU 架構無關，在原生架構建一次就好；arm64 用 QEMU 模擬時慢 10 倍以上。
FROM --platform=$BUILDPLATFORM node:26.12.1-alpine AS builder

WORKDIR /app
COPY frontend/app/package.json frontend/app/pnpm-lock.yaml ./
RUN --mount=type=cache,target=/root/.local/share/pnpm/store \
    npm install -g corepack@latest \
    && corepack enable \
    && corepack prepare pnpm@9.15.4 --activate \
    && pnpm install --frozen-lockfile

# 在 builder 裡直接 build。@shared 與 @contracts 是 ../ 相對路徑的 alias，所以
# 要放在 /app 的同層，跟 dev server 的佈局一致。
COPY contracts /contracts
COPY frontend/shared /shared
COPY frontend/app/ ./
RUN corepack pnpm build

# 正式環境只送靜態檔。之前這一層跑的是 pnpm dev——每個使用者打開頁面都在讓
# Vite 現場轉譯 TypeScript，還掛著 HMR client 與 esbuild 常駐程序。開發時的
# 熱重載由 docker-compose.dev.yml 覆寫 command 提供，不在正式 image 裡。
FROM nginx:1.31.9-alpine AS runner

ENV TZ=Asia/Taipei
RUN apk add --no-cache tzdata

COPY frontend/app/nginx/default.conf /etc/nginx/conf.d/default.conf
COPY --from=builder /app/dist /usr/share/nginx/html
# 嵌入 SDK 冷啟動要抓的 runtime（wasm 約 5 MB）與前台的 JS、CSS 先壓好，nginx 用 gzip_static 直接送，
# 不必每個請求現場壓縮；-k 保留原檔給不收 gzip 的用戶端，壓縮檔沿用原檔的修改時間。
RUN gzip -9 -k /usr/share/nginx/html/wasm/OpenVmanAvatarRuntime.wasm \
    /usr/share/nginx/html/js/OpenVmanAvatarRuntime.js \
    /usr/share/nginx/html/avatar-engine/three/three.js \
    && find /usr/share/nginx/html/assets -type f \( -name '*.js' -o -name '*.css' \) -exec gzip -9 -k {} +

EXPOSE 80
