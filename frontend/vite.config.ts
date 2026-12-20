import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { fileURLToPath, URL } from "node:url";

const apiOrigin = process.env.KRIM_AGENT_API_ORIGIN ?? "http://127.0.0.1:8765";
const apiProxy = {
  target: apiOrigin,
  changeOrigin: true,
  headers: { origin: apiOrigin },
};

export default defineConfig({
  base: "/ui/",
  publicDir: false,
  plugins: [react(), tailwindcss()],
  resolve: { alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) } },
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    proxy: Object.fromEntries(["/v2", "/v1", "/api", "/healthz"].map(path => [path, apiProxy])),
  },
  cacheDir: process.env.KRIM_AGENT_CORE_VITE_CACHE ?? "../.cache/agent-core/ac-m2-final/vite",
  build: {
    outDir: process.env.KRIM_AGENT_CORE_BUILD ?? "../.cache/agent-core/ac-m2-final/build",
    assetsInlineLimit: 0,
    cssCodeSplit: false,
    sourcemap: false,
    manifest: true,
    license: { fileName: ".vite/licenses.json" },
    rolldownOptions: {
      output: {
        entryFileNames: "assets/app-[hash].js",
        chunkFileNames: "assets/[name]-[hash].js",
        assetFileNames: asset => asset.names.some(name => name.endsWith(".woff2"))
          ? "assets/fonts/[name]-[hash].woff2"
          : asset.names.some(name => name.endsWith(".css"))
            ? "assets/styles-[hash].css"
            : "assets/[name][extname]",
      },
    },
  },
});
