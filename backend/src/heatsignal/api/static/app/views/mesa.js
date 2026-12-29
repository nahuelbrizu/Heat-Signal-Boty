// Mesa de traders (#/mesa): agentes LLM autónomos, uno por mesa, que deciden solos operar o pasar cada 2 horas.
// Un agente de riesgo (código) aprueba o bloquea. Todo con dinero simulado. Fuente: /api/desks (desks/job.py).
// Solo lectura: las mesas no se manejan desde acá. Texto del LLM escapado (el() usa textContent).
import {
  el, clear, api, errorBox, card, table, chip, stat, loading, pageHead, when, int, fixed, price, usd, isNum, rateText,
  ciBar, DASH, tabs,
} from "../core.js";
import { hunchChart } from "../tradechart.js";

const ST = { "operó": "ok", "pasó": "", bloqueada: "warn", vetada: "bad", "revisó": "info", sin_llm: "warn", error: "bad" };
const OUT = { toma: ["ok", "tocó la toma"], stop: ["bad", "tocó el stop"], vencida: ["", "venció"], sin_datos: ["warn", "sin datos"] };
const dirChip = (d) => d ? chip(d === "short" ? "corto" : "largo", d === "short" ? "bad" : "ok") : DASH;
const rTxt = (r) => isNum(r) ? (r > 0 ? "+" : "") + fixed(r, 2) + " R" : DASH;

function runRow(r, names) {
  const d = r.decision || {};
  const why = r.risk && r.risk.blocks && r.risk.blocks.length ? r.risk.blocks.join(" · ")
    : r.risk && r.risk.jefe ? "jefe: " + r.risk.jefe.reason : r.detail || "";
  return [when(r.ts_ms), names[r.desk] || r.desk, chip(r.status.replace("_", " "), ST[r.status] ?? ""),
    d.symbol ? el("span", {}, el("b", {}, d.symbol), " ", dirChip(d.side)) : DASH,
    d.symbol ? fixed(d.stop_pct, 2) + " % / " + fixed(d.take_pct, 2) + " % · " + fixed(d.horizon_h, 0) + " h" : DASH,
    { v: el("span", { class: "small" }, d.thesis || DASH), cls: "wrap" }, { v: el("span", { class: "small muted" }, why || DASH), cls: "wrap" }];
}
const RUN_COLS = [{ label: "Hora" }, { label: "Mesa" }, { label: "Decisión" }, { label: "Par" }, { label: "Stop / toma · horiz." },
  { label: "Tesis" }, { label: "Riesgo / detalle" }];

function tradeTable(trades, ctx) {
  return table([{ label: "Abierta" }, { label: "Par" }, { label: "Dir." }, { label: "Entrada", cls: "num" }, { label: "Stop / toma" },
    { label: "Vence" }, { label: "Resultado" }, { label: "Tesis" }],
  trades.map((h) => {
    const o = h.outcome, [k, t] = o ? (OUT[o.outcome] || ["", o.outcome]) : ["info", "abierta"];
    return [when(h.ts_ms), el("b", {}, h.symbol), dirChip(h.side), price(h.entry), fixed(h.stop_pct, 2) + " % / " + fixed(h.take_pct, 2) + " %",
      when(h.due_ms), el("span", {}, chip(t, k), o && isNum(o.r) ? " " + rTxt(o.r) : ""), { v: el("span", { class: "small" }, h.reason || DASH), cls: "wrap" }];
  }), { empty: "Esta mesa todavía no operó.", scroll: true,
    detail: ctx ? (i) => hunchChart(ctx, trades[i]) : undefined });
}

function ranking(d) {
  const rows = [...d.desks].sort((a, b) => (b.sum_r || 0) - (a.sum_r || 0));
  return card("Ranking de mesas", "por R total de operaciones resueltas",
    table([{ label: "Mesa" }, { label: "Resueltas", cls: "num" }, { label: "Aciertan" }, { label: "R medio", cls: "num" },
      { label: "R total", cls: "num" }, { label: "Abiertas", cls: "num" }, { label: "Decisiones" }, { label: "Última" }],
    rows.map((m) => [el("b", {}, m.name), int(m.stats.resolved), m.stats.resolved ? rateText(m.stats.wins, m.stats.resolved, m.stats.ci95) : DASH,
      isNum(m.stats.avg_r) ? fixed(m.stats.avg_r, 3) : DASH, rTxt(m.sum_r), int(m.stats.pending),
      m.human ? el("span", { class: "small muted" }, "humano") : el("span", { class: "small" }, int(m.counts["operó"]), " operó · ", int(m.counts["pasó"]), " pasó · ", int(m.counts.bloqueada), " bloq. · ", int(m.counts.vetada || 0), " vet."),
      m.last_run ? el("span", {}, chip(m.last_run.status.replace("_", " "), ST[m.last_run.status] ?? ""), " ", el("span", { class: "small muted" }, when(m.last_run.ts_ms))) : DASH])),
    el("div", { class: "note small" }, "Con menos de 30 operaciones resueltas por mesa no se puede decir si alguna tiene ventaja: el ranking es descriptivo."));
}

function deskPanel(m, runs, names, ctx) {
  return [card(m.name, chip(m.id, "info"), el("p", {}, m.mandate),
    el("div", { class: "stats" },
      stat("Resueltas", int(m.stats.resolved), int(m.stats.pending) + " abiertas"),
      stat("Aciertan", m.stats.resolved ? rateText(m.stats.wins, m.stats.resolved, m.stats.ci95) : DASH, "acierto = R > 0"),
      stat("R total", rTxt(m.sum_r), isNum(m.stats.avg_r) ? "medio " + fixed(m.stats.avg_r, 3) : "sin resueltas")),
    m.stats.resolved ? ciBar(m.stats.rate, m.stats.ci95) : null),
  card("Operaciones", "guardadas antes del resultado; se resuelven con velas reales de 1m", tradeTable(m.trades, ctx)),
  m.human ? null : card("Decisiones de la mesa", "", table(RUN_COLS, runs.filter((r) => r.desk === m.id).slice(0, 40).map((r) => runRow(r, names)),
    { empty: "Sin decisiones todavía.", scroll: true }))];
}

function riskCard(d) {
  const r = d.rules, b = d.budget || {};
  const j = d.jefe && d.jefe.last;
  const jefeCard = card("Jefe de mesa", "LLM: revisa la cartera cada ronda con propuestas y puede vetar choques",
    el("p", {}, "No opina de mercado: veta solo direcciones opuestas en el mismo par, concentración de riesgo o tesis que no usan sus números. Si falla, queda lo aprobado por riesgo y se anota."),
    j ? el("div", { class: "note small" }, el("b", {}, when(j.ts_ms) + " · "), j.detail || j.status) : el("p", { class: "muted small" }, "Todavía no revisó ninguna ronda."));
  return [jefeCard, card("Agente de riesgo", "código, sin LLM: bloquea y anota el motivo",
    el("ul", {},
      el("li", {}, "Stop entre " + r.stop[0] + " % y " + r.stop[1] + " %; toma ≥ stop y ≤ " + r.take_max + " %; horizonte " + r.horizon[0] + "–" + r.horizon[1] + " h."),
      el("li", {}, "Máximo " + r.max_open_desk + " abiertas por mesa, un par a la vez por mesa, y " + r.max_open_symbol_all + " por par entre todas."),
      el("li", {}, "Pausa automática: si las últimas " + r.pause_last_n + " operaciones de una mesa (mínimo 10) suman " + r.pause_sum_r + " R o menos."),
      el("li", {}, "Precio con más de 5 minutos de atraso: no opera.")),
    el("div", { class: "stats" },
      stat("Gasto de las mesas", isNum(b.used_usd) ? usd(b.used_usd) : DASH, "subtope semanal " + usd(b.cap_usd)),
      stat("Gasto total LLM", isNum(b.total_used_usd) ? usd(b.total_used_usd) : DASH, "tope semanal " + (isNum(b.total_limit_usd) ? usd(b.total_limit_usd) : DASH))),
    b.reason ? el("div", { class: "note warn small" }, b.reason) : null,
    el("p", { class: "small muted" }, "Cambiar el mandato o las reglas de una mesa crea una mesa nueva: su historial no se reescribe."))];
}

function render(d, ctx) {
  if (d.status !== "ok") return [el("div", { class: "note warn" }, d.reason || "Sin datos de las mesas.")];
  const names = { ...Object.fromEntries(d.desks.map((m) => [m.id, m.name])), "jefe-v1": "Jefe de mesa" };
  const n = d.desks.reduce((a, m) => a + m.stats.total, 0), open = d.desks.reduce((a, m) => a + m.stats.pending, 0);
  return [
    el("div", { class: "stats" },
      stat("Mesas", int(d.desks.filter((m) => !m.human).length), "agentes autónomos" + (d.desks.some((m) => m.human) ? " + vos" : "")),
      stat("Operaciones", int(n), int(open) + " abiertas"),
      stat("Última decisión", d.runs.length ? when(d.runs[0].ts_ms) : DASH, "corren cada 2 h (lun–vie)")),
    (d.data_gaps || []).length ? el("div", { class: "note warn small" }, d.data_gaps.join(" · ")) : null,
    tabs("mesa", [
      { id: "ranking", label: "Ranking", nodes: [ranking(d)] },
      ...d.desks.map((m) => ({ id: m.id, label: m.name, badge: m.stats.pending || "", nodes: deskPanel(m, d.runs, names, ctx) })),
      { id: "decisiones", label: "Todas las decisiones", nodes: [card("Decisiones", "operar, pasar, bloqueada, sin LLM o error: todas quedan",
        table(RUN_COLS, d.runs.slice(0, 120).map((r) => runRow(r, names)), { empty: "Sin decisiones todavía.", scroll: true }))] },
      { id: "riesgo", label: "Jefe, riesgo y gasto", nodes: riskCard(d) },
    ]),
  ];
}

export async function mount(root, ctx) {
  const head = pageHead("Mesa de traders", "Agentes autónomos, uno por mesa, que deciden solos operar o pasar. Un agente de riesgo aprueba o bloquea. "
    + "Cada operación se guarda antes del resultado y se resuelve con velas reales. Siempre dinero simulado.");
  const box = el("div", {}, loading());
  clear(root, head, box);
  async function load() {
    try { clear(box, ...render(await api("/api/desks", null, ctx.signal), ctx)); }
    catch (e) { const b = errorBox(e, "la mesa de traders"); if (b) clear(box, b); }
  }
  await load();
  ctx.every(60000, load);
  return { refresh: load };
}
