import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// In development the UI runs on :5173 and the API on :8000, so API calls are
// proxied rather than sent cross-origin. That keeps the browser's credential
// handling identical in dev and production, where FastAPI serves both from one
// origin -- a difference there is a classic source of "works locally" bugs.
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      "/api": { target: "http://127.0.0.1:8000", changeOrigin: true },
      "/mcp": { target: "http://127.0.0.1:8000", changeOrigin: true },
    },
  },
  build: {
    outDir: "dist",
    sourcemap: false,
  },
});
