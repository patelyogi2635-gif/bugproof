import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

const apiTarget = process.env.BUGPROOF_API_URL ?? "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [react()],
  cacheDir: "node_modules/.vite",
  build: { outDir: "dist", sourcemap: false },
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      "/api": {
        target: apiTarget,
        changeOrigin: false,
        rewrite: (path) => path.replace(/^\/api/, ""),
      },
    },
  },
  test: {
    environment: "jsdom",
    include: ["src/**/*.test.{ts,tsx}"],
    restoreMocks: true,
  },
});
