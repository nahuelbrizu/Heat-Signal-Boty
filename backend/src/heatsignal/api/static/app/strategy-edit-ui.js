// Editar una estrategia (etapa 3): pausar / reanudar / archivar (evento de estado nuevo) y versión nueva (registra
// otra estrategia y archiva esta). Nada se borra: las hipótesis y estadísticas de la versión vieja quedan.
// Fuente: POST /api/strategies/{id}/status y /version (api/strategy_edit_api.py). Siempre con una nota.
import { el, clear, apiPost, errorBox, card, field, chip } from "./core.js";

const val = (c) => String(c.value ?? c.getAttribute("value") ?? "");

function bumpName(desc) {
  const [name, ...rest] = desc.split(":");
  const m = name.match(/^(.*-v)(\d+)$/);
  const next = m ? m[1] + (parseInt(m[2], 10) + 1) : name + "-v2";
  return [next, ...rest].join(":");
}

export function editCard(ctx, s, onDone) {
  const out = el("div", { role: "status", "aria-live": "polite" });
  const note = el("input", { type: "text", maxlength: "500", placeholder: "por qué (queda en el registro de actividad)" });
  const go = async (path, body, okText) => {
    if (val(note).trim().length < 3) { clear(out, el("div", { class: "note warn small" }, "Escribí una nota (mínimo 3 letras): queda registrada.")); return; }
    try {
      const r = await apiPost("/api/strategies/" + encodeURIComponent(s.strategy_id) + path, { ...body, note: val(note).trim() }, ctx.signal);
      clear(out, el("div", { class: "note ok small" }, okText(r)));
      onDone(r);
    } catch (e) { clear(out, errorBox(e, "el cambio")); }
  };
  const btn = (label, action, kind = "") => {
    const b = el("button", { class: "btn small " + kind, type: "button" }, label);
    b.addEventListener("click", () => go("/status", { action }, (r) => "Listo: " + r.from + " → " + r.status + "."));
    return b;
  };
  const archived = s.status === "archived";
  const actions = archived ? [chip("archivada: es final", "")] :
    [s.status === "paused" ? btn("Reanudar", "resume", "primary") : (s.status === "pending" || s.status === "running") ? btn("Pausar", "pause") : null,
      btn("Archivar", "archive")];

  const verBox = el("div", {});
  const openVer = el("button", { class: "btn small", type: "button" }, "Crear versión nueva…");
  openVer.addEventListener("click", () => {
    const desc = el("textarea", { rows: "3" }, bumpName(s.description));
    const entry = el("textarea", { rows: "10", class: "mono small" }, JSON.stringify(Object.fromEntries(Object.entries(s.entry_conditions || {}).filter(([k]) => k !== "version_of")), null, 2));
    const exit = el("textarea", { rows: "6", class: "mono small" }, JSON.stringify(s.exit_conditions || {}, null, 2));
    const send = el("button", { class: "btn small primary", type: "button" }, "Registrar versión y archivar esta");
    const cancel = el("button", { class: "btn small", type: "button" }, "Cancelar");
    cancel.addEventListener("click", () => clear(verBox, openVer));
    send.addEventListener("click", () => {
      let e1, e2;
      try { e1 = JSON.parse(val(entry)); e2 = JSON.parse(val(exit)); }
      catch (err) { clear(out, el("div", { class: "note warn small" }, "JSON inválido: " + err.message)); return; }
      go("/version", { description: val(desc), entry_conditions: e1, exit_conditions: e2 },
        (r) => el("span", {}, "Versión nueva registrada. ", el("a", { href: "#/estrategias/" + r.strategy_id }, "Abrirla →")));
    });
    clear(verBox, field("Nombre y descripción (el nombre tiene que cambiar)", desc), field("Condiciones de entrada (JSON)", entry),
      field("Condiciones de salida (JSON)", exit), el("div", { class: "row" }, send, cancel),
      el("p", { class: "small muted" }, "Se registra como estrategia nueva (pre-registro desde cero, sin historia). Esta queda archivada con sus hipótesis."));
  });
  clear(verBox, openVer);
  return card("Editar", "nada se borra: cada cambio es un evento o una versión nueva",
    field("Nota", note), el("div", { class: "row", style: { margin: "8px 0" } }, ...actions), archived ? null : verBox, out);
}
