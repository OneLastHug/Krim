import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { fileURLToPath } from "node:url";
import { realpathSync } from "node:fs";

const frontend = fileURLToPath(new URL("../", import.meta.url));
const dependencies = realpathSync(fileURLToPath(new URL("../node_modules/", import.meta.url)));
export default defineConfig({
  root: frontend, publicDir: false,
  plugins: [react(), tailwindcss()],
  resolve: { alias: { "@": fileURLToPath(new URL("../src", import.meta.url)) } },
  cacheDir: "../.cache/r4-subagent-preview/vite",
  server: { host: "127.0.0.1", port: 5214, strictPort: true, fs: { allow: [frontend, dependencies] } },
});
