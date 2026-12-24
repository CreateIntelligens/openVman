import { resolve } from "node:path";

import { defineConfig } from "vite";

export default defineConfig({
  build: {
    // 保留 Vite 6 的瀏覽器支援下限。
    target: ["es2020", "edge88", "firefox78", "chrome87", "safari14"],
    lib: {
      entry: resolve(import.meta.dirname, "src/main.ts"),
      formats: ["iife"],
      name: "OpenVmanAvatarBundle",
      fileName: () => "openvman-avatar-sdk.js",
    },
    outDir: "dist",
    emptyOutDir: true,
  },
});
