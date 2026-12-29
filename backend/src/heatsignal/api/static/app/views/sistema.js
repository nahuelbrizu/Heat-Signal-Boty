// Sistema (/api/system): version, uptime, RAM, tamaños de bases, disco, backups, errores recientes y configuracion.
// Se refresca cada 45 s mientras la vista esta abierta.
import { el, clear, api, errorBox, when, ago, int, dur, bytes, card, table, pageHead, loading, chip, kv, stat, isNum, prose, tabs } from "../core.js";
import { storageCard } from "../storage-ui.js";

const DB_LABEL = { eval: "Evaluación (estrategias, hipótesis, ciclos)", history: "Historia (barras, liquidaciones, noticias)", checkpoints: "Checkpoints del grafo", lab_summary: "Resumen del laboratorio", freqtrade: "Freqtrade dry-run (paper trading, solo lectura)", paper_summary: "Comparación paper vs backtest (publicada desde la PC)" };

// Retraso del event loop (tarea que duerme 1 s y mide cuanto tardo), executors, endpoints pesados y RSS/swap.
// Con swap > 0 o p99 > 500 ms la ingesta se atrasa: los WS de OKX/Hyperliquid se cortan por "socket zombie".
function runtimeCard(rt) {
  if (!rt) return null;
  const lag = rt.loop_lag || {}, mem = rt.memory || {}, ex = rt.executors || {}, ep = rt.endpoints || {};
  const ms = (x) => isNum(x) ? (x >= 1000 ? (x / 1000).toFixed(1) + " s" : Math.round(x) + " ms") : "—";
  const lagCls = (x) => !isNum(x) ? "" : x >= 1000 ? "bad-t" : x >= 200 ? "warn-t" : "";
  const exRow = (name, e) => e ? [name, int(e.active) + " / " + int(e.max_workers), int(e.queued), int(e.max_active), ms(e.queue_wait && e.queue_wait.p99_ms), ms(e.run && e.run.p99_ms)] : null;
  const mins = (rt.loop_lag_by_minute || []).slice(-10).reverse();
  return el("div", { class: "grid two" },
    card("Event loop", "una tarea duerme 1 s y mide el atraso real; resumen por minuto en el log de health",
      el("div", { class: "stats" },
        stat("Atraso p50", el("span", { class: lagCls(lag.p50_ms) }, ms(lag.p50_ms)), "últimos " + int(lag.window_s) + " s"),
        stat("Atraso p99", el("span", { class: lagCls(lag.p99_ms) }, ms(lag.p99_ms)), "máx " + ms(lag.max_ms)),
        stat("Atraso máx desde el arranque", el("span", { class: lagCls(lag.max_since_start_ms) }, ms(lag.max_since_start_ms)), ""),
        stat("Swap del proceso", el("span", { class: (mem.swap_bytes || 0) > 50 * 2 ** 20 ? "bad-t" : "" }, isNum(mem.swap_bytes) ? bytes(mem.swap_bytes) : "—"), "RSS " + (isNum(mem.rss_bytes) ? bytes(mem.rss_bytes) : "—") + " · tope del servicio 700 MB")),
      mins.length ? table([{ label: "Minuto" }, { label: "p50", cls: "n" }, { label: "p99", cls: "n" }, { label: "Máx", cls: "n" }, { label: "RSS", cls: "n" }, { label: "Swap", cls: "n" }],
        mins.map((m) => [when(m.ts_ms), ms(m.p50_ms), { v: ms(m.p99_ms), cls: "n " + lagCls(m.p99_ms) }, { v: ms(m.max_ms), cls: "n " + lagCls(m.max_ms) },
          isNum(m.rss_mb) ? m.rss_mb + " MB" : "—", isNum(m.swap_mb) ? m.swap_mb + " MB" : "—"]), { label: "Atraso por minuto" }) : null),
    card("Executors y endpoints pesados", "default = asyncio.to_thread y DNS; pesado = contexto 1h, features, sesiones, macro",
      table([{ label: "Executor" }, { label: "Activos", cls: "n" }, { label: "En cola", cls: "n" }, { label: "Máx activos", cls: "n" }, { label: "Espera p99", cls: "n" }, { label: "Duración p99", cls: "n" }],
        [exRow("default", ex.default), exRow("pesado", ex.heavy)].filter(Boolean), { label: "Executors" }),
      table([{ label: "Endpoint" }, { label: "Pedidos", cls: "n" }, { label: "p50", cls: "n" }, { label: "p99", cls: "n" }, { label: "Máx", cls: "n" }],
        Object.entries(ep).map(([k, x]) => [el("span", { class: "mono small" }, k), int(x.n), ms(x.p50_ms), ms(x.p99_ms), ms(x.max_ms)]), { label: "Endpoints" })));
}

// LLM: si esta llamando y, si no, por que. El dato que importa son las llamadas por dia: un dia habil en cero
// es un ciclo perdido, y eso no se nota mirando el estado del ultimo ciclo (un sabado "no_llm" es lo normal).
const LLM_CHIP = { ok: ["ok", "funcionando"], pausado: ["warn", "en pausa"], enfriamiento: ["warn", "en enfriamiento"],
  cortado: ["bad", "cortado"], sin_key: ["bad", "sin key"], key_rechazada: ["bad", "key rechazada"],
  fallando: ["bad", "fallando"], apagado: ["warn", "apagado"] };
// Estado de cada key contra su proveedor (agents/llm_probe.py). "ok" dice que la key autentica, no que haya credito.
const KEY_CHIP = { ok: ["ok", "acepta"], rechazada: ["bad", "rechaza"], sin_key: ["warn", "no cargada"],
  sin_respuesta: ["warn", "sin respuesta"] };

function keysTable(l) {
  const pr = (l.probe && l.probe.providers) || null;
  if (!pr) return el("p", { class: "small muted" }, l.probe && l.probe.error
    ? "No se pudo probar las keys: " + l.probe.error
    : "Probando las keys contra cada proveedor… aparece en el próximo refresco.");
  return el("div", {},
    table([{ label: "Proveedor" }, { label: "Key" }, { label: "HTTP", cls: "n" }, { label: "Respuesta" }],
      Object.entries(pr).map(([n, x]) => {
        const [cls, txt] = KEY_CHIP[x.estado] || ["warn", x.estado || "—"];
        return [n, chip(txt, cls), { v: x.http == null ? "—" : String(x.http), cls: "n" }, { v: prose(x.detalle || ""), cls: "wrap" }];
      }), { label: "Keys" }),
    el("p", { class: "small muted", style: { marginTop: "6px" } },
      "Se consulta el listado de modelos de cada proveedor, que no gasta tokens. Un «acepta» dice que la key es "
      + "válida, no que quede crédito: eso se ve recién cuando corre una llamada. Medido hace "
      + dur(l.probe.age_s) + "."));
}

function llmCard(l, ctx) {
  if (!l) return null;
  const v = l.verdict || {}, b = l.budget || {}, lc = l.last_call, cyc = l.last_cycle;
  const [cls, txt] = LLM_CHIP[v.estado] || ["warn", v.estado || "—"];
  const dias = l.by_day || [];
  const gasto = isNum(b.spent_usd) && isNum(b.limit_usd)
    ? "US$" + b.spent_usd.toFixed(2) + " de US$" + b.limit_usd.toFixed(2) : "—";
  const pct = isNum(b.spent_usd) && b.limit_usd ? b.spent_usd / b.limit_usd : 0;
  return card("LLM del grafo", chip(txt, cls),
    el("p", { class: v.estado === "ok" ? "note" : v.estado === "cortado" || v.estado === "sin_key" ? "note bad" : "note warn" },
      prose(v.detalle || "")),
    el("div", { class: "stats" },
      stat("Última llamada", lc ? ago(lc.ts_ms) : "nunca",
        lc ? (lc.model || "—") + " · " + (lc.source || "—") : "no hay gasto anotado",
        lc && lc.age_s > 3 * 86400 ? "bad-t" : ""),
      stat("Días hábiles seguidos sin llamar", int(l.dias_sin_llamar), "hasta hoy; el historial, en la tabla",
        l.dias_sin_llamar ? "bad-t" : ""),
      stat("Gasto de la semana", gasto, "desde el lunes 00:00 UTC · días " + (b.days || "—"),
        pct >= 1 ? "bad-t" : pct >= 0.8 ? "warn-t" : ""),
      stat("Proveedores", (l.providers || []).join(" → ") || "—",
        "key Anthropic " + (l.keys && l.keys.anthropic ? "cargada" : "NO cargada")
        + " · Gemini " + (l.keys && l.keys.google ? "cargada" : "NO cargada")
        + ((l.keys_rechazadas || []).length ? " · rechazadas: " + l.keys_rechazadas.join(", ") : ""),
        (l.keys_rechazadas || []).length || (l.keys && !l.keys.anthropic && !l.keys.google) ? "bad-t" : "")),
    dias.length ? table([{ label: "Día (UTC)" }, { label: "Llamadas", cls: "n" }, { label: "Gasto", cls: "n" }, { label: "" }],
      dias.slice().reverse().map((d) => {
        const falta = d.llm_day && !d.today && !d.calls;
        return [el("span", { class: falta ? "bad-t" : d.llm_day ? "" : "muted" }, d.day + " " + d.weekday),
          { v: int(d.calls), cls: "n " + (falta ? "bad-t" : "") },
          { v: d.cost_usd ? "US$" + d.cost_usd.toFixed(4) : "—", cls: "n" },
          d.today ? chip("hoy", "") : falta ? chip("ciclo perdido", "bad") : d.llm_day ? "" : el("span", { class: "muted small" }, "fin de semana")];
      }), { label: "Llamadas por día" }) : null,
    Object.keys(l.cooldowns || {}).length
      ? table([{ label: "Modelo en enfriamiento" }, { label: "Motivo" }, { label: "Vuelve en", cls: "n" }],
        Object.entries(l.cooldowns).map(([m, x]) => [el("span", { class: "mono small" }, m), prose(x.motivo || ""), dur(x.segundos)]),
        { label: "Enfriamientos" })
      : null,
    (l.errores || []).length
      ? el("div", { style: { marginTop: "10px" } },
        el("h3", { style: { marginBottom: "6px" } }, "Ciclos que murieron por el LLM"),
        table([{ label: "Causa" }, { label: "Veces", cls: "n" }, { label: "Última" }, { label: "Ciclo" }, { label: "Error" }],
          l.errores.map((e) => [e.causa, { v: int(e.n), cls: "n" },
            el("span", { title: when(e.ultimo_ms, true) }, ago(e.ultimo_ms)),
            el("a", { href: ctx.href("ciclos", [e.run_id]) }, e.run_id),
            { v: prose(e.detalle || ""), cls: "wrap" }]), { label: "Errores del LLM" }),
        el("p", { class: "small muted", style: { marginTop: "6px" } },
          "Una llamada que falla no anota gasto, así que esos días figuran con 0 llamadas igual que si no se "
          + "hubiera intentado. Por eso se miran acá y no en la tabla de arriba."))
      : null,
    keysTable(l),
    cyc ? el("p", { class: "small muted", style: { marginTop: "8px" } },
      "Último ciclo " + cyc.status + " hace " + dur(cyc.age_s) + (cyc.detail ? ": " + cyc.detail : "")) : null,
    l.error ? el("p", { class: "small bad-t" }, prose(l.error)) : null);
}

// Salud de servicios y bots (ops/salud.py). Un episodio por problema: se abre cuando aparece y se cierra solo.
const SEV = { caido: ["bad", "caído"], trabado: ["bad", "trabado"], degradado: ["warn", "degradado"] };

function saludCard(sa) {
  if (!sa) return null;
  if (!sa.vigilando) return card("Servicios y bots", chip("sin vigilancia", "warn"),
    el("p", { class: "note warn" }, prose("Nadie está revisando los servicios: " + (sa.motivo || "") + ". "
      + "Hasta que corra, una caída no se va a avisar sola.")));
  const ab = sa.abiertos || [], rec = (sa.recientes || []).filter((r) => r.cerrado_ms);
  const [cls, txt] = ab.length ? (SEV[sa.peor] || ["bad", sa.peor]) : ["ok", "todo bien"];
  return card("Servicios y bots", chip(ab.length ? ab.length + " con problemas · " + txt : txt, cls),
    ab.length
      ? table([{ label: "Unidad" }, { label: "Estado" }, { label: "Desde" }, { label: "Detalle" }],
        ab.map((p) => {
          const [c, t] = SEV[p.severidad] || ["warn", p.severidad];
          return [el("span", { class: "mono small" }, p.unidad.replace(/\.service$/, "")), chip(t, c),
            ago(p.abierto_ms), { v: prose(p.que + (p.detalle ? " — " + p.detalle : "")), cls: "wrap" }];
        }), { label: "Problemas abiertos" })
      : el("p", { class: "note" }, "Ningún servicio ni bot con problemas."),
    sa.ultima_revision_ms || sa.db_modificada_ms
      ? el("p", { class: "small muted", style: { marginTop: "8px" } },
        "Última revisión " + ago(sa.ultima_revision_ms || sa.db_modificada_ms) + " · se revisa cada 5 min.") : null,
    rec.length ? el("details", { style: { marginTop: "8px" } }, el("summary", { class: "small muted" },
      "Ya resueltos (" + rec.length + ")"),
      table([{ label: "Unidad" }, { label: "Qué pasó" }, { label: "Empezó" }, { label: "Duró" }],
        rec.map((r) => [el("span", { class: "mono small" }, r.unidad.replace(/\.service$/, "")), r.que,
          when(r.abierto_ms), dur((r.cerrado_ms - r.abierto_ms) / 1000)]), { label: "Resueltos" })) : null);
}

export async function mount(root, ctx) {
  const body = el("div", {}, loading()), storeBox = el("div");
  clear(root, pageHead("Sistema", "Operación del proceso de ingesta en la VM (solo lectura)."), tabs("sistema", [
    { id: "estado", label: "Estado y errores", nodes: [body] },
    { id: "almacenamiento", label: "Almacenamiento", nodes: [storeBox] },
  ]));

  async function load() {
    try { render(await api("/api/system", null, ctx.signal)); }
    catch (e) { const b = errorBox(e, "el estado del sistema"); if (b) clear(body, b); }
    try { clear(storeBox, storageCard(await api("/api/history/storage", null, ctx.signal))); }
    catch (e) { if (e && e.status === 503) clear(storeBox); else { const b = errorBox(e, "el almacenamiento"); if (b) clear(storeBox, b); } }
  }

  function render(s) {
    const v = s.version || {}, dk = s.disk, ex = s.export, er = s.errors || {};
    const used = dk ? 1 - dk.free_bytes / dk.total_bytes : null;
    const dbs = Object.entries(s.databases || {}).filter(([, x]) => x && typeof x === "object");
    const nErr = (er.cycles || []).length + Object.keys(er.news_feeds || {}).length + (er.workers_down || []).length + (er.recorder_write_errors ? 1 : 0) + (er.memory_evicted_by_cap ? 1 : 0);
    clear(body,
      el("div", { class: "stats" },
        stat("Uptime", dur(s.uptime_s), "desde " + new Date(s.started_ms).toLocaleString("es-AR")),
        stat("RAM (RSS)", bytes(s.rss_bytes), "pid " + s.pid + " · Python " + s.python),
        stat("Versión", el("span", { class: "mono" }, (v.commit || "—").slice(0, 10)), (v.branch || v.source || "") + (v.source_mtime_ms ? " · código del " + new Date(v.source_mtime_ms).toLocaleDateString("es-AR") : "")),
        stat("Disco libre", dk ? bytes(dk.free_bytes) : "—", dk ? "de " + bytes(dk.total_bytes) + " · " + (isNum(dk.used_pct) ? dk.used_pct : Math.round(used * 100)) + " % usado" + (isNum(dk.threshold_pct) ? " · archiva a Drive al " + dk.threshold_pct + " %" : "") : "",
          dk && isNum(dk.used_pct) && isNum(dk.threshold_pct) ? (dk.used_pct >= dk.threshold_pct ? "bad-t" : dk.used_pct >= dk.threshold_pct - 5 ? "warn-t" : "") : used !== null && used > 0.85 ? "bad-t" : ""),
        stat("Último backup", ex && ex.last_upload && ex.last_upload.ts_ms ? ago(ex.last_upload.ts_ms) : "nunca", ex && ex.last_upload && ex.last_upload.remote ? "a " + ex.last_upload.remote : ""),
        stat("Build del panel", el("span", { class: "mono" }, s.build), "cambia con cada reinicio: la página se recarga sola")),
      saludCard(s.salud),
      llmCard(s.llm, ctx),
      card("Errores recientes", nErr ? chip(nErr + " fuentes con problemas", "bad") : chip("sin errores", "ok"),
        nErr ? el("div", { class: "stack" },
          (er.workers_down || []).length ? el("div", { class: "note bad" }, "Exchanges sin datos: " + er.workers_down.join(", ")) : null,
          Object.keys(er.news_feeds || {}).length ? table([{ label: "Feed de noticias" }, { label: "Error" }], Object.entries(er.news_feeds).map(([k, x]) => [k, prose(x)]), { label: "Feeds con error" }) : null,
          er.recorder_write_errors ? el("div", { class: "note bad" }, "El grabador tuvo " + int(er.recorder_write_errors) + " errores de escritura.") : null,
          er.memory_evicted_by_cap ? el("div", { class: "note warn" }, "La ventana en memoria expulsó " + int(er.memory_evicted_by_cap) + " eventos por tope.") : null,
          (er.cycles || []).length ? el("div", {}, el("h3", { style: { marginBottom: "6px" } }, "Ciclos con error (últimos 10)"),
            table([{ label: "Hora" }, { label: "Ciclo" }, { label: "Detalle" }], er.cycles.map((c) => [when(c.ts_ms), el("a", { href: ctx.href("ciclos", [c.run_id]) }, c.run_id), { v: prose(c.detail || ""), cls: "wrap" }]), { label: "Ciclos con error" })) : null)
          : el("p", { class: "muted" }, "Ningún error registrado.")),
      runtimeCard(s.runtime),
      el("div", { class: "grid two" },
        card("Bases de datos y archivos", "incluye -wal/-shm de SQLite",
          table([{ label: "Base" }, { label: "Ruta" }, { label: "Tamaño", cls: "n" }, { label: "Modificada" }],
            dbs.map(([k, x]) => [DB_LABEL[k] || k, el("span", { class: "mono small" }, x.path || "—"),
              x.exists === false ? chip("no existe", "warn") : bytes(x.size_bytes), x.modified_ms ? ago(x.modified_ms) : "—"]), { label: "Bases" }),
          isNum(s.databases && s.databases.lab_details) ? el("p", { class: "small muted", style: { marginTop: "6px" } }, int(s.databases.lab_details) + " detalles del laboratorio publicados.") : null),
        card("Exportación y respaldo", "",
          ex ? kv([["Último día exportado", ex.last_export_day || "—"], ["Días exportados", int(ex.export_days)],
            ["Última subida", ex.last_upload && ex.last_upload.ts_ms ? when(ex.last_upload.ts_ms) : "nunca"], ["Destino", ex.last_upload ? (ex.last_upload.remote || "—") + " " + (ex.last_upload.dir || "") : "—"],
            ex.last_upload && ex.last_upload.error ? ["Error", el("span", { class: "bad-t" }, ex.last_upload.error)] : null])
            : el("p", { class: "empty" }, "Grabación apagada: no hay exportación."),
          el("p", { class: "small muted", style: { marginTop: "8px" } }, "Todos los días 00:20 UTC: .csv.gz por día en la VM y copia con rclone."))),
      el("div", { class: "grid two" },
        card("Configuración", "", kv(Object.entries(s.config || {}).map(([k, x]) => [k, el("span", { class: "mono small" }, Array.isArray(x) ? x.join(", ") : String(x))]))),
        card("Ajustes", "", kv(Object.entries(s.settings || {}).map(([k, x]) => [k, el("span", { class: "mono small" },
          x && typeof x === "object" ? Object.entries(x).map(([a, b]) => a + "=" + (isNum(b) && k === "retention_s" ? dur(b) : b)).join(" · ") : String(x))])))),
      card("Versión", "", kv([["Commit", el("span", { class: "mono small" }, v.commit || "—")], ["Origen", v.source || "—"], ["Rama", v.branch || "—"],
        ["Código más nuevo", v.source_mtime_ms ? when(v.source_mtime_ms) : "—"], ["Ahora (servidor)", when(s.now_ms, true)]])),
    );
  }
  await load();
  ctx.every(45000, load);
  return { refresh: load };
}
