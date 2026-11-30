import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import path from "node:path";

// Built into ../web/v4 and served by FastAPI at "/" (assets under /static/v4/).
export default defineConfig({
  plugins: [react()],
  resolve: { alias: { "@": path.resolve(import.meta.dirname, "src") } },
  base: "/static/v4/",
  build: { outDir: path.resolve(import.meta.dirname, "../web/v4"), emptyOutDir: true, chunkSizeWarningLimit: 900 },
  server: { proxy: { "/api": "http://127.0.0.1:8765", "/health": "http://127.0.0.1:8765" } },
});
