// Operaciones manuales (paper/manual.py, /api/manual*): abrir y cerrar operaciones en el bot manual (Freqtrade dry-run
// propio) o en la demo de Bybit, con revision de riesgo antes de mandar y confirmacion en dos pasos. Limites de riesgo
// editables (cada cambio es una version nueva) y registro de todas las acciones. Nada es plata real.
import {
  el, clear, api, apiPost, errorBox, card, table, chip, stat, field, select, loading, when, int, fixed, price, usd,
  signedFrac, isNum, DASH, tabs
} from "./core.js";

const STATUS = { ok: ["ok", "ok"], rechazada: ["warn", "rechazada"], error: ["bad", "error"] };
const stChip = (s) => { const [k, t] = STATUS[s] || ["", s]; return chip(t, k); };
const dirChip = (d) => chip(d === "short" ? "corto" : "largo", d === "short" ? "bad" : "ok");
const EXIT = { force_exit: "a mano", manual_stop: "stop", manual_toma: "toma de ganancia", liquidation: "liquidación" };
const pnlSpan = (v, r) => el("span", { class: "num " + (isNum(v) ? (v >= 0 ? "ok-t" : "bad-t") : "") },
  isNum(v) ? usd(v) : DASH, isNum(r) ? " (" + signedFrac(r, 2) + ")" : "");
// valor de un control (tambien en el DOM minimo de los tests, que no refleja .value)
const val = (c) => String(c.value ?? c.getAttribute("value") ?? "");
const numIn = (value, attrs = {}) => el("input", { type: "number", step: "any", inputmode: "decimal", value: value ?? "", ...attrs });

/** Nivel de precio a `pct` % de `p` a favor (+1) o en contra (-1) de la direccion. */
function level(p, pct, side, dir) {
  if (!isNum(p) || !isNum(pct) || !pct) return null;
  const s = (side === "short" ? -1 : 1) * dir;
  return p * (1 + s * pct / 100);
}

// ------------------------------------------------------------------ formulario

function orderForm(ctx, st, onSent) {
  const lim = () => st.data.limits.limits;
  const syms = st.data.symbols.length ? st.data.symbols : ["BTC-USDT"];
  const f = { bot: "manual", symbol: syms[0], side: "long", stake: 100, leverage: 1, stop_pct: 2, take_pct: 4, note: "" };
  const out = el("div", { role: "status", "aria-live": "polite" });
  const preview = el("div", { class: "small muted" });

  const botSel = select("bot", [["manual", "Bot manual (paper, Binance)"], ["demo", "Demo de Bybit (solo largo, 1x)"]], f.bot);
  const symSel = select("symbol", syms.map((s) => [s, s]), f.symbol);
  const sideSel = select("side", [["long", "Largo"], ["short", "Corto"]], f.side);
  const stakeIn = numIn(f.stake, { min: "0" });
  const levIn = numIn(f.leverage, { min: "1", step: "1" });
  const stopIn = numIn(f.stop_pct, { min: "0" });
  const takeIn = numIn(f.take_pct, { min: "0" });
  const noteIn = el("input", { type: "text", maxlength: "300", placeholder: "por qué (queda en el registro)" });
  const sizeBtn = el("button", { class: "btn small", type: "button", title: "monto para que la pérdida al stop sea la máxima por operación" }, "Calcular monto");
  const checkBtn = el("button", { class: "btn primary", type: "button" }, "Revisar");

  function read() {
    f.bot = val(botSel) || f.bot; f.symbol = val(symSel) || f.symbol; f.side = val(sideSel) || f.side;
    f.stake = parseFloat(val(stakeIn)); f.leverage = parseInt(val(levIn), 10) || 1;
    f.stop_pct = parseFloat(val(stopIn)) || null; f.take_pct = parseFloat(val(takeIn)) || null; f.note = val(noteIn).trim();
  }
  function sync() {
    read();
    const demo = f.bot === "demo";
    if (demo) { sideSel.value = "long"; levIn.value = "1"; }
    sideSel.disabled = demo; levIn.disabled = demo;
    levIn.max = String(demo ? lim().max_leverage_demo : lim().max_leverage_manual);
    read();
    const p = st.data.prices[f.symbol] && st.data.prices[f.symbol].close;
    const fee = st.data.fee_roundtrip || 0;
    const loss = isNum(f.stake) && f.stop_pct ? f.stake * f.leverage * (f.stop_pct / 100 + fee) : null;
    const rr = f.stop_pct && f.take_pct ? f.take_pct / f.stop_pct : null;
    clear(preview,
      "Precio actual ~", isNum(p) ? price(p) : DASH, " (último minuto de Binance) · nocional ", isNum(f.stake) ? usd(f.stake * f.leverage) : DASH,
      " · stop ", f.stop_pct ? price(level(p, f.stop_pct, f.side, -1)) : "sin stop",
      " · toma ", f.take_pct ? price(level(p, f.take_pct, f.side, 1)) : "sin toma",
      " · pérdida al stop ~", isNum(loss) ? usd(loss) : DASH, " (límite ", usd(lim().max_loss_trade_usd), ")",
      " · ganancia/riesgo ", isNum(rr) ? fixed(rr, 2) : DASH);
    clear(out);
  }
  for (const c of [botSel, symSel, sideSel, stakeIn, levIn, stopIn, takeIn]) { c.addEventListener("input", sync); c.addEventListener("change", sync); }
  sizeBtn.addEventListener("click", () => {
    read();
    if (!f.stop_pct) { clear(out, el("div", { class: "note warn" }, "Poné un stop para calcular el monto.")); return; }
    const s = lim().max_loss_trade_usd / (Math.max(f.leverage, 1) * (f.stop_pct / 100 + (st.data.fee_roundtrip || 0)));
    stakeIn.value = String(Math.floor(Math.min(s, lim().max_stake_usd) * 100) / 100);
    sync();
  });

  async function send(payload) {
    clear(out, loading("Enviando a " + (payload.bot === "demo" ? "la demo de Bybit" : "el bot manual") + "…"));
    try {
      const r = await apiPost("/api/manual/open", payload, ctx.signal);
      clear(out, el("div", { class: "note ok" }, el("b", {}, "Enviada. "), "Operación #" + r.trade.trade_id + " " + payload.symbol + " " +
        (payload.side === "short" ? "corto" : "largo") + " a " + price(r.trade.open_rate) + ". Quedó en el registro."));
      onSent();
    } catch (e) {
      const blocks = e.body && e.body.check ? e.body.check.blocks : null;
      clear(out, blocks ? el("div", { class: "note bad" }, el("b", {}, "Bloqueada: "), blocks.join(" · ")) : errorBox(e, "la operación"));
    }
  }

  checkBtn.addEventListener("click", async () => {
    read();
    if (!isNum(f.stake) || f.stake <= 0) { clear(out, el("div", { class: "note warn" }, "Poné un monto.")); return; }
    const payload = { bot: f.bot, symbol: f.symbol, side: f.side, stake: f.stake, leverage: f.leverage,
      stop_pct: f.stop_pct, take_pct: f.take_pct, note: f.note };
    clear(out, loading("Revisando el riesgo…"));
    try {
      const c = await apiPost("/api/manual/check", payload, ctx.signal);
      const summary = el("p", {}, el("b", {}, (payload.side === "short" ? "Corto" : "Largo") + " " + payload.symbol), " en ",
        payload.bot === "demo" ? "la demo de Bybit" : "el bot manual (paper)", ": margen ", usd(payload.stake), " × ", payload.leverage,
        " = nocional ", usd(c.notional_usd), " · pérdida al stop ~", isNum(c.max_loss_usd) ? usd(c.max_loss_usd) : DASH,
        " · ganancia/riesgo ", isNum(c.reward_risk) ? fixed(c.reward_risk, 2) : DASH,
        " · hoy: ", int(c.day.trades), " de ", int(c.day.max_trades), " operaciones, ", usd(c.day.loss_used_usd), " de ", usd(c.day.max_loss_usd), " de pérdida al stop.");
      const warns = (c.warnings || []).map((w) => el("div", { class: "note warn small" }, w));
      if (!c.ok) {
        clear(out, el("div", { class: "note bad" }, el("b", {}, "No pasa la revisión de riesgo:"),
          el("ul", {}, c.blocks.map((b) => el("li", {}, b)))), summary, ...warns);
        return;
      }
      const yes = el("button", { class: "btn primary", type: "button" }, "Confirmar y enviar");
      const no = el("button", { class: "btn", type: "button" }, "Cancelar");
      yes.addEventListener("click", () => { yes.disabled = true; no.disabled = true; send(payload); });
      no.addEventListener("click", () => clear(out));
      clear(out, el("div", { class: "note ok" }, el("b", {}, "Pasa la revisión de riesgo. "), "Revisá y confirmá:"), summary, ...warns,
        el("div", { class: "row" }, yes, no));
    } catch (e) { const b = errorBox(e, "la revisión"); if (b) clear(out, b); }
  });

  sync();
  return card("Nueva operación manual", chip("paper / demo · nunca plata real", "info"),
    el("div", { class: "grid" },
      field("Destino", botSel), field("Par", symSel), field("Dirección", sideSel),
      field("Monto (US$ de margen)", stakeIn), field("Apalancamiento", levIn),
      field("Stop (% del precio)", stopIn), field("Toma de ganancia (%)", takeIn), field("Nota", noteIn)),
    preview,
    el("div", { class: "row", style: { marginTop: "8px" } }, sizeBtn, checkBtn),
    el("p", { class: "small muted" }, "Stop y toma los revisa el bot cada 15 s con el precio actual (no son órdenes en el exchange: en un salto el cierre puede quedar peor). " +
      "En la demo, mientras tu operación esté abierta la estrategia no puede entrar en ese par."),
    out);
}

// ------------------------------------------------------------------ operaciones de cada bot

function closeButton(ctx, bot, t, onDone) {
  const box = el("span", {});
  const ask = el("button", { class: "btn small", type: "button" }, "Cerrar");
  ask.addEventListener("click", () => {
    const yes = el("button", { class: "btn small primary", type: "button" }, "Sí, cerrar a mercado");
    const no = el("button", { class: "btn small", type: "button" }, "No");
    no.addEventListener("click", () => clear(box, ask));
    yes.addEventListener("click", async () => {
      yes.disabled = true; no.disabled = true;
      try {
        await apiPost("/api/manual/close", { bot: bot.key, trade_id: t.trade_id }, ctx.signal);
        clear(box, chip("cerrada", "ok")); onDone();
      } catch (e) { clear(box, chip("error", "bad", e.message), " ", ask); }
    });
    clear(box, yes, " ", no);
  });
  return clear(box, ask);
}

function botCard(ctx, b, onDone) {
  if (!b.api_ok) return card(b.label, chip("sin conexión", "bad"), el("p", { class: "muted small" }, b.error || "la API del bot no respondió"));
  const s = b.stats || {};
  const head = el("span", { class: "chips" }, chip(int(b.open.length) + " abiertas", b.open.length ? "info" : ""),
    chip(int(s.closed) + " cerradas · " + int(s.wins) + " ganadas", ""), chip("PnL " + usd(s.pnl), s.pnl >= 0 ? "ok" : "bad"));
  const openT = table([{ label: "#" }, { label: "Par" }, { label: "Dir." }, { label: "Apal.", cls: "num" }, { label: "Margen", cls: "num" },
    { label: "Entrada", cls: "num" }, { label: "Actual", cls: "num" }, { label: "Stop / toma" }, { label: "PnL", cls: "num" }, { label: "" }],
  b.open.map((t) => [int(t.trade_id), el("b", {}, t.symbol), dirChip(t.direction), fixed(t.leverage, 0) + "x", usd(t.stake),
    price(t.open_rate), price(t.current_rate),
    el("span", { class: "small" }, (t.stop_pct ? price(level(t.open_rate, t.stop_pct, t.direction, -1)) : "sin stop") + " / " +
      (t.take_pct ? price(level(t.open_rate, t.take_pct, t.direction, 1)) : "sin toma")),
    pnlSpan(t.pnl, t.pnl_ratio), closeButton(ctx, b, t, onDone)]), { empty: "Sin operaciones manuales abiertas." });
  const closedT = table([{ label: "Cierre" }, { label: "Par" }, { label: "Dir." }, { label: "Entrada → salida", cls: "num" }, { label: "Motivo" }, { label: "PnL", cls: "num" }],
    b.closed.slice(0, 20).map((t) => [when(t.close_ms), t.symbol, dirChip(t.direction), price(t.open_rate) + " → " + price(t.close_rate),
      EXIT[t.exit_reason] || t.exit_reason || DASH, pnlSpan(t.pnl, t.pnl_ratio)]), { empty: "Todavía no cerraste ninguna." });
  return card(b.label, head,
    b.balance && isNum(b.balance.total) ? el("p", { class: "small muted" }, "Saldo de la cuenta: " + usd(b.balance.total) +
      (b.shared ? " (compartido con la estrategia de la demo)" : " (billetera simulada propia)")) : null,
    b.shared && b.strategy_pairs.length ? el("p", { class: "small muted" }, "Pares con posición de la estrategia (no se pueden usar): " + b.strategy_pairs.join(", ")) : null,
    openT, el("h3", { class: "small" }, "Últimas cerradas"), closedT,
    s.closed > 0 && s.closed < 30 ? el("div", { class: "note small" }, "Muestra chica: con " + int(s.closed) + " operaciones el resultado no dice si hay ventaja.") : null);
}

// ------------------------------------------------------------------ limites editables

function limitsCard(ctx, st, onSaved) {
  const L = st.data.limits, labels = st.data.labels;
  const body = el("div", {});
  function view() {
    st.editingLimits = false;
    const edit = el("button", { class: "btn small", type: "button" }, "Editar límites");
    edit.addEventListener("click", form);
    clear(body, el("div", { class: "stats" }, Object.entries(L.limits).map(([k, v]) =>
      stat(labels[k] || k, typeof v === "boolean" ? (v ? "sí" : "no") : (k.includes("usd") ? usd(v) : k.includes("leverage") ? v + "x" : fixed(v, k === "min_reward_risk" ? 2 : 0))))),
    el("p", { class: "small muted" }, L.version ? "Versión " + L.version + " desde " + when(L.since_ms) + (L.note ? " · " + L.note : "") : "Valores por defecto (nunca se editaron)."),
    edit);
  }
  function form() {
    st.editingLimits = true;
    const inputs = {};
    const rows = Object.entries(L.limits).map(([k, v]) => {
      const inp = typeof v === "boolean" ? el("input", { type: "checkbox", checked: v }) : numIn(v, { min: "0" });
      if (k === "max_leverage_demo") inp.disabled = true;
      inputs[k] = inp;
      return field(labels[k] || k, inp);
    });
    const note = el("input", { type: "text", maxlength: "300", placeholder: "por qué cambian (queda guardado)" });
    const msg = el("div", { role: "status" });
    const save = el("button", { class: "btn primary", type: "button" }, "Guardar versión nueva");
    const cancel = el("button", { class: "btn", type: "button" }, "Cancelar");
    cancel.addEventListener("click", view);
    save.addEventListener("click", async () => {
      const changes = {};
      for (const [k, inp] of Object.entries(inputs)) {
        const v = inp.type === "checkbox" ? inp.checked : parseFloat(val(inp));
        if (v !== L.limits[k]) changes[k] = v;
      }
      if (!Object.keys(changes).length) { clear(msg, el("div", { class: "note warn" }, "No cambiaste nada.")); return; }
      save.disabled = true;
      try {
        await apiPost("/api/manual/limits", { changes, note: val(note).trim() }, ctx.signal);
        st.editingLimits = false; onSaved();
      } catch (e) { save.disabled = false; clear(msg, errorBox(e, "los límites")); }
    });
    clear(body, el("div", { class: "grid" }, rows), field("Nota", note), el("div", { class: "row", style: { marginTop: "8px" } }, save, cancel), msg,
      el("p", { class: "small muted" }, "Cada cambio queda como una versión nueva con fecha; cada operación guarda con qué límites pasó. El apalancamiento de la demo queda fijo en 1x (la estrategia de esa cuenta opera sin apalancamiento)."));
  }
  view();
  return card("Límites de riesgo", "editables · se aplican a las dos cuentas", body);
}

// ------------------------------------------------------------------ registro

const ACTION_TEXT = (a) => {
  const p = a.params || {};
  if (a.action === "abrir") return [p.side === "short" ? "corto" : "largo", p.symbol, "margen " + usd(p.stake), (p.leverage || 1) + "x",
    p.stop_pct ? "stop " + p.stop_pct + " %" : "sin stop", p.take_pct ? "toma " + p.take_pct + " %" : null].filter(Boolean).join(" · ");
  if (a.action === "cerrar") return "operación #" + p.trade_id;
  if (a.action === "editar limites") return Object.entries((p.cambios || {})).map(([k, [o, n]]) => k + ": " + o + " → " + n).join(" · ");
  return "";
};

export function actionsTable(items, empty = "Sin acciones todavía.") {
  return table([{ label: "Cuándo" }, { label: "Acción" }, { label: "Sobre" }, { label: "Estado" }, { label: "Detalle" }],
    items.map((a) => [when(a.ts_ms, true), el("b", {}, a.action), a.target || DASH, stChip(a.status),
      el("span", { class: "small" }, ACTION_TEXT(a), a.detail ? el("div", { class: "muted" }, a.detail) : null,
        a.params && a.params.note ? el("div", { class: "muted" }, "nota: " + a.params.note) : null)]), { empty, scroll: true });
}

// ------------------------------------------------------------------ montaje

/** Sección completa dentro de la vista de Paper trading. */
export async function mountManual(root, ctx) {
  const st = { data: null, editingLimits: false };
  const formBox = el("div", {}, loading("Cargando operaciones manuales…"));
  const botsBox = el("div", { class: "grid two" });
  const limitsBox = el("div", {});
  const logBox = el("div", {});
  clear(root, tabs("paper-manual", [
    { id: "orden", label: "Nueva orden", nodes: [formBox] },
    { id: "bots", label: "Bots y posiciones", nodes: [botsBox] },
    { id: "limites", label: "Límites de riesgo", nodes: [limitsBox] },
    { id: "registro", label: "Registro", nodes: [logBox] },
  ]));
  async function load(first = false) {
    try {
      st.data = await api("/api/manual", null, ctx.signal);
    } catch (e) { const b = errorBox(e, "las operaciones manuales"); if (b) clear(formBox, b); return; }
    if (first) clear(formBox, orderForm(ctx, st, () => load()), el("p", { class: "small muted" }, st.data.nota));
    clear(botsBox, ...st.data.bots.map((b) => botCard(ctx, b, () => load())));
    if (!st.editingLimits) clear(limitsBox, limitsCard(ctx, st, () => load()));
    clear(logBox, card("Registro de acciones", "abrir, cerrar y editar límites · aceptadas, rechazadas y con error", actionsTable(st.data.actions)));
  }
  await load(true);
  ctx.every(15000, () => load());
}
