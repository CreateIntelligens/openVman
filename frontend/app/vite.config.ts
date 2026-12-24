import { resolve } from "node:path";

import vue from "@vitejs/plugin-vue";
import { defineConfig } from "vite";
import checker from "vite-plugin-checker";

const rootDir = import.meta.dirname;

export default defineConfig({
  plugins: [
    vue(),
    // pnpm build 已先執行 vue-tsc --noEmit，開發時才需要外掛即時檢查。
    checker({ vueTsc: true, enableBuild: false }),
  ],
  resolve: {
    alias: {
      "@contracts": resolve(rootDir, "../../contracts"),
      "@shared": resolve(rootDir, "../shared"),
      "@ricky0123/vad-web": resolve(rootDir, "node_modules/@ricky0123/vad-web"),
    },
  },
  server: {
    fs: {
      allow: ["..", "../../contracts"],
    },
    host: true,
    port: 80,
    strictPort: true,
    allowedHosts: true,
    // HMR 固定使用 wss 以避免 HTTPS 頁面的 mixed content。不設
    // clientPort，讓 Vite 從瀏覽器實際載入的 origin 推導 443 或 8787。
    ws: {
      protocol: "wss",
      path: "/@vite/hmr",
    },
    proxy: {
      "/ws": {
        target: "http://localhost:8200",
        ws: true,
      },
      "/api": {
        target: "http://localhost:8200",
      },
      "/v1": {
        target: "http://localhost:8200",
      },
      "/tts": {
        target: "http://localhost:8200",
      },
    },
  },
  build: {
    // 保留 Vite 6 的瀏覽器支援下限。
    target: ["es2020", "edge88", "firefox78", "chrome87", "safari14"],
    outDir: "dist",
    assetsInlineLimit: 0, // Don't inline WASM or large assets
    rolldownOptions: {
      input: resolve(rootDir, "index.html"),
    },
  },
});
