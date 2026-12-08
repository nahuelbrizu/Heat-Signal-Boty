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
Element.prototype.addEventListener = function (t, f) { (this._h ||= {})[t] = f; };
// tabs_check.mjs: prueba de core.js tabs() / tabsFrom() con el DOM minimo de render_mount.mjs
const core = await import(process.argv[2]);
const { el, tabs, tabsFrom } = core;
const out = {};
const t = tabs("prueba", [
  { id: "a", label: "Uno", nodes: [el("p", {}, "contenido A")] },
  { id: "vacia", label: "Vacía", nodes: [null] },
  { id: "b", label: "Dos", badge: 3, nodes: [el("p", {}, "contenido B")] },
]);
const [bar, ...panels] = t.childNodes;
const btns = bar.childNodes;
out.labels = btns.map((b) => b.textContent);
out.first = panels.map((p) => "hidden" in p.attributes);
btns[1]._h.click();
out.afterClick = panels.map((p) => "hidden" in p.attributes);
out.selected = btns.map((b) => b.attributes["aria-selected"]);
const again = tabs("prueba", [{ id: "a", label: "Uno", nodes: [el("p")] }, { id: "b", label: "Dos", nodes: [el("p")] }]);
out.remembered = again.childNodes.slice(1).map((p) => "hidden" in p.attributes);
const forced = tabs("prueba", [{ id: "a", label: "Uno", nodes: [el("p")] }, { id: "b", label: "Dos", nodes: [el("p")] }], { initial: "a", force: true });
out.forced = forced.childNodes.slice(1).map((p) => "hidden" in p.attributes);
const parts = tabsFrom("g", [el("h1", {}, "cabeza"), "§x", el("p", {}, "x1"), "§top", el("p", {}, "arriba"), "§y", el("p", {}, "y1"), "§x", el("p", {}, "x2")], [["x", "Equis"], ["y", "Ye"]]);
out.grouped = parts.map((n) => n.textContent);
out.none = tabs("nada", [{ id: "a", label: "A", nodes: [] }]);
console.log(JSON.stringify(out));
