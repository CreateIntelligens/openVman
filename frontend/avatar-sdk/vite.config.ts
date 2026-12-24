import { resolve } from "node:path";

import { defineConfig, type Plugin } from "vite";

/**
 * Browsers read a plain <script> in the host page's own encoding unless told otherwise. On a Big5 page, or one
 * that declares none, the Chinese in this bundle turned into broken code and nothing loaded. Escapes always read the same.
 */
const asciiOnly = (): Plugin => ({
  name: "ascii-only",
  enforce: "post",
  generateBundle(_options, bundle) {
    for (const file of Object.values(bundle)) {
      if (file.type !== "chunk") continue;
      file.code = file.code.replace(/[^\x00-\x7f]/g, (unit) => `\\u${unit.charCodeAt(0).toString(16).padStart(4, "0")}`);
    }
  },
});

export default defineConfig({
  plugins: [asciiOnly()],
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
