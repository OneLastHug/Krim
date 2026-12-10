import { build } from "vite";
import {
  copyFile,
  lstat,
  mkdir,
  mkdtemp,
  readFile,
  readdir,
  rm,
  unlink,
  writeFile,
} from "node:fs/promises";
import { dirname, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { createHash } from "node:crypto";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const cache = process.env.KRIM_AGENT_CORE_BUILD ?? resolve(root, "../.cache/agent-core/ac-m2-final");
const webRoot = resolve(root, "../src/krim_agent/web");
const fontDirectory = "assets/fonts";
const generatedFontManifest = ".vite/font-assets.json";
const packagedFontManifest = "font-manifest.json";
const generatedScriptManifest = "script-manifest.json";
const packagedScriptManifest = "script-manifest.json";
const generatedStyleManifest = "style-manifest.json";
const packagedStyleManifest = "style-manifest.json";
const scriptPathPattern = /^assets\/[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.js$/;
const stylePathPattern = /^assets\/[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.css$/;
const hashedEntryScriptPattern = /^assets\/app-[A-Za-z0-9_-]{6,64}\.js$/;
const hashedStylePattern = /^assets\/styles-[A-Za-z0-9_-]{6,64}\.css$/;
const fontPathPattern = /^assets\/fonts\/[A-Za-z0-9][A-Za-z0-9._-]*-[A-Za-z0-9_-]{6,64}\.woff2$/;
const sha256Pattern = /^[0-9a-f]{64}$/;
await mkdir(cache, { recursive: true });
const out = await mkdtemp(resolve(cache, "build-"));
let modules = [];
let bundleScriptNames = [];

async function files(path, prefix = "") {
  const found = [];
  for (const name of await readdir(path)) {
    const full = resolve(path, name);
    const info = await lstat(full);
    if (info.isSymbolicLink()) throw new Error(`构建输出不能包含符号链接：${full}`);
    if (info.isDirectory()) found.push(...await files(full, `${prefix}${name}/`));
    else if (info.isFile()) found.push(`${prefix}${name}`);
    else throw new Error(`构建输出含非普通文件：${full}`);
  }
  return found;
}

async function sourceHashes() {
  const hashes = {};
  const names = [
    ...(await files(resolve(root, "src"))).map(name => `src/${name}`),
    ...(await files(resolve(root, "scripts"))).map(name => `scripts/${name}`),
    "index.html",
    "package.json",
    "package-lock.json",
    "tsconfig.json",
    "vite.config.ts",
  ];
  for (const name of names.sort()) {
    hashes[name] = createHash("sha256").update(await readFile(resolve(root, name))).digest("hex");
  }
  return hashes;
}

function parseManagedFontManifest(text, label) {
  let value;
  try {
    value = JSON.parse(text);
  } catch (error) {
    throw new Error(`${label}不是有效JSON：${error}`);
  }
  if (!value || Array.isArray(value) || typeof value !== "object"
    || Object.keys(value).sort().join(",") !== "fonts,version"
    || value.version !== 1 || !Array.isArray(value.fonts) || value.fonts.length > 1024) {
    throw new Error(`${label}不符合字体清单schema`);
  }
  const paths = new Set();
  const foldedPaths = new Set();
  for (const item of value.fonts) {
    if (!item || Array.isArray(item) || typeof item !== "object"
      || Object.keys(item).sort().join(",") !== "path,sha256,size_bytes"
      || typeof item.path !== "string" || !fontPathPattern.test(item.path)
      || !Number.isSafeInteger(item.size_bytes) || item.size_bytes <= 0
      || typeof item.sha256 !== "string" || !sha256Pattern.test(item.sha256)) {
      throw new Error(`${label}含无效字体条目`);
    }
    const folded = item.path.toLowerCase();
    if (paths.has(item.path) || foldedPaths.has(folded)) {
      throw new Error(`${label}含重复字体路径：${item.path}`);
    }
    paths.add(item.path);
    foldedPaths.add(folded);
  }
  const canonical = `${JSON.stringify({ version: 1, fonts: value.fonts }, null, 2)}\n`;
  if (text !== canonical) throw new Error(`${label}不是构建器生成的规范字体清单`);
  return value;
}

async function existingFontManifestNames() {
  const manifestPath = resolve(webRoot, packagedFontManifest);
  let text;
  try {
    const info = await lstat(manifestPath);
    if (info.isSymbolicLink() || !info.isFile()) {
      throw new Error(`既有字体清单必须是普通文件：${manifestPath}`);
    }
    if (info.size > 1_048_576) throw new Error("既有字体清单超过允许大小");
    text = await readFile(manifestPath, "utf8");
  } catch (error) {
    if (error?.code !== "ENOENT") throw error;
  }

  const fontDir = resolve(webRoot, fontDirectory);
  const assetsDir = resolve(webRoot, "assets");
  for (const directory of [assetsDir, fontDir]) {
    try {
      const info = await lstat(directory);
      if (info.isSymbolicLink() || !info.isDirectory()) {
        throw new Error(`既有字体目录必须是普通目录：${directory}`);
      }
    } catch (error) {
      if (error?.code !== "ENOENT") throw error;
    }
  }

  if (text === undefined) {
    try {
      const entries = await readdir(fontDir, { withFileTypes: true });
      if (entries.length) {
        throw new Error("没有旧字体清单，拒绝删除或覆盖未知字体目录内容");
      }
    } catch (error) {
      if (error?.code !== "ENOENT") throw error;
    }
    return [];
  }

  const old = parseManagedFontManifest(text, "既有字体清单");
  const expected = new Set(old.fonts.map(item => item.path.split("/").at(-1)));
  try {
    for (const entry of await readdir(fontDir, { withFileTypes: true })) {
      if (entry.isSymbolicLink() || !entry.isFile() || !expected.has(entry.name)) {
        throw new Error(`字体目录含未被旧清单管理的内容，拒绝清理：${entry.name}`);
      }
    }
  } catch (error) {
    if (error?.code !== "ENOENT") throw error;
  }
  return old.fonts.map(item => item.path);
}

async function existingScriptManifestNames() {
  const manifestPath = resolve(webRoot, packagedScriptManifest);
  let text;
  try {
    const info = await lstat(manifestPath);
    if (info.isSymbolicLink() || !info.isFile() || info.size > 1_048_576) {
      throw new Error(`既有脚本清单无效：${manifestPath}`);
    }
    text = await readFile(manifestPath, "utf8");
  } catch (error) {
    if (error?.code !== "ENOENT") throw error;
  }
  const assetsDir = resolve(webRoot, "assets");
  try {
    const info = await lstat(assetsDir);
    if (info.isSymbolicLink() || !info.isDirectory()) throw new Error(`既有脚本目录无效：${assetsDir}`);
  } catch (error) {
    if (error?.code === "ENOENT") return [];
    throw error;
  }
  if (text === undefined) {
    const scripts = (await readdir(assetsDir, { withFileTypes: true })).filter(entry => entry.name.endsWith(".js"));
    if (scripts.some(entry => entry.isSymbolicLink() || !entry.isFile() || entry.name !== "app.js")) {
      throw new Error("没有旧脚本清单，拒绝清理或覆盖未知 JS 资源");
    }
    return scripts.map(entry => `assets/${entry.name}`);
  }
  let value;
  try { value = JSON.parse(text); }
  catch (error) { throw new Error(`既有脚本清单不是有效JSON：${error}`); }
  if (!value || Array.isArray(value) || typeof value !== "object"
    || Object.keys(value).sort().join(",") !== "scripts,version"
    || value.version !== 1 || !Array.isArray(value.scripts) || value.scripts.length > 256) {
    throw new Error("既有脚本清单不符合schema");
  }
  const paths = new Set();
  for (const item of value.scripts) {
    if (!item || Array.isArray(item) || typeof item !== "object"
      || Object.keys(item).sort().join(",") !== "path,sha256,size_bytes"
      || typeof item.path !== "string" || !scriptPathPattern.test(item.path)
      || !Number.isSafeInteger(item.size_bytes) || item.size_bytes <= 0
      || typeof item.sha256 !== "string" || !sha256Pattern.test(item.sha256)
      || paths.has(item.path.toLowerCase())) throw new Error("既有脚本清单含无效条目");
    paths.add(item.path.toLowerCase());
  }
  const canonical = `${JSON.stringify({ version: 1, scripts: value.scripts }, null, 2)}\n`;
  if (text !== canonical) throw new Error("既有脚本清单不是构建器生成的规范清单");
  const expected = new Set(value.scripts.map(item => item.path.split("/").at(-1)));
  for (const entry of await readdir(assetsDir, { withFileTypes: true })) {
    if (!entry.name.endsWith(".js")) continue;
    if (entry.isSymbolicLink() || !entry.isFile() || !expected.has(entry.name)) {
      throw new Error(`脚本资源目录含未被旧清单管理的内容：${entry.name}`);
    }
  }
  return value.scripts.map(item => item.path);
}

async function existingStyleManifestNames() {
  const manifestPath = resolve(webRoot, packagedStyleManifest);
  let text;
  try {
    const info = await lstat(manifestPath);
    if (info.isSymbolicLink() || !info.isFile() || info.size > 1_048_576) {
      throw new Error(`既有样式清单无效：${manifestPath}`);
    }
    text = await readFile(manifestPath, "utf8");
  } catch (error) {
    if (error?.code !== "ENOENT") throw error;
  }
  const assetsDir = resolve(webRoot, "assets");
  try {
    const info = await lstat(assetsDir);
    if (info.isSymbolicLink() || !info.isDirectory()) throw new Error(`既有样式目录无效：${assetsDir}`);
  } catch (error) {
    if (error?.code === "ENOENT") return [];
    throw error;
  }
  if (text === undefined) {
    const styles = (await readdir(assetsDir, { withFileTypes: true })).filter(entry => entry.name.endsWith(".css"));
    if (styles.some(entry => entry.isSymbolicLink() || !entry.isFile() || entry.name !== "styles.css")) {
      throw new Error("没有旧样式清单，拒绝清理或覆盖未知 CSS 资源");
    }
    return styles.map(entry => `assets/${entry.name}`);
  }
  let value;
  try { value = JSON.parse(text); }
  catch (error) { throw new Error(`既有样式清单不是有效JSON：${error}`); }
  if (!value || Array.isArray(value) || typeof value !== "object"
    || Object.keys(value).sort().join(",") !== "styles,version"
    || value.version !== 1 || !Array.isArray(value.styles) || value.styles.length > 16) {
    throw new Error("既有样式清单不符合schema");
  }
  const paths = new Set();
  for (const item of value.styles) {
    if (!item || Array.isArray(item) || typeof item !== "object"
      || Object.keys(item).sort().join(",") !== "path,sha256,size_bytes"
      || typeof item.path !== "string" || !stylePathPattern.test(item.path)
      || !Number.isSafeInteger(item.size_bytes) || item.size_bytes <= 0
      || typeof item.sha256 !== "string" || !sha256Pattern.test(item.sha256)
      || paths.has(item.path.toLowerCase())) throw new Error("既有样式清单含无效条目");
    paths.add(item.path.toLowerCase());
  }
  const canonical = `${JSON.stringify({ version: 1, styles: value.styles }, null, 2)}\n`;
  if (text !== canonical) throw new Error("既有样式清单不是构建器生成的规范清单");
  const expected = new Set(value.styles.map(item => item.path.split("/").at(-1)));
  for (const entry of await readdir(assetsDir, { withFileTypes: true })) {
    if (!entry.name.endsWith(".css")) continue;
    if (entry.isSymbolicLink() || !entry.isFile() || !expected.has(entry.name)) {
      throw new Error(`样式资源目录含未被旧清单管理的内容：${entry.name}`);
    }
  }
  return value.styles.map(item => item.path);
}

const sourceSnapshot = await sourceHashes();
await build({
  configFile: resolve(root, "vite.config.ts"),
  root,
  build: { outDir: out, emptyOutDir: true },
  plugins: [{
    name: "agent-ui-provenance",
    writeBundle(_options, bundle) {
      const chunks = Object.values(bundle).filter(item => item.type === "chunk");
      bundleScriptNames = [...new Set(chunks.map(item => item.fileName))].sort();
      modules = [...new Set(chunks.flatMap(item => Object.keys(item.modules)))];
    },
  }],
});

const outputFilesBeforeFontManifest = await files(out);
const fontFiles = outputFilesBeforeFontManifest
  .filter(name => name.startsWith(`${fontDirectory}/`))
  .sort();
const fonts = [];
for (const name of fontFiles) {
  if (!fontPathPattern.test(name)) throw new Error(`字体构建路径不符合约定：${name}`);
  const bytes = await readFile(resolve(out, name));
  if (bytes.subarray(0, 4).toString("ascii") !== "wOF2") {
    throw new Error(`字体构建产物不是WOFF2：${name}`);
  }
  fonts.push({
    path: name,
    size_bytes: bytes.length,
    sha256: createHash("sha256").update(bytes).digest("hex"),
  });
}
const fontManifest = { version: 1, fonts };
const outputFiles = await files(out);
const scriptFiles = [...new Set(bundleScriptNames)].sort();
const entryScripts = scriptFiles.filter(name => hashedEntryScriptPattern.test(name));
if (entryScripts.length !== 1 || scriptFiles.some(name => !scriptPathPattern.test(name))) {
  throw new Error("构建 bundle 含未允许的 JavaScript 路径");
}
const entryScript = entryScripts[0];
for (const name of outputFiles.filter(value => value.endsWith(".js"))) {
  if (!scriptFiles.includes(name)) throw new Error(`输出目录含非 bundle 确认的 JS 文件：${name}`);
}
const scripts = [];
for (const name of scriptFiles) {
  const bytes = await readFile(resolve(out, name));
  scripts.push({ path: name, size_bytes: bytes.length, sha256: createHash("sha256").update(bytes).digest("hex") });
}
const scriptManifest = { version: 1, scripts };
const styleFiles = outputFiles.filter(value => value.endsWith(".css")).sort();
if (styleFiles.length !== 1 || !hashedStylePattern.test(styleFiles[0])) {
  throw new Error(`构建输出样式路径不符合约定：${JSON.stringify(styleFiles)}`);
}
const entryStyle = styleFiles[0];
const styles = [];
for (const name of styleFiles) {
  const bytes = await readFile(resolve(out, name));
  styles.push({ path: name, size_bytes: bytes.length, sha256: createHash("sha256").update(bytes).digest("hex") });
}
const styleManifest = { version: 1, styles };
await mkdir(resolve(out, ".vite"), { recursive: true });
await writeFile(resolve(out, generatedFontManifest), `${JSON.stringify(fontManifest, null, 2)}\n`);
await writeFile(resolve(out, generatedScriptManifest), `${JSON.stringify(scriptManifest, null, 2)}\n`);
await writeFile(resolve(out, generatedStyleManifest), `${JSON.stringify(styleManifest, null, 2)}\n`);

const actual = (await files(out)).sort();
const product = ["index.html"];
const buildManifests = [
  ".vite/manifest.json",
  ".vite/licenses.json",
  generatedFontManifest,
  generatedScriptManifest,
  generatedStyleManifest,
];
const allowed = [...product, ...scriptFiles, ...styleFiles, ...buildManifests, ...fontFiles].sort();
if (JSON.stringify(actual) !== JSON.stringify(allowed)) {
  throw new Error("构建资源集合不符：" + JSON.stringify({ actual, allowed }));
}
const index = await readFile(resolve(out, "index.html"), "utf8");
if (!index.includes(`/ui/${entryScript}`) || !index.includes(`/ui/${entryStyle}`)
  || /https?:\/\//.test(index)) {
  throw new Error("入口资源引用不符");
}
if (JSON.stringify(sourceSnapshot) !== JSON.stringify(await sourceHashes())) {
  throw new Error("构建期间前端源码发生变化；生成物未复制，请重新构建");
}

const licenses = JSON.parse(await readFile(resolve(out, ".vite/licenses.json"), "utf8"));
for (const name of ["tw-animate-css", "tailwindcss"]) {
  const meta = JSON.parse(await readFile(resolve(root, "node_modules", name, "package.json"), "utf8"));
  licenses.push({
    name,
    version: meta.version,
    identifier: meta.license,
    text: await readFile(resolve(root, "node_modules", name, "LICENSE"), "utf8"),
  });
}
for (const name of [
  "@fontsource-variable/geist",
  "@fontsource-variable/geist-mono",
  "@fontsource-variable/noto-sans-sc",
]) {
  const packageRoot = resolve(root, "node_modules", name);
  const meta = JSON.parse(await readFile(resolve(packageRoot, "package.json"), "utf8"));
  if (meta.license !== "OFL-1.1") throw new Error(`字体包许可不是OFL-1.1：${name}`);
  const text = await readFile(resolve(packageRoot, "LICENSE"), "utf8");
  if (!text.includes("SIL OPEN FONT LICENSE Version 1.1")) {
    throw new Error(`字体包缺少原始OFL-1.1许可文本：${name}`);
  }
  licenses.push({ name, version: meta.version, identifier: meta.license, text });
}
const marker = "\n\nBundled dependencies\n\n";
const sourceNotice = await readFile(resolve(root, "THIRD-PARTY-NOTICES.txt"), "utf8");
const sourcePrefix = sourceNotice.split(marker)[0];
if (!sourcePrefix.includes("shadcn/ui") || !sourcePrefix.includes("MIT License")
  || !sourceNotice.includes(marker)) {
  throw new Error("缺少受审阅的 shadcn 许可前缀");
}
const notices = sourcePrefix + marker + licenses.map(item =>
  `${item.name}@${item.version}\nLicense: ${item.identifier}\n${item.text}\n`,
).join("\n--------------------\n\n");
if (licenses.some(item => !item.identifier || !item.text)) {
  throw new Error("依赖许可缺失，须核实：" + JSON.stringify(
    licenses.filter(item => !item.identifier || !item.text)));
}

const oldFontPaths = await existingFontManifestNames();
const oldScriptPaths = await existingScriptManifestNames();
const oldStylePaths = await existingStyleManifestNames();
await writeFile(resolve(root, "THIRD-PARTY-NOTICES.txt"), notices);
await mkdir(webRoot, { recursive: true });
for (const name of product) {
  await copyFile(resolve(out, name), resolve(webRoot, name));
}
for (const oldPath of oldScriptPaths) {
  if (scriptFiles.includes(oldPath)) continue;
  try {
    await unlink(resolve(webRoot, oldPath));
  } catch (error) {
    if (error?.code !== "ENOENT") throw error;
  }
}
for (const name of scriptFiles) {
  const destination = resolve(webRoot, name);
  await mkdir(dirname(destination), { recursive: true });
  await copyFile(resolve(out, name), destination);
}
await writeFile(resolve(webRoot, packagedScriptManifest), `${JSON.stringify(scriptManifest, null, 2)}\n`);
for (const oldPath of oldStylePaths) {
  if (styleFiles.includes(oldPath)) continue;
  try {
    await unlink(resolve(webRoot, oldPath));
  } catch (error) {
    if (error?.code !== "ENOENT") throw error;
  }
}
for (const name of styleFiles) {
  const destination = resolve(webRoot, name);
  await mkdir(dirname(destination), { recursive: true });
  await copyFile(resolve(out, name), destination);
}
await writeFile(resolve(webRoot, packagedStyleManifest), `${JSON.stringify(styleManifest, null, 2)}\n`);
for (const oldPath of oldFontPaths) {
  try {
    await unlink(resolve(webRoot, oldPath));
  } catch (error) {
    if (error?.code !== "ENOENT") throw error;
  }
}
for (const name of fontFiles) {
  const destination = resolve(webRoot, name);
  await mkdir(dirname(destination), { recursive: true });
  await copyFile(resolve(out, name), destination);
}
await writeFile(
  resolve(webRoot, packagedFontManifest),
  `${JSON.stringify(fontManifest, null, 2)}\n`,
);
await copyFile(resolve(root, "THIRD-PARTY-NOTICES.txt"), resolve(webRoot, "THIRD-PARTY-NOTICES.txt"));

const hashes = {};
for (const name of [...product, ...scriptFiles, ...styleFiles, ...fontFiles]) {
  hashes[name] = createHash("sha256").update(await readFile(resolve(out, name))).digest("hex");
}
await writeFile(resolve(out, ".vite/source-modules.json"), JSON.stringify(modules, null, 2));
await writeFile(resolve(out, ".vite/proof.json"), JSON.stringify({
  out,
  modules,
  source_hashes: sourceSnapshot,
  licenses: licenses.map(item => ({ name: item.name, version: item.version, license: item.identifier })),
  font_assets: fonts,
  script_assets: scripts,
  style_assets: styles,
  hashes,
  imports: modules.filter(id => relative(root, id).startsWith("src/")),
}, null, 2));
try {
  const entries = (await readdir(cache, { withFileTypes: true }))
    .filter(entry => entry.isDirectory() && entry.name.startsWith("build-"));
  const dated = await Promise.all(
    entries.map(async entry => {
      const full = resolve(cache, entry.name);
      const info = await lstat(full);
      return { full, mtimeMs: info.mtimeMs };
    }),
  );
  dated.sort((a, b) => b.mtimeMs - a.mtimeMs);
  for (const stale of dated.slice(2)) {
    if (stale.full !== out) {
      await rm(stale.full, { recursive: true, force: true });
    }
  }
} catch {
  // Best-effort cache cleanup; build artifacts are already published.
}
console.log(JSON.stringify({
  out,
  products: [
    ...product,
    ...scriptFiles,
    ...styleFiles,
    ...fontFiles,
    packagedFontManifest,
    packagedScriptManifest,
    packagedStyleManifest,
    "THIRD-PARTY-NOTICES.txt",
  ],
  font_assets: fonts.length,
  script_assets: scripts.length,
  style_assets: styles.length,
  modules: modules.length,
}));
