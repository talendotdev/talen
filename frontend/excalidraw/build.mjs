// Bundle Excalidraw and React into ../../theme/static/vendor/excalidraw/, with its CSS and fonts.
// Run with `npm ci && npm run build` here (the T3 Setup script does). The output is gitignored.
import { build } from "esbuild";
import { cpSync, rmSync } from "node:fs";

const out = new URL("../../theme/static/vendor/excalidraw/", import.meta.url).pathname;
const dist = new URL("node_modules/@excalidraw/excalidraw/dist/prod/", import.meta.url).pathname;

rmSync(out, { recursive: true, force: true });
await build({
  entryPoints: { excalidraw: "entry.js" },
  bundle: true,
  minify: true,
  format: "esm",
  splitting: true,
  outdir: out,
  define: { "process.env.NODE_ENV": '"production"' },
  logLevel: "warning",
});
cpSync(`${dist}index.css`, `${out}excalidraw.css`);
// Excalidraw loads fonts from window.EXCALIDRAW_ASSET_PATH + "fonts/" when it needs them.
cpSync(`${dist}fonts`, `${out}fonts`, { recursive: true });

// The server-side exporter (export.mjs): Excalidraw's exportToSvg under jsdom, run by chat/drawing_export.py.
await build({
  entryPoints: { export: "export.mjs" },
  bundle: true,
  minify: true,
  format: "esm",
  platform: "node",
  outdir: new URL("dist/", import.meta.url).pathname,
  define: { "process.env.NODE_ENV": '"production"' },
  outExtension: { ".js": ".mjs" },
  loader: { ".css": "empty" },
  external: ["jsdom"],
  logLevel: "warning",
});
console.log(`Built Excalidraw into ${out}, and the exporter into dist/export.mjs`);
