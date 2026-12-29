// Grafico de UNA operacion ya ocurrida (hipotesis, trade de paper, del bot o del laboratorio): las velas de la
// ventana en que paso, con la marca de donde entro y donde salio. Lo sirve /api/candles/window, que elige el
// intervalo segun el lapso y prefiere nuestras propias velas de 1m antes que pedirle a Binance.
//
// Es perezoso a proposito: en una tabla de trades cerrados hay decenas de filas y la VM anda justa de CPU, asi
// que el grafico se arma recien cuando se despliega la fila (`table({detail})`). El de la ficha de una
// hipotesis no necesita eso: es uno solo y se carga con la pagina.
import { el, clear, api, card, num, isNum, norm, signedPct, seg } from "./core.js";
import { makeChart, disposeChart, css, toChartTime, pricePrecision, legend } from "./charts.js";

const FUENTES = {
  "heatsignal-klines-1m": "velas propias de 1 minuto (base histórica)",
  "binance-futures-last": "velas de Binance Futures (último precio)",
};
const INTERVALOS = [["", "auto"], ["1m", "1m"], ["5m", "5m"], ["15m", "15m"], ["1h", "1h"], ["4h", "4h"], ["1d", "1d"]];

/**
 * Grafico de una operacion. `t` describe la operacion:
 *   {symbol, direction: "LONG"|"SHORT", entryMs, entryPrice, exitMs, exitPrice, pnlPct, win}
 * `exitMs`/`exitPrice` pueden faltar (posicion abierta): se dibuja la entrada y se lleva la ventana hasta ahora.
 * Opcionales: `fills` (ajustes de posicion de Freqtrade) y `levels` ([{price, title, color}]: stop, objetivo).
 *
 * Devuelve {node, load(), dispose()}. Pide las velas apenas se construye: la pereza la pone quien llama
 * (`table({detail})` arma el grafico recien cuando se despliega la fila).
 */
export function tradeChart(ctx, t, { height = "short", label = "Gráfico de la operación" } = {}) {
  const st = { chart: null, series: null, lines: [], cargado: false, pidiendo: false, interval: "" };
  // Las hipotesis mandan "LONG"/"SHORT" y los trades de Freqtrade "long"/"short".
  const esLong = String(t.direction || "").toUpperCase() !== "SHORT";
  const abierta = !isNum(t.exitMs);
  const entrada = Number(t.entryMs);
  const salida = abierta ? Date.now() : Number(t.exitMs);

  const caja = el("div", { class: "chart " + height, role: "img", "aria-label": label + " de " + t.symbol });
  const pie = el("span", { class: "small muted" });
  const intSeg = el("span");
  const cuerpo = el("div", {},
    el("div", { class: "row", style: { justifyContent: "space-between", alignItems: "center", marginBottom: "6px" } }, intSeg, pie),
    caja,
    legend([
      [css(esLong ? "--buy" : "--sell"), (esLong ? "▲" : "▼") + " entrada"],
      [css("--faint"), "● salida"],
      [css("--s2"), "línea punteada: precio de entrada"],
      ...((t.fills || []).some((f) => String(f.kind || "").startsWith("ajuste")) ? [[css("--s4"), "■ ajuste de posición"]] : []),
      ...(t.levels || []).filter((lv) => isNum(lv.price)).map((lv) => [css(lv.color || "--s1"), "raya: " + (lv.title || "nivel")]),
    ]));

  const dibujarInt = () => clear(intSeg, seg("Intervalo de las velas", INTERVALOS, st.interval, (v) => {
    st.interval = v; dibujarInt(); cargar(true);
  }));
  dibujarInt();

  const node = el("div", {}, cuerpo);

  function armarChart() {
    if (st.chart) return true;
    st.chart = makeChart(caja, {}, () => {
      if (!st.series) return;
      const up = css("--buy"), dn = css("--sell");
      st.series.applyOptions({ upColor: up, downColor: dn, borderUpColor: up, borderDownColor: dn, wickUpColor: up, wickDownColor: dn });
    });
    if (!st.chart) return false;
    st.series = st.chart.addCandlestickSeries({});
    st.chart._retheme();
    return true;
  }

  // Marca al inicio de la vela que CONTIENE al momento pedido: lightweight-charts solo acepta tiempos que
  // existan en la serie, y la entrada casi nunca cae justo en la apertura de una vela.
  function pegar(velas, ms) {
    const x = toChartTime(ms);
    if (!velas.length || x < velas[0].ct) return null;
    let lo = 0, hi = velas.length - 1;
    while (lo < hi) { const mid = (lo + hi + 1) >> 1; if (velas[mid].ct <= x) lo = mid; else hi = mid - 1; }
    return velas[lo].ct;
  }

  async function cargar(forzar) {
    if (st.pidiendo || (st.cargado && !forzar)) return;
    if (!armarChart()) return;
    st.pidiendo = true;
    pie.textContent = "Cargando velas…";
    try {
      const q = { symbol: norm(t.symbol), start_ms: Math.round(entrada), end_ms: Math.round(salida) };
      if (st.interval) q.interval = st.interval;
      const d = await api("/api/candles/window", q, ctx.signal);
      const velas = d.candles.map((k) => ({ ...k, ct: toChartTime(k.t * 1000) }));
      if (!velas.length) { pie.textContent = "No hay velas para esa ventana."; st.pidiendo = false; return; }

      const prec = pricePrecision(t.entryPrice || velas[velas.length - 1].c);
      st.series.applyOptions({ priceFormat: { type: "price", precision: prec, minMove: Math.pow(10, -prec) } });
      st.series.setData(velas.map((k) => ({ time: k.ct, open: k.o, high: k.h, low: k.l, close: k.c })));

      const up = css("--buy"), dn = css("--sell"), faint = css("--faint");
      const marcas = [];
      const te = pegar(velas, entrada);
      if (te !== null) marcas.push({ time: te, position: esLong ? "belowBar" : "aboveBar", color: esLong ? up : dn,
        shape: esLong ? "arrowUp" : "arrowDown", text: (esLong ? "LONG " : "SHORT ") + (isNum(t.entryPrice) ? num(t.entryPrice, prec) : "") });
      if (!abierta) {
        const ts = pegar(velas, salida);
        if (ts !== null) marcas.push({ time: ts, position: esLong ? "aboveBar" : "belowBar",
          color: t.win === true ? up : t.win === false ? dn : faint, shape: "circle",
          text: "salida" + (isNum(t.pnlPct) ? " " + signedPct(t.pnlPct, 2) : "") });
      }
      // Ajustes de posicion (Freqtrade los informa en `fills`): sin esto un trade que promedio tres veces
      // muestra una sola entrada y el precio de entrada del cuadro no coincide con la flecha.
      for (const f of t.fills || []) {
        if (!String(f.kind || "").startsWith("ajuste") || !isNum(f.time_ms)) continue;
        const tf = pegar(velas, Number(f.time_ms));
        if (tf !== null) marcas.push({ time: tf, position: "inBar", color: css("--s4"), shape: "square",
          text: "ajuste" + (isNum(f.price) ? " " + num(f.price, prec) : "") });
      }
      marcas.sort((a, b) => a.time - b.time);
      if (marcas.length > 12) for (const m of marcas) m.text = "";  // con muchas marcas el texto tapa las velas
      st.series.setMarkers(marcas);

      for (const l of st.lines) st.series.removePriceLine(l);
      st.lines = [];
      if (isNum(t.entryPrice)) st.lines.push(st.series.createPriceLine({
        price: Number(t.entryPrice), color: css("--s2"), lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: "entrada" }));
      if (!abierta && isNum(t.exitPrice)) st.lines.push(st.series.createPriceLine({
        price: Number(t.exitPrice), color: t.win === true ? up : t.win === false ? dn : faint,
        lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: "salida" }));
      // Niveles declarados al abrir (stop y objetivo del bot): muestran si el precio los toco o paso cerca.
      for (const lv of t.levels || []) {
        if (!isNum(lv.price)) continue;
        st.lines.push(st.series.createPriceLine({ price: Number(lv.price), color: css(lv.color || "--s1"),
          lineWidth: 1, lineStyle: 3, axisLabelVisible: true, title: lv.title || "" }));
      }

      st.chart.timeScale().fitContent();
      const fuente = FUENTES[d.source] || d.source;
      clear(pie, el("span", {}, "Velas de " + d.interval + " · " + fuente + (abierta ? " · posición abierta: la ventana llega hasta ahora" : "")));
      st.cargado = true;
    } catch (e) {
      if (e.name !== "AbortError") clear(pie, el("span", { class: "err" }, "No se pudieron traer las velas: " + e.message));
    } finally {
      st.pidiendo = false;
    }
  }

  cargar(false);
  return { node, load: () => cargar(false), dispose() { disposeChart(st.chart); } };
}

/** Lo mismo envuelto en una tarjeta, para la ficha de una hipotesis o de un trade. */
export function tradeChartCard(ctx, t, { title = "Dónde entró y dónde salió", aside = "", ...opts } = {}) {
  const g = tradeChart(ctx, t, opts);
  return { node: card(title, aside, g.node), chart: g };
}

/**
 * Grafico de una corazonada o de una operacion de la mesa: misma forma de dato en las dos
 * ({symbol, side, entry, entry_ms, due_ms, stop_pct, take_pct, outcome}). Stop y toma se dibujan como niveles
 * con la misma cuenta que usa `paper/hunches.py` para resolverlas, asi el grafico y el veredicto coinciden.
 */
export function hunchChart(ctx, h, opts = {}) {
  if (!h) return null;
  const entrada = isNum(h.entry_ms) ? h.entry_ms : h.ts_ms;
  if (!isNum(entrada) || !isNum(h.entry)) return null;
  const esLong = String(h.side || "").toLowerCase() !== "short";
  const o = h.outcome || null;
  const sp = isNum(h.stop_pct) ? h.stop_pct / 100 : null;
  const tp = isNum(h.take_pct) ? h.take_pct / 100 : null;
  return tradeChart(ctx, {
    symbol: h.symbol, direction: esLong ? "LONG" : "SHORT",
    entryMs: entrada, entryPrice: h.entry,
    // Sin resolver todavia: la ventana llega hasta ahora, no hasta el vencimiento, para no dibujar futuro.
    exitMs: o && isNum(o.exit_ms) ? o.exit_ms : null,
    exitPrice: o ? o.exit_price : null,
    win: o && isNum(o.r) ? o.r > 0 : null,
    levels: [
      sp === null ? null : { price: h.entry * (esLong ? 1 - sp : 1 + sp), title: "stop", color: "--sell" },
      tp === null ? null : { price: h.entry * (esLong ? 1 + tp : 1 - tp), title: "toma", color: "--buy" },
    ].filter(Boolean),
  }, { label: "Gráfico de la operación", ...opts }).node;
}
