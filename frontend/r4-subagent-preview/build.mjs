import { build } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { fileURLToPath } from "node:url";
import { mkdir, readFile, writeFile, copyFile } from "node:fs/promises";

const root = fileURLToPath(new URL("./", import.meta.url));
const out = fileURLToPath(new URL("../../docs/architecture/agent-collaboration/remaining-work/revision-1/R4/static/", import.meta.url));
await build({
  configFile: false, root, base: "./", publicDir: false,
  plugins: [react(), tailwindcss()],
  resolve: { alias: { "@": fileURLToPath(new URL("../src", import.meta.url)) } },
  build: { outDir: out, emptyOutDir: false, sourcemap: false, assetsInlineLimit: 8192,
    rolldownOptions: { input: fileURLToPath(new URL("./index.html", import.meta.url)) } },
});
await mkdir(out, { recursive: true });
await mkdir(out + "/licenses", { recursive: true });
for (const font of ["geist", "geist-mono", "noto-sans-sc"]) {
  const license = await readFile(new URL(`../node_modules/@fontsource-variable/${font}/LICENSE`, import.meta.url));
  await writeFile(out + `/licenses/${font}-OFL.txt`, license);
}
await copyFile(new URL("./checks.js", import.meta.url), out + "/checks.js");
await writeFile(out + "/serve.cjs", `const http=require('node:http'),fs=require('node:fs'),path=require('node:path');
const root=__dirname;const types={'.html':'text/html; charset=utf-8','.js':'text/javascript; charset=utf-8','.css':'text/css; charset=utf-8','.woff2':'font/woff2'};
http.createServer((req,res)=>{const name=decodeURIComponent(new URL(req.url,'http://local').pathname);const file=path.resolve(root,'.'+(name==='/'?'/index.html':name));if(!file.startsWith(root+path.sep)){res.writeHead(403);return res.end();}fs.readFile(file,(err,data)=>{if(err){res.writeHead(404);return res.end();}res.writeHead(200,{'Content-Type':types[path.extname(file)]||'application/octet-stream','Cache-Control':'no-store'});res.end(data);});}).listen(Number(process.argv[2]||5215),'127.0.0.1');\n`);
