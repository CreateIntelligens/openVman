import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import path from "path";

export default defineConfig({
  base: "/admin/",
  build: {
    // 保留 Vite 6 的瀏覽器支援下限。
    target: ["es2020", "edge88", "firefox78", "chrome87", "safari14"],
  },
  plugins: [react()],
  resolve: {
    alias: {
      "@contracts": path.resolve(import.meta.dirname, "../../contracts"),
      "@shared": path.resolve(import.meta.dirname, "../shared"),
      "@ricky0123/vad-web": path.resolve(import.meta.dirname, "node_modules/@ricky0123/vad-web"),
    },
  },
  test: {
    environment: "jsdom",
    globals: true,
    include: [
      "src/**/*.{test,spec}.{ts,tsx}",
      "../shared/**/*.{test,spec}.{ts,tsx}",
      "nginx/**/*.test.mjs",
    ],
  },
  server: {
    fs: {
      allow: ["..", "../../contracts"],
    },
    host: "0.0.0.0",
    port: 5173,
    allowedHosts: true,
    // HMR 固定使用 wss 以避免 HTTPS 頁面的 mixed content。不設
    // clientPort，讓 Vite 從瀏覽器實際載入的 origin 推導 443 或 8787。
    // nginx 的 /admin/ location 會將 WebSocket upgrade 代理到 Vite。
    ws: {
      protocol: "wss",
    },
  },
});
