// Notas y etiquetas (etapa 5) de una hipótesis o un ciclo: solo anotan, no cambian el resultado (se resuelve contra el
// precio real). Append-only: cada nota queda; las etiquetas vigentes son las de la última. /api/notes.
import { el, clear, api, apiPost, errorBox, card, chip, when, loading } from "./core.js";

const val = (c) => String(c.value ?? c.getAttribute("value") ?? "");

export function notesCard(ctx, kind, target) {
  const box = el("div", {}, loading());
  async function load() {
    let d;
    try { d = await api("/api/notes", { kind, target }, ctx.signal); }
    catch (e) { const b = errorBox(e, "las notas"); if (b) clear(box, b); return; }
    const note = el("textarea", { rows: "2", maxlength: "1000", placeholder: "qué viste, qué aprendiste…" });
    const tags = el("input", { type: "text", value: d.tags.join(", "), placeholder: "etiquetas separadas por coma (ej. noticia, revisar)" });
    const msg = el("div", { class: "small" });
    const save = el("button", { class: "btn small primary", type: "button" }, "Guardar nota");
    save.addEventListener("click", async () => {
      save.disabled = true;
      try {
        await apiPost("/api/notes", { kind, target, note: val(note), tags: val(tags).split(",").map((t) => t.trim()).filter(Boolean) }, ctx.signal);
        load();
      } catch (e) { save.disabled = false; clear(msg, errorBox(e, "la nota") || ""); }
    });
    clear(box,
      el("div", { class: "chips" }, ...(d.tags.length ? d.tags.map((t) => chip(t, "info")) : [el("span", { class: "muted small" }, "sin etiquetas")])),
      ...d.notes.filter((n) => n.note).map((n) => el("div", { class: "note small" }, el("b", {}, when(n.ts_ms, true)), " · ", n.note)),
      note, tags, el("div", { class: "row", style: { marginTop: "6px" } }, save), msg);
  }
  load();
  return card("Notas y etiquetas", "solo anotan: el resultado no se toca", box);
}
