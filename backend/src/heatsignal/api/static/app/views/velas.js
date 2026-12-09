// Velas del día (#/velas): velas de 1m, 5m y 15m CERRADAS del día UTC, con el flujo, las liquidaciones, el funding y
// el OI de los 4 exchanges, más las noticias del día y el contexto macro (FRED + Polymarket).
// Fuente: /api/intraday (cache 120 s, intraday-day-v1). Descriptivo: no abre ni cierra hipótesis y no es una señal. Sin LLM.
import { el, clear, api, errorBox, card, pageHead, loading, chip, table, fixed, price, usd, frac, funding, signedPct, when, timeOnly, int, stat, isNum, extLink, DASH, tabs } from "../core.js";
import { miniCandles } from "./envivo.js";

const ST = { ok: ["ok", "ok"], partial: ["warn", "parcial"], missing: ["bad", "sin datos"] };
const stChip = (s, title) => { const [k, t] = ST[s] || ["", s || DASH]; return chip(t, k, title); };
const TREND = { alcista: "ok", bajista: "bad", mixta: "warn" };
const signedCls = (v) => (isNum(v) ? (v >= 0 ? "ok-t" : "bad-t") : "");
const pctSpan = (v) => el("span", { class: "num " + signedCls(v) }, signedPct(v));

function tfRow(t) {
  if (!t || t.status === "missing") return [el("b", {}, t ? t.timeframe : DASH), stChip("missing", t && t.reason), DASH, DASH, DASH, DASH, DASH, DASH];
  const r = t.recent || {};
  return [el("b", {}, t.timeframe), stChip(t.status, t.reason || ""),
    t.trend ? chip(t.trend, TREND[t.trend] || "", "cierre vs EMA20 vs EMA50") : el("span", { class: "muted small" }, DASH),
    el("span", { class: "num" }, isNum(t.rsi14) ? fixed(t.rsi14, 1) : DASH),
    el("span", { class: "num" }, isNum(t.atr14_pct) ? fixed(t.atr14_pct, 3) + " %" : DASH),
    el("span", { class: "num small" }, int(r.up) + " ↑ / " + int(r.down) + " ↓ · ", pctSpan(r.change_pct)),
    el("span", { class: "num " + signedCls(r.flow_imbalance) }, isNum(r.flow_imbalance) ? signedPct(r.flow_imbalance * 100, 1) : DASH),
    miniCandles(t.candles)];
}

function hourly(s) {
  const hs = s.hourly || [];
  if (!hs.length) return null;
  const max = Math.max(1, ...hs.map((h) => Math.abs(h.net_usd)));
  return el("div", { class: "small" }, el("div", { class: "muted" }, "Flujo neto por hora (compras − ventas, 4 exchanges)"),
    el("div", { class: "chips" }, hs.map((h) => chip(timeOnly(h.hour_ms).slice(0, 5) + " " + usd(h.net_usd),
      Math.abs(h.net_usd) / max > 0.5 ? (h.net_usd >= 0 ? "ok" : "bad") : "",
      "compras " + usd(h.buy_usd) + " · ventas " + usd(h.sell_usd) + " · liq. longs " + usd(h.liq_long_usd) + " · liq. shorts " + usd(h.liq_short_usd)))));
}

function exchanges(s) {
  const ex = Object.entries(s.exchanges || {});
  if (!ex.length) return null;
  return table([{ label: "Exchange" }, { label: "Minutos con precio", cls: "num" }, { label: "Volumen", cls: "num" },
    { label: "Funding 8 h (última hora)", cls: "num" }, { label: "OI", cls: "num" }, { label: "OI en el día", cls: "num" }],
  ex.map(([name, e]) => [el("b", {}, name), int(e.with_price), usd(e.volume_usd), funding(e.funding_8h_last_hour),
    usd(e.oi_usd), pctSpan(e.oi_change_pct)]));
}

function symbolCard(s) {
  if (s.status === "missing") return card(s.symbol, stChip("missing"), el("p", { class: "muted small" }, s.reason || "sin datos"),
    (s.data_gaps || []).length ? el("div", { class: "note warn small" }, s.data_gaps.join(" · ")) : null);
  const tfs = s.tfs || {}, lq = s.liquidations || {};
  const head = el("span", { class: "chips" }, stChip(s.status), chip(price(s.last), "", "último minuto cerrado (Binance)"),
    chip(signedPct(s.change_pct), s.change_pct >= 0 ? "ok" : "bad", "cambio desde la apertura del día UTC"));
  return card(s.symbol, head,
    el("div", { class: "stats" },
      stat("Rango del día", price(s.low) + " – " + price(s.high), "mín. " + timeOnly(s.low_ms).slice(0, 5) + " · máx. " + timeOnly(s.high_ms).slice(0, 5)),
      stat("Posición en el rango", isNum(s.range_position) ? frac(s.range_position, 0) : DASH, "0 % = mínimo, 100 % = máximo"),
      stat("VWAP", price(s.vwap), "precio " + signedPct(s.vs_vwap_pct) + " vs VWAP", signedCls(s.vs_vwap_pct)),
      stat("POC", price(s.poc), "nivel con más volumen · precio " + signedPct(s.vs_poc_pct)),
      stat("Volumen (4 exchanges)", usd(s.volume_usd), "compras " + frac(s.buy_share)),
      stat("Liquidaciones", usd(lq.long_usd) + " / " + usd(lq.short_usd), "longs / shorts")),
    table([{ label: "Velas" }, { label: "Estado" }, { label: "Tendencia" }, { label: "RSI 14", cls: "num" }, { label: "ATR 14", cls: "num" },
      { label: "Últimas 12" }, { label: "Desbalance de flujo", cls: "num", title: "(compras − ventas) / volumen de las últimas 12 velas" }, { label: "Velas" }],
    [tfRow(tfs["1m"]), tfRow(tfs["5m"]), tfRow(tfs["15m"])]),
    el("p", { class: "small" }, "Velas de 1m más grandes del día: ",
      ...((tfs["1m"] && tfs["1m"].largest) || []).map((c) => chip(timeOnly(c.open_ms).slice(0, 5) + " " + signedPct(c.change_pct), c.change_pct >= 0 ? "ok" : "bad"))),
    (lq.largest || []).length ? el("p", { class: "small" }, "Liquidaciones más grandes: ",
      ...lq.largest.map((l) => chip(timeOnly(l.ts_ms).slice(0, 5) + " " + l.exchange + " " + (l.side === "sell" ? "long" : "short") + " " + usd(l.usd) + " @ " + price(l.price),
        l.side === "sell" ? "bad" : "ok", "orden de liquidación " + l.side + " (sell = se liquidó un long)"))) : null,
    hourly(s), exchanges(s),
    (s.data_gaps || []).length ? el("div", { class: "note warn small" }, "Huecos de datos: " + s.data_gaps.join(" · ")) : null);
}

function overview(d) {
  const rk = d.ranking || [];
  const moves = d.market_moves || [];
  return card("Mercado hoy", "ordenado por cambio del día",
    table([{ label: "Cripto" }, { label: "Cambio del día", cls: "num" }, { label: "vs VWAP", cls: "num" }],
      rk.map((r) => [el("b", {}, r.symbol), pctSpan(r.change_pct), pctSpan(r.vs_vwap_pct)])),
    moves.length ? el("p", { class: "small" }, "Movimientos de todo el mercado (la mayoría de las criptos hizo su vela de 1m más grande en el mismo minuto): ",
      ...moves.map((m) => chip(timeOnly(m.minute_ms).slice(0, 5) + " " + m.direction + " (" + m.symbols.length + ")", m.direction === "sube" ? "ok" : "bad", m.symbols.join(", "))))
      : el("p", { class: "muted small" }, "Sin movimientos simultáneos de todo el mercado hoy."));
}

function macroCard(m) {
  if (!m || m.status !== "ok") return card("Macro", stChip("missing"), el("p", { class: "muted small" }, (m && m.reason) || "sin datos macro"));
  return card("Macro", "último dato de FRED y de Polymarket",
    el("div", { class: "chips" }, (m.fred || []).map((f) => chip(f.series + " " + fixed(f.value, 2), "", "dato del " + f.date))),
    table([{ label: "Polymarket" }, { label: "Prob.", cls: "num" }, { label: "Cambio 1 día", cls: "num" }],
      (m.polymarket || []).map((p) => [el("span", { class: "small" }, p.question + (p.outcome && p.outcome !== "Yes" ? " (" + p.outcome + ")" : "")),
        frac(p.prob), isNum(p.change_1d) ? signedPct(p.change_1d * 100, 1) : DASH])));
}

function newsCard(items) {
  return card("Noticias del día", int(items.length) + " titulares",
    table([{ label: "Hora" }, { label: "Fuente" }, { label: "Titular" }, { label: "Criptos" }],
      items.map((n) => [timeOnly(n.published_ms).slice(0, 5), el("span", { class: "small" }, n.source),
        extLink(n.url, n.title), el("span", { class: "small" }, (n.symbols || []).join(", ") || (n.market_wide ? "mercado" : ""))]),
      { scroll: true, empty: "Sin noticias hoy." }));
}

export async function mount(root, ctx) {
  const head = pageHead("Velas del día", "Velas de 1m, 5m y 15m cerradas del día UTC: precio de Binance; flujo, liquidaciones, funding y OI de los 4 exchanges. "
    + "Con las noticias del día y el contexto macro. Descriptivo: no abre ni cierra hipótesis y no es una señal. Sin LLM.");
  const box = el("div", {}, loading());
  clear(root, head, box);
  async function load() {
    try {
      const d = await api("/api/intraday", null, ctx.signal);
      const syms = d.symbols || [];
      clear(box,
        el("div", { class: "stats" },
          stat("Desde", when(d.day_start_ms), "inicio del día UTC"),
          stat("Criptos", int(syms.filter((s) => s.status !== "missing").length) + " de " + int(syms.length), "con datos hoy"),
          stat("Actualizado", when(d.ts_ms, true), "datos de hasta 2 min")),
        el("p", { class: "small muted" }, d.nota || ""),
        (d.data_gaps || []).length ? el("div", { class: "note warn small" }, d.data_gaps.join(" · ")) : null,
        tabs("velas", [
          { id: "mercado", label: "Mercado y macro", nodes: [overview(d), macroCard(d.macro)] },
          { id: "criptos", label: "Por cripto", badge: syms.length, nodes: syms.map(symbolCard) },
          { id: "noticias", label: "Noticias", badge: (d.news || []).length, nodes: [newsCard(d.news || [])] },
        ]));
    } catch (e) { const b = errorBox(e, "las velas del día"); if (b) clear(box, b); }
  }
  await load();
  ctx.every(60000, load);
  return { refresh: load };
}
