// Monta una vista de la SPA en node con un DOM minimo y un fetch simulado (sin jsdom ni red).
// uso: node render_mount.mjs <vista.js> <respuesta.json> [export]   -> imprime JSON {text, tags}
// (export: funcion de montaje, `mount` por defecto; el modulo puede estar en app/views/ o en app/)
// Reusa el DOM minimo de render_view.mjs: lo define antes de importar la vista.
import { cpSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, dirname, join } from "node:path";
import { pathToFileURL } from "node:url";

const created = [];
class Node {
  constructor() { this.childNodes = []; this.parentNode = null; }
  append(...cs) { for (const c of cs) { if (c === null || c === undefined || c === false) continue; const n = c instanceof Node ? c : new Text(String(c)); n.parentNode = this; this.childNodes.push(n); } }
  replaceChildren(...cs) { this.childNodes = []; this.append(...cs); }
  get textContent() { return this.childNodes.map((c) => c.textContent).join(""); }
  set textContent(v) { this.childNodes = [new Text(String(v))]; }
}
class Text extends Node { constructor(t) { super(); this.data = t; } get textContent() { return this.data; } }
class Element extends Node {
  constructor(tag) { super(); this.tagName = tag.toUpperCase(); this.attributes = {}; this.style = {}; this.dataset = {}; this.className = ""; created.push(tag); }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k] ?? null; }
  removeAttribute(k) { delete this.attributes[k]; }
  addEventListener() {}
  closest() { return null; }
  get classList() { const self = this; return { add: (c) => { self.className += " " + c; }, remove() {}, toggle() { return false }, contains: (c) => self.className.split(" ").includes(c) }; }
}
globalThis.Node = Node;
globalThis.document = {
  createElement: (t) => new Element(t), createElementNS: (_ns, t) => new Element(t), createTextNode: (t) => new Text(t),
  documentElement: new Element("html"), hidden: false, querySelector: () => null, querySelectorAll: () => [],
};
globalThis.window = { matchMedia: () => ({ matches: false, addEventListener() {} }), addEventListener() {}, LightweightCharts: null };
globalThis.getComputedStyle = () => ({ getPropertyValue: () => "#888" });
globalThis.location = { href: "http://panel/", protocol: "http:", hash: "", origin: "http://panel" };
globalThis.requestAnimationFrame = (f) => f();

const [view, dataPath, exportName = "mount"] = process.argv.slice(2);
const body = readFileSync(dataPath, "utf8");
globalThis.fetch = async () => ({ ok: true, status: 200, json: async () => JSON.parse(body), text: async () => body,
  headers: { get: () => "application/json" } });
// copia de app/ con "type": "module": node < 22 no detecta ES modules en archivos .js
const inViews = basename(dirname(view)) === "views";
const app = inViews ? dirname(dirname(view)) : dirname(view);
const tmp = mkdtempSync(join(tmpdir(), "hs-view-"));
cpSync(app, tmp, { recursive: true });
writeFileSync(join(tmp, "package.json"), '{"type": "module"}');
const mod = await import(pathToFileURL(inViews ? join(tmp, "views", basename(view)) : join(tmp, basename(view))).href);
const root = new Element("div");
await mod[exportName](root, { signal: null, every() {}, params: {}, route: { query: new URLSearchParams() },
  href: (name, parts = []) => "#/" + [name, ...parts].join("/") });
console.log(JSON.stringify({ text: root.textContent, tags: [...new Set(created)] }));
