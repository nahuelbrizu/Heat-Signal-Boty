// Corazonadas (#/corazonadas): una operación que imaginás, simulada con la máquina del tiempo y guardada ANTES de
// saber el resultado. Se resuelve sola al vencer (velas reales de 1m) y se puede mandar al bot manual o a la demo.
// Fuente: /api/hunches* (paper/hunches.py, timemachine-v1). Nada es plata real. Texto del usuario escapado.
import {
  el, clear, api, apiPost, errorBox, card, table, chip, stat, field, select, loading, pageHead, when, int, fixed, price,
  usd, frac, isNum, rateText, ciBar, DASH,
} from "../core.js";
import { hunchChart } from "../tradechart.js";

const SYMS = ["BTC-USDT", "ETH-USDT", "SOL-USDT", "XRP-USDT", "BNB-USDT", "XLM-USDT", "TRX-USDT"];
const OUT = { toma: ["ok", "tocó la toma"], stop: ["bad", "tocó el stop"], vencida: ["", "venció"], sin_datos: ["warn", "sin datos"] };
const val = (c) => String(c.value ?? c.getAttribute("value") ?? "");
const numIn = (v) => el("input", { type: "number", step: "any", inputmode: "decimal", value: v });
const dirChip = (d) => chip(d === "short" ? "corto" : "largo", d === "short" ? "bad" : "ok");

function simBlock(s) {
  if (!s || s.status !== "ok") return el("div", { class: "note warn" }, (s && s.reason) || "Sin simulación.");
  const m = s.sim, h = s.history;
  return el("div", {},
    el("div", { class: "stats" },
      stat("Toma primero", frac(m.toma, 1), "de " + int(m.replays) + " réplicas", "ok-t"),
      stat("Stop primero", frac(m.stop, 1), "si tocan los dos en una vela, cuenta stop", "bad-t"),
      stat("Ninguno", frac(m.ninguno, 1), "abierta al final del horizonte"),
      stat("R medio", fixed(m.avg_r, 3), "+1 R = ganar lo que arriesgás al stop"),
      stat("Precio al final", price(m.final_p50), "90 %: " + price(m.final_p5) + " – " + price(m.final_p95))),
    el("p", { class: "small" }, "Historia real: la misma regla en ", int(h.n), " días a la misma hora → ", int(h.toma), " toma, ",
      int(h.stop), " stop, ", int(h.ninguno), " ninguno", isNum(h.avg_r) ? " · R medio " + fixed(h.avg_r, 3) : "", "."),
    ...(s.verdict || []).map((v, i) => el(i ? "p" : "p", { class: i ? "small muted" : "" }, i ? v : el("b", {}, v))),
    el("p", { class: "small muted" }, "Entrada ", price(s.entry), " (", when(s.entry_ms), ") · pool ", int(s.pool_days), " días · semilla ", int(m.seed),
      " · ", s.model_id, ". ", s.nota || ""));
}

function form(ctx, onSaved) {
  const symSel = select("symbol", SYMS.map((s) => [s, s]), SYMS[0]);
  const sideSel = select("side", [["long", "Largo"], ["short", "Corto"]], "long");
  const stopIn = numIn("1"), takeIn = numIn("2"), horIn = numIn("4");
  const reasonIn = el("input", { type: "text", maxlength: "500", placeholder: "por qué lo pensás (queda guardado)" });
  const out = el("div", { role: "status", "aria-live": "polite" });
  const simBtn = el("button", { class: "btn", type: "button" }, "Simular");
  const saveBtn = el("button", { class: "btn primary", type: "button" }, "Simular y guardar");
  const body = () => ({ symbol: val(symSel) || SYMS[0], side: val(sideSel) || "long", stop_pct: parseFloat(val(stopIn)),
    take_pct: parseFloat(val(takeIn)), horizon_h: parseFloat(val(horIn)), reason: val(reasonIn).trim() });
  simBtn.addEventListener("click", async () => {
    clear(out, loading("Corriendo la máquina del tiempo…"));
    try { clear(out, simBlock(await apiPost("/api/hunches/simulate", body(), ctx.signal))); }
    catch (e) { clear(out, errorBox(e, "la simulación")); }
  });
  saveBtn.addEventListener("click", async () => {
    saveBtn.disabled = true;
    clear(out, loading("Simulando y guardando…"));
    try {
      const r = await apiPost("/api/hunches", body(), ctx.signal);
      clear(out, el("div", { class: "note ok" }, el("b", {}, "Guardada. "), "Se resuelve sola al vencer; cuenta salga bien o mal."), simBlock(r.hunch.sim));
      onSaved();
    } catch (e) { clear(out, errorBox(e, "la corazonada")); }
    saveBtn.disabled = false;
  });
  return card("Nueva corazonada", chip("se guarda antes de saber el resultado", "info"),
    el("div", { class: "grid" }, field("Par", symSel), field("Dirección", sideSel), field("Stop (% del precio)", stopIn),
      field("Toma (% del precio)", takeIn), field("Horizonte (horas, máx. 48)", horIn), field("Por qué", reasonIn)),
    el("div", { class: "row", style: { marginTop: "8px" } }, simBtn, saveBtn),
    el("p", { class: "small muted" }, "Simular no guarda nada. Guardar la registra con la simulación y la precio de entrada de ese minuto: después no se edita ni se borra (así cuentan todas, no solo las que salieron bien)."),
    out);
}

function sendCell(ctx, h, onDone) {
  if (h.outcome || h.due_ms <= Date.now()) return h.trades.length ? chip("enviada", "info") : el("span", { class: "muted small" }, DASH);
  const box = el("span", {});
  const go = el("button", { class: "btn small", type: "button" }, "Mandar al bot");
  go.addEventListener("click", () => {
    const botSel = select("bot", [["manual", "Bot manual"], ["demo", "Demo Bybit"]], "manual");
    const stake = numIn("100"), lev = numIn("1");
    const ok = el("button", { class: "btn small primary", type: "button" }, "Confirmar");
    const no = el("button", { class: "btn small", type: "button" }, "No");
    no.addEventListener("click", () => clear(box, go));
    ok.addEventListener("click", async () => {
      ok.disabled = true;
      try {
        const r = await apiPost("/api/hunches/" + encodeURIComponent(h.id) + "/send",
          { bot: val(botSel) || "manual", stake: parseFloat(val(stake)), leverage: parseInt(val(lev), 10) || 1 }, ctx.signal);
        clear(box, chip("enviada #" + r.trade.trade_id, "ok")); onDone();
      } catch (e) {
        const b = e.body && e.body.check ? e.body.check.blocks.join(" · ") : e.message;
        clear(box, chip("bloqueada", "bad", b), " ", el("span", { class: "small" }, b), " ", go);
      }
    });
    clear(box, botSel, " margen ", stake, " apal. ", lev, " ", ok, " ", no);
  });
  return clear(box, h.trades.length ? chip("enviada", "info") : null, " ", go);
}

function listCard(ctx, d, reload) {
  const st = d.stats;
  return card("Tus corazonadas", int(st.total) + " guardadas · " + int(st.pending) + " abiertas",
    el("div", { class: "stats" },
      stat("Aciertan", st.resolved ? rateText(st.wins, st.resolved, st.ci95) : DASH, "acierto = R > 0 al resolverse"),
      stat("R medio", isNum(st.avg_r) ? fixed(st.avg_r, 3) : DASH, "toma " + int(st.by_outcome.toma) + " · stop " + int(st.by_outcome.stop) + " · venció " + int(st.by_outcome.vencida)),
      stat("La máquina decía", isNum(st.sim_green_mean) ? frac(st.sim_green_mean, 1) : DASH, "‘en verde’ medio de las simulaciones de esas mismas")),
    st.resolved ? ciBar(st.rate, st.ci95) : null,
    st.resolved > 0 && st.resolved < 30 ? el("div", { class: "note small" }, "Muestra chica: con " + int(st.resolved) + " resueltas todavía no se puede decir si tus corazonadas tienen ventaja.") : null,
    (d.data_gaps || []).length ? el("div", { class: "note warn small" }, d.data_gaps.join(" · ")) : null,
    table([{ label: "Guardada" }, { label: "Par" }, { label: "Dir." }, { label: "Entrada", cls: "num" }, { label: "Stop / toma" },
      { label: "Vence" }, { label: "Máquina" }, { label: "Resultado" }, { label: "Por qué" }, { label: "" }],
    d.items.map((h) => {
      const o = h.outcome, [k, t] = o ? (OUT[o.outcome] || ["", o.outcome]) : ["info", "abierta"];
      return [when(h.ts_ms), el("b", {}, h.symbol), dirChip(h.side), price(h.entry), fixed(h.stop_pct, 2) + " % / " + fixed(h.take_pct, 2) + " %",
        when(h.due_ms), el("span", { class: "small" }, (h.sim.verdict || [""])[0].split(":")[0]),
        el("span", {}, chip(t, k), o && isNum(o.r) ? " R " + fixed(o.r, 2) : ""), el("span", { class: "small" }, h.reason || DASH),
        sendCell(ctx, h, reload)];
    }), { empty: "Todavía no guardaste ninguna.", scroll: true,
      detail: (i) => hunchChart(ctx, d.items[i]) }));
}

export async function mount(root, ctx) {
  const head = pageHead("Corazonadas", "Imaginá una operación, mirá cómo le fue a esa regla en los últimos 60 días a la misma hora (máquina del tiempo) y guardala antes de saber el resultado. Nunca plata real.");
  const listBox = el("div", {}, loading());
  clear(root, head, form(ctx, () => load()), listBox);
  async function load() {
    try { clear(listBox, listCard(ctx, await api("/api/hunches", null, ctx.signal), load)); }
    catch (e) { const b = errorBox(e, "las corazonadas"); if (b) clear(listBox, b); }
  }
  await load();
  ctx.every(60000, load);
  return { refresh: load };
}
