// Rangos de apertura por sesión (orb-v1, /api/orb): rango de los primeros 30 min de Asia, Londres y Nueva York,
// primer cierre de 1m fuera, y si después siguió (1 ancho más allá) o falló (cerró del otro lado). Historia de los
// últimos 30 días con intervalo de Wilson. Descriptivo: no es una señal.
import { el, clear, api, errorBox, card, table, chip, when, price, fixed, frac, int, isNum, loading, DASH } from "./core.js";

const STATE = { por_abrir: ["", "todavía no abrió"], formando: ["info", "armando el rango"], dentro: ["", "dentro del rango"],
  sin_ruptura: ["", "no rompió en 8 h"], sin_datos: ["warn", "sin datos"] };
const OUT = { sigue: ["ok", "siguió"], falla: ["bad", "falló"], abierta: ["info", "abierta"] };

function nowCell(c) {
  if (!c) return el("span", { class: "muted small" }, "sin sesión en las últimas 8 h");
  if (c.state !== "ruptura") { const [k, t] = STATE[c.state] || ["", c.state]; return el("span", {}, chip(t, k), c.gap ? el("div", { class: "small warn-t" }, c.gap) : null); }
  const [k, t] = OUT[c.outcome] || ["", c.outcome];
  return el("span", {}, chip("rompió " + c.side, c.side === "arriba" ? "ok" : "bad"), " ", chip(t, k),
    el("div", { class: "small muted" }, "a las " + when(c.break_ms) + " en " + price(c.break_price) + " · objetivo 1 ancho: " + price(c.target)));
}

function histCell(h) {
  if (!h || !h.days) return DASH;
  return el("span", { class: "small" }, "rompió " + int(h.breaks) + " de " + int(h.days) + " días (" + int(h.by_side.arriba) + "↑ " + int(h.by_side.abajo) + "↓) · ",
    h.resolved ? el("b", {}, "siguió " + int(h.follow) + " de " + int(h.resolved) + " (" + frac(h.follow_rate, 0) + ", IC 95 % " + frac(h.follow_ci95[0], 0) + "–" + frac(h.follow_ci95[1], 0) + ")") : "sin resueltas",
    h.no_data ? " · " + int(h.no_data) + " sin datos" : "");
}

export function orbCard(ctx, symbol) {
  const box = el("div", {}, loading("Calculando rangos de apertura…"));
  (async () => {
    try {
      const d = await api("/api/orb", null, ctx.signal);
      const s = d.symbols[symbol] || d.symbols[symbol.replace("/", "-")];
      if (!s) { clear(box, el("p", { class: "muted" }, "Sin datos para " + symbol + ".")); return; }
      clear(box, table([{ label: "Sesión" }, { label: "Rango de apertura" }, { label: "Ahora" }, { label: "Últimos " + d.history_days + " días" }],
        Object.values(s).map((x) => {
          const c = x.current;
          return [el("b", {}, x.label), c && isNum(c.high) ? el("span", { class: "small" }, price(c.low) + " – " + price(c.high), el("div", { class: "muted" }, "ancho " + fixed(c.width_pct, 2) + " %")) : DASH,
            nowCell(c), histCell(x.history)];
        }), { label: "Rangos de apertura" }),
        el("p", { class: "small muted" }, d.nota + ". Siguió = llegó a 1 ancho de rango más allá del borde roto antes de cerrar del otro lado. Muestra chica: ~20-30 días por sesión. " + d.model_id + "."));
    } catch (e) { const b = errorBox(e, "los rangos de apertura"); if (b) clear(box, b); }
  })();
  return card("Rangos de apertura", "primeros " + 30 + " min de cada sesión", box);
}
