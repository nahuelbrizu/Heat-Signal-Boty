// Registro de actividad (/api/activity): todo lo que corre en HeatSignal con qué es, cuándo corrió, cuánto tardó y
// cómo terminó; línea de tiempo con corridas, ciclos del grafo y acciones del panel; últimas líneas del log de cada
// pieza a pedido (/api/activity/logs/{unit}). Texto escapado.
import { el, clear, api, errorBox, card, table, chip, when, dur, bytes, int, loading, DASH } from "./core.js";

const STATE = { active: ["ok", "corriendo"], activating: ["info", "arrancando"], inactive: ["", "esperando"], failed: ["bad", "falló"] };
const EV = { ok: ["ok", "ok"], error: ["bad", "error"], rechazada: ["warn", "rechazada"] };
const pick = (map, v) => { const [k, t] = map[v] || ["", v || DASH]; return chip(t, k); };

function logsButton(ctx, unit) {
  const box = el("div", {});
  const btn = el("button", { class: "btn small", type: "button" }, "ver log");
  btn.addEventListener("click", async () => {
    clear(box, loading("Leyendo el log…"));
    try {
      const d = await api("/api/activity/logs/" + encodeURIComponent(unit), { lines: 40 }, ctx.signal);
      const close = el("button", { class: "btn small", type: "button" }, "cerrar log");
      close.addEventListener("click", () => clear(box));
      clear(box, el("pre", { class: "small", style: { whiteSpace: "pre-wrap", maxHeight: "320px", overflow: "auto" } }, d.lines.join("\n") || "(vacío)"), close);
    } catch (e) { clear(box, errorBox(e, "el log")); }
  });
  return el("div", {}, btn, box);
}

export function activityCard(ctx, d) {
  const s = d.summary || {};
  const head = el("span", { class: "chips" }, chip(int(s.running) + " corriendo", "ok"),
    (s.failed || []).length ? chip("fallaron: " + s.failed.join(", "), "bad") : chip("sin fallas", "ok"));
  return card("Actividad: qué corre en HeatSignal", head,
    (d.errors || []).length ? el("div", { class: "note warn small" }, d.errors.join(" · ")) : null,
    table([{ label: "Qué es" }, { label: "Tipo" }, { label: "Estado" }, { label: "Última corrida" }, { label: "Duración" },
      { label: "Resultado" }, { label: "Próxima" }, { label: "Memoria" }, { label: "" }],
    (d.units || []).map((u) => [el("div", {}, el("b", {}, u.what), el("div", { class: "small muted" }, u.unit)), u.kind,
      pick(STATE, u.state), u.last_start_ms ? when(u.last_start_ms) : DASH,
      u.duration_s != null ? dur(u.duration_s) : u.state === "active" && u.last_start_ms ? "arriba hace " + dur((Date.now() - u.last_start_ms) / 1000) : DASH,
      u.ok ? chip("ok", "ok") : chip(u.result || "error", "bad", "código " + (u.exit_status ?? DASH)),
      u.next_ms ? when(u.next_ms) : DASH, u.memory_bytes ? bytes(u.memory_bytes) : DASH, logsButton(ctx, u.unit)]),
    { scroll: true, label: "servicios y timers" }),
    el("h3", { style: { marginTop: "14px" } }, "Línea de tiempo"),
    table([{ label: "Cuándo" }, { label: "Qué" }, { label: "Tipo" }, { label: "Estado" }, { label: "Detalle" }],
      (d.events || []).map((e) => [when(e.ts_ms, true), el("div", {}, el("b", {}, e.what), e.who ? el("div", { class: "small muted" }, e.who) : null),
        e.kind, pick(EV, e.status), el("span", { class: "small" }, e.detail || "")]), { scroll: true, empty: "Sin actividad registrada." }));
}

/** Monta la tarjeta y la refresca cada 60 s (sin redibujar el resto del Resumen). */
export function mountActivity(box, ctx) {
  async function load() {
    try { clear(box, activityCard(ctx, await api("/api/activity", null, ctx.signal))); }
    catch (e) { const b = errorBox(e, "la actividad"); if (b) clear(box, b); }
  }
  clear(box, loading("Cargando la actividad…"));
  load();
  ctx.every(60000, load);
}
