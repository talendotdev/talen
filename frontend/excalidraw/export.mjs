// Server-side drawing export: reads {"elements": [...], "dark"?, "background"?} as JSON on stdin and
// writes Excalidraw's own exportToSvg() output (fonts embedded) to stdout. Bundled by build.mjs into
// dist/export.mjs and run as a subprocess by chat/drawing_export.py. See docs/agent-api.md, "Drawing export".
//
// Excalidraw's export needs a browser: jsdom supplies the DOM, and the few things jsdom lacks
// (a canvas 2D context, FontFace, fetch of file: URLs) are stubbed below. Export doesn't measure text
// (it uses the sizes stored on the elements), so the canvas stub never has to be accurate.
import { JSDOM } from "jsdom";
import { readFile } from "node:fs/promises";

const dom = new JSDOM("<!doctype html><html><body></body></html>", { pretendToBeVisual: true });
for (const name of ["window", "document", "navigator", "HTMLElement", "Element", "Node", "SVGElement", "DOMParser", "XMLSerializer", "Image", "getComputedStyle", "Event", "CustomEvent", "HTMLCanvasElement", "MutationObserver"]) {
  Object.defineProperty(globalThis, name, { value: dom.window[name], configurable: true, writable: true });
}
globalThis.devicePixelRatio = 1;

const context = new Proxy({ font: "20px sans-serif" }, {
  get(target, key) {
    if (key in target) return target[key];
    if (key === "measureText") {
      return (text) => {
        const size = Number(/(\d+(?:\.\d+)?)px/.exec(target.font)?.[1] ?? 20);
        return { width: String(text).length * size * 0.55, actualBoundingBoxAscent: size * 0.8, actualBoundingBoxDescent: size * 0.2, fontBoundingBoxAscent: size * 0.9, fontBoundingBoxDescent: size * 0.25 };
      };
    }
    return () => {};
  },
  set(target, key, value) {
    target[key] = value;
    return true;
  },
  has: () => true,
});
dom.window.HTMLCanvasElement.prototype.getContext = () => context;

// Excalidraw registers its fonts as FontFace objects and later reads their unicodeRange to subset them.
globalThis.FontFace = class {
  constructor(family, source, descriptors) {
    Object.assign(this, { family, source, status: "unloaded" }, descriptors);
    this.unicodeRange ??= "U+0-10FFFF";
  }
  async load() {
    this.status = "loaded";
    return this;
  }
};
if (!dom.window.document.fonts) {
  Object.defineProperty(dom.window.document, "fonts", {
    value: { add() {}, delete() {}, has: () => false, check: () => true, load: async () => [], ready: Promise.resolve(), forEach() {} },
  });
}

// The fonts Excalidraw's own build ships are next to this bundle's node_modules. Embedding them
// needs fetch() to read file: URLs, which Node's doesn't.
const assets = new URL("../node_modules/@excalidraw/excalidraw/dist/prod/", import.meta.url).href;
globalThis.EXCALIDRAW_ASSET_PATH = assets;
dom.window.EXCALIDRAW_ASSET_PATH = assets;
const realFetch = globalThis.fetch;
globalThis.fetch = async (url, init) => {
  if (String(url).startsWith("file:")) return new Response(await readFile(new URL(String(url))), { status: 200 });
  return realFetch(url, init);
};

const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const { elements = [], dark = false, background = "#ffffff" } = JSON.parse(Buffer.concat(chunks).toString("utf8") || "{}");

// Excalidraw's restore doesn't default a text element's font or size without measuring it, and an
// agent's minimal text element has neither. Fill them in, with a rough size from the text.
function withTextDefaults(element) {
  if (element.type !== "text") return element;
  const text = String(element.text ?? "");
  const fontSize = element.fontSize ?? 20;
  const lines = text.split("\n");
  return {
    ...element,
    text,
    originalText: element.originalText ?? text,
    fontSize,
    fontFamily: element.fontFamily ?? 5, // Excalifont, the hand-drawn default.
    lineHeight: element.lineHeight ?? 1.25,
    width: element.width ?? Math.max(...lines.map((l) => l.length)) * fontSize * 0.6,
    height: element.height ?? lines.length * fontSize * 1.25,
  };
}

const { exportToSvg, restoreElements } = await import("@excalidraw/excalidraw");
const svg = await exportToSvg({
  // Agents send minimal elements; restoreElements fills in the defaults Excalidraw expects (without measuring text).
  elements: restoreElements(elements.map(withTextDefaults), null, { refreshDimensions: false }).filter((e) => !e.isDeleted),
  appState: { exportBackground: true, viewBackgroundColor: background, exportWithDarkMode: dark },
  files: null,
});
process.stdout.write(svg.outerHTML, () => process.exit(0));
