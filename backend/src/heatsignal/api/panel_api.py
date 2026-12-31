"""
API de solo lectura del panel interno, pensada para una single page que la consume por partes.

Contrato completo con ejemplos de respuesta: `api/API.md`. Resumen de rutas en el docstring de `api/panel.py`.

Convenciones:
  - Todo es GET y de solo lectura, salvo dos acciones POST ("Analizar ahora" y la cola del laboratorio), que
    exigen el header `X-HeatSignal-Action: 1` (403 sin el: una pagina de otro origen no puede mandarlo sin un
    preflight CORS que el panel no acepta), `Content-Type: application/json` (415) y cuerpo <= 4 KB (413).
  - Listas paginadas: `{"total", "limit", "offset", "items": [...]}`; `total` = cuantos cumplen el filtro.
  - Tiempos: cada instante va dos veces, `*_ms` (epoch ms UTC) y su ISO 8601 UTC (`*_at` o `t`).
  - Parametros de tiempo (`since`, `until`): epoch ms (solo digitos) o ISO 8601 (`2026-10-17T00:00:00Z`;
    sin zona se toma UTC). Intervalos semiabiertos [since, until).
  - Errores: 422 si un parametro no tiene el tipo/rango esperado (lo valida FastAPI), 400 si el valor es
    valido como tipo pero no tiene sentido (fecha ilegible, rango demasiado grande), 404 si no existe,
    503 si la parte del sistema que lo provee esta apagada. Cuerpo: `{"detail": "mensaje en espanol"}`.

Hilos: los endpoints corren en el event loop (las conexiones SQLite de evaluacion y la ventana en memoria no
son thread-safe). Lo que puede escanear mucho (base historica y checkpoints del grafo) corre en
`asyncio.to_thread` con una conexion de solo lectura nueva, abierta y cerrada en ese hilo.

Importante: este modulo corre en la VM (sin pandas). No importar nada de `heatsignal.lab`.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import sys
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, Path as PathParam, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..ingestion.loop_monitor import run_heavy
from ..features.gaps import gap_classes
from ..news.feeds import FEED_KIND
from ..news.rss import TOPIC_LABEL, classify_topics
from ..schema.hypotheses import HypothesisStatus

if TYPE_CHECKING:  # pragma: no cover
    from .panel import PanelContext

# ---- limites (acotan memoria y tiempo de cada consulta) ----------------------------------------------
MAX_PAGE = 500  # filas por pagina en hipotesis / ciclos
MAX_NEWS_PAGE = 200
NEWS_TOPIC_SCAN = 5000  # filas recientes que se revisan al filtrar por tema (el tema se calcula, no esta en la base)
MAX_LIQ_PAGE = 1000
MAX_OFFSET = 100_000
MAX_BARS = 5000  # barras por exchange en /api/history/bars
DEFAULT_BARS = 500
TF_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000}
EXCHANGE_PRIORITY = ("binance", "bybit", "okx", "hyperliquid")  # referencia de precio en `combine=true`
LAB_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}$")  # = lab.publish.SAFE_ID (sin importar heatsignal.lab)
RESEARCH_RUN_ID = re.compile(r"^drun_[A-Za-z0-9]{1,80}$")  # deployment run de Managed Agents (research/managed.py)
RUN_ID = re.compile(r"^[A-Za-z0-9._:-]{1,120}$")
WEEK_ID = re.compile(r"^\d{4}-W\d{2}$")  # = paper.weekly.WEEK_RE
SUMMARY_TTL_S = 10.0
CHECKPOINT_TIMEOUT_S = 15.0
COLD_TIMEOUT_S = 120.0  # lectura fria (Drive): mas que esto -> 503 (lo bajado queda en cache para el reintento)
MAX_COLD_FILES = 120    # archivos frios por consulta (~4 meses de dias): acota descarga, disco y memoria
COLD_NOTE = "parte del rango vino de Drive (archivado): la primera consulta puede tardar; despues sale del cache"
CALIBRATION_BINS = 10

# ---- acciones (POST) ------------------------------------------------------------------------------
ACTION_HEADER = "x-heatsignal-action"  # exigido en todo POST: una pagina de otro origen no puede mandarlo
MAX_BODY_BYTES = 4096                  # sin preflight CORS aceptado (el panel no responde CORS)
ANALYZE_COOLDOWN_S = 300.0             # como maximo 1 analisis manual cada 5 min por simbolo
ANALYZE_BUSY_RETRY_S = 60              # sugerencia de reintento si ya hay uno en curso
MAX_ANALYZE_JOBS = 100                 # trabajos recordados en memoria (los viejos se leen del cycle_log)
MAX_PENDING_LAB_REQUESTS = 10
LAB_REQUEST_ID = re.compile(r"^[0-9a-f]{32}$")


class AnalyzeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(min_length=1, max_length=30)


class LabRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    strategy_ids: list[str] = Field(min_length=1, max_length=20)
    symbols: list[str] = Field(min_length=1, max_length=10)
    note: str = Field("", max_length=500)


class LabCancelBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str = Field(min_length=3, max_length=500)


class LabResendBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    strategy_ids: list[str] | None = Field(None, min_length=1, max_length=20)  # None = las mismas
    symbols: list[str] | None = Field(None, min_length=1, max_length=10)
    note: str = Field(min_length=3, max_length=450)


class PaperbotEnrollBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    strategy_ids: list[str] = Field(min_length=1, max_length=10)
    note: str = Field("", max_length=300)


class AlertActionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["enviada", "descartada"]


class AlertAutoBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    strategy_id: str = Field(min_length=1, max_length=100)
    enabled: bool


ALERT_ID = re.compile(r"^[0-9a-f]{16}$")


async def action_body(request: Request, model: type[BaseModel]) -> Any:
    """Valida un POST de accion: header propio (403), JSON (415), tamano (413), forma (400/422)."""
    if request.headers.get(ACTION_HEADER) != "1":
        raise HTTPException(status_code=403, detail="falta el header X-HeatSignal-Action: 1")
    if not request.headers.get("content-type", "").split(";")[0].strip().lower() == "application/json":
        raise HTTPException(status_code=415, detail="el cuerpo tiene que ser application/json")
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail=f"cuerpo demasiado grande (maximo {MAX_BODY_BYTES} bytes)")
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail=f"cuerpo demasiado grande (maximo {MAX_BODY_BYTES} bytes)")
    try:
        data = json.loads(body or b"null")
    except ValueError:
        raise HTTPException(status_code=400, detail="JSON invalido") from None
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors(include_url=False, include_context=False)) from None


def binance_symbol(raw: str) -> str:
    """'xrp-usdt' -> 'XRPUSDT' (formato del laboratorio y de HEATSIGNAL_SYMBOLS)."""
    return internal_symbol(raw).replace("-", "")


def lab_request_json(r: dict[str, Any], events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    out = {**r, "created_at": iso(r["created_ms"]), "status_at": iso(r["status_ms"]),
           "result_url": f"/api/lab/requests/{r['request_id']}/result" if r["status"] == "done" else None}
    if events is not None:
        out["events"] = [{**e, "ts_at": iso(e["ts_ms"])} for e in events]
    return out


# ---- utilidades -----------------------------------------------------------------------------------

def iso(ms: int | float | None) -> str | None:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def to_ms(dt: datetime | None) -> int | None:
    return None if dt is None else int(dt.timestamp() * 1000)


def now_ms() -> int:
    return int(time.time() * 1000)


def parse_time_ms(value: str | None, name: str) -> int | None:
    """`since`/`until`: epoch ms (solo digitos) o ISO 8601 (sin zona = UTC). 400 si no se entiende."""
    if value is None or value == "":
        return None
    v = value.strip()
    if re.fullmatch(r"-?\d{1,16}", v):
        return int(v)
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{name} invalido: {value!r} (usar epoch ms o ISO 8601)") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def time_range(since: str | None, until: str | None) -> tuple[int | None, int | None]:
    a, b = parse_time_ms(since, "since"), parse_time_ms(until, "until")
    if a is not None and b is not None and a >= b:
        raise HTTPException(status_code=400, detail="since debe ser anterior a until")
    return a, b


def internal_symbol(raw: str) -> str:
    """'SOLUSDT' / 'sol-usdt' / 'SOL/USDT' -> 'SOL-USDT' (formato interno de eventos e hipotesis)."""
    s = raw.strip().upper().replace("/", "-").replace("_", "-")
    if not re.fullmatch(r"[A-Z0-9]{1,20}(-[A-Z0-9]{2,10})?", s):
        raise HTTPException(status_code=400, detail=f"simbolo invalido: {raw!r}")
    if "-" in s:
        return s
    for quote in ("USDT", "USDC", "USD"):
        if s.endswith(quote) and len(s) > len(quote):
            return f"{s[:-len(quote)]}-{quote}"
    return s


def base_asset(raw: str) -> str:
    """'XRP' / 'XRPUSDT' / 'XRP-USDT' -> 'XRP' (las noticias se etiquetan por activo base)."""
    return internal_symbol(raw).split("-", 1)[0]


def page(total: int, limit: int, offset: int, items: list[Any], **extra: Any) -> dict[str, Any]:
    return {"total": total, "limit": limit, "offset": offset, "items": items, **extra}


def wilson(k: int, n: int, z: float = 1.959964) -> list[float] | None:
    from .panel import wilson as _w

    return _w(k, n, z)


_CACHE: dict[tuple[str, int], tuple[float, Any]] = {}


def cached(name: str, owner: Any, ttl_s: float, fn: Callable[[], Any]) -> tuple[float, Any]:
    """Cache corto en memoria por (nombre, objeto). Devuelve (momento del calculo, valor)."""
    key = (name, id(owner))
    hit = _CACHE.get(key)
    if hit is None or time.time() - hit[0] > ttl_s:
        hit = (time.time(), fn())
        _CACHE[key] = hit
    return hit


def ro_query(db_path: Path, fn: Callable[[Any], Any]) -> Any:
    """Corre `fn(conn)` con una conexion de solo lectura a la base historica (llamar via to_thread)."""
    from ..history.store import open_readonly

    conn = open_readonly(db_path)
    try:
        return fn(conn)
    finally:
        conn.close()


# ---- vistas ---------------------------------------------------------------------------------------

def hypothesis_json(rec: Any, now: datetime | None = None) -> dict[str, Any]:
    """Una hipotesis + su resolucion, plana (comoda para tablas)."""
    h, res, met = rec.hypothesis, rec.resolution, rec.metrics
    now = now or datetime.now(timezone.utc)
    due = h.created_at + timedelta(seconds=h.horizon_s)
    real_move = None
    if res is not None and res.exit_price is not None:
        real_move = float((res.exit_price / h.entry_reference_price - 1) * 100)
    return {
        "hypothesis_id": str(h.hypothesis_id),
        "strategy_id": str(h.strategy_id),
        "run_id": h.run_id,
        "symbol": h.symbol,
        "direction": h.direction.value,
        "confidence": h.confidence_score,
        "entry_price": float(h.entry_reference_price),
        "entry": str(h.entry_reference_price),
        "horizon_s": h.horizon_s,
        "atr_normalized_trigger": h.atr_normalized_trigger,
        "heatmap_model_id": h.heatmap_model_id,
        "rationale": h.rationale,
        "created_at": h.created_at.isoformat(),
        "created_ms": to_ms(h.created_at),
        "due_at": due.isoformat(),
        "due_ms": to_ms(due),
        "status": rec.status.value,
        "overdue": res is None and due <= now,  # vencida, esperando al job de resolucion
        "resolved_at": None if res is None else res.resolved_at.isoformat(),
        "resolved_ms": None if res is None else to_ms(res.resolved_at),
        "exit_price": None if res is None or res.exit_price is None else float(res.exit_price),
        "exit": None if res is None or res.exit_price is None else str(res.exit_price),
        "exit_price_at": None if met is None or met.exit_price_ts is None else met.exit_price_ts.isoformat(),
        "win": None if res is None else res.win,
        "pnl_pct": None if res is None else res.pnl_pct,  # neto de costos
        "gross_pnl_pct": None if met is None else met.gross_pnl_pct,
        "cost_bps": None if met is None else met.cost_bps,
        "real_move_pct": real_move,  # cuanto se movio el precio (sin importar la direccion)
        "benchmark_pnl_pct": None if met is None else met.benchmark_pnl_pct,  # buy & hold en la misma ventana
        "alpha_pct": None if met is None else met.alpha_pct,
        # contexto multi-temporalidad (None en las hipotesis previas al 2026-10-18)
        "timeframe": h.timeframe,
        "horizon_bars": h.horizon_bars,
        "daily_trend": h.daily_trend,
        "trend_alignment": h.trend_alignment,
        "htf_model_id": h.htf_model_id,
        "htf_snapshot": h.htf_snapshot,
        "session": h.session,
        "session_day": h.session_day,
    }


def exit_rule(h: Any) -> dict[str, Any]:
    """Regla de salida de una hipotesis del grafo: siempre por tiempo (pre-registrada asi; sin stop ni objetivo)."""
    from ..lab.exits import HYPOTHESIS_EXIT

    hs = int(h.horizon_s)
    if h.timeframe in ("1h", "2h", "4h") and h.horizon_bars:
        txt = f"por tiempo: {h.horizon_bars} vela{'s' if h.horizon_bars != 1 else ''} de {h.timeframe}"
    elif hs % 3600 == 0:
        txt = f"por tiempo: {hs // 3600} h"
    else:
        txt = f"por tiempo: {hs // 60} min"
    return {**HYPOTHESIS_EXIT, "tipo": "tiempo", "texto": txt, "horizon_s": hs}


def track_record(st: dict[str, Any] | None) -> dict[str, Any]:
    st = st or {}
    n, wins = st.get("resolved", 0), st.get("wins", 0)
    rate = wins / n if n else None
    return {
        "resolved": n, "wins": wins, "rate": rate, "ci95": wilson(wins, n),
        "mean_pnl_pct": st.get("mean_pnl_pct"), "mean_gross_pnl_pct": st.get("mean_gross_pnl_pct"),
        "mean_benchmark_pnl_pct": st.get("mean_benchmark_pnl_pct"), "mean_alpha_pct": st.get("mean_alpha_pct"),
        "brier": st.get("brier") if n else None,
        # Brier de decir siempre la tasa observada (referencia sin habilidad): el modelo deberia quedar abajo
        "brier_reference": rate * (1 - rate) if rate is not None else None,
        "mean_confidence": st.get("mean_confidence") if n else None,
    }


def hypothesis_counts(st: dict[str, Any] | None) -> dict[str, int]:
    st = st or {}
    return {k: int(st.get(k, 0)) for k in ("total", "pending", "due", "resolved", "expired_no_data", "wins")}


def strategy_json(s: Any, st: dict[str, Any] | None) -> dict[str, Any]:
    st = st or {}
    return {
        "strategy_id": str(s.strategy_id),
        "description": s.description,
        "status": s.status.value,
        "author": s.author,
        "registered_at": s.registered_at.isoformat(),
        "registered_ms": to_ms(s.registered_at),
        "symbol": s.entry_conditions.get("symbol"),
        "family": s.entry_conditions.get("family"),
        "horizon_s": s.exit_conditions.get("horizon_s"),
        "hypotheses": hypothesis_counts(st),
        "first_hypothesis_ms": None if st.get("first_created_ts") is None else int(st["first_created_ts"] * 1000),
        "last_hypothesis_ms": None if st.get("last_created_ts") is None else int(st["last_created_ts"] * 1000),
        "track_record": track_record(st),
    }


def calibration(pairs: list[tuple[float, bool]], n_bins: int = CALIBRATION_BINS) -> list[dict[str, Any]]:
    """Curva de calibracion: por bucket de confidence, tasa real de acierto (IC Wilson). Python puro."""
    bins: list[list[tuple[float, bool]]] = [[] for _ in range(n_bins)]
    for p, w in pairs:
        bins[min(max(math.floor(round(p * n_bins, 9)), 0), n_bins - 1)].append((p, w))
    out = []
    for k, members in enumerate(bins):
        n = len(members)
        hits = sum(1 for _, w in members if w)
        out.append({
            "lower": k / n_bins, "upper": (k + 1) / n_bins, "n": n,
            "mean_confidence": sum(p for p, _ in members) / n if n else None,
            "hit_rate": hits / n if n else None, "ci95": wilson(hits, n),
        })
    return out


def cycle_json(row: dict[str, Any]) -> dict[str, Any]:
    return {**row, "ts_at": iso(row.get("ts_ms"))}


def news_json(it: Any, stored: bool) -> dict[str, Any]:
    return {
        "item_id": it["item_id"], "source": it["source"], "primary": bool(it["primary"]), "title": it["title"],
        "summary": it["summary"], "url": it["url"],
        "published_ms": it["published_ms"], "published_at": iso(it["published_ms"]),
        "fetched_ms": it["fetched_ms"], "fetched_at": iso(it["fetched_ms"]),
        "symbols": list(it["symbols"]), "market_wide": bool(it["market_wide"]), "stored": stored,
        "kind": it.get("kind") or FEED_KIND.get(it["source"], "cripto"),
        # temas newstopics-v1: los del item en memoria o, para lo guardado, la misma regla sobre titulo + resumen
        "topics": list(it["topics"]) if it.get("topics") is not None else classify_topics(f"{it['title']} {it['summary']}"),
    }


def _news_from_model(it: Any) -> dict[str, Any]:
    return {"item_id": it.item_id, "source": it.source, "primary": it.primary, "title": it.title,
            "summary": it.summary, "url": it.url, "published_ms": it.published_ms, "fetched_ms": it.fetched_ms,
            "symbols": it.symbols, "market_wide": it.market_wide, "kind": it.kind, "topics": it.topics}


def _news_from_row(r: tuple) -> dict[str, Any]:
    return {"item_id": r[0], "source": r[1], "primary": r[2], "title": r[3], "summary": r[4], "url": r[5],
            "published_ms": r[6], "fetched_ms": r[7], "symbols": [x for x in (r[8] or "").split(",") if x],
            "market_wide": r[9]}


def _escape_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# ---- consultas pesadas (corren en otro hilo) ------------------------------------------------------

def query_bars(conn: Any, symbol: str, exchange: str | None, since: int, until: int, tf_ms: int) -> list[tuple]:
    """Barras agregadas a `tf_ms` en SQL (indice symbol+minute_ms). open/close/mark/funding/oi = valor del
    primer/ultimo minuto con dato dentro de la barra; high/low = extremos; volumenes y liquidaciones = suma."""
    ex_clause = "AND exchange = :ex" if exchange else ""
    sql = f"""
    WITH g AS (
        SELECT exchange, (minute_ms / :tf) * :tf AS t, COUNT(*) AS minutes,
               MAX(high) AS high, MIN(low) AS low,
               SUM(buy_usd) AS buy, SUM(sell_usd) AS sell, SUM(n_trades) AS nt, SUM(block_usd) AS blk,
               SUM(liq_long_usd) AS ll, SUM(liq_short_usd) AS ls, SUM(n_liqs) AS nl,
               MIN(CASE WHEN open IS NOT NULL THEN minute_ms END) AS m_open,
               MAX(CASE WHEN close IS NOT NULL THEN minute_ms END) AS m_close,
               MAX(CASE WHEN mark IS NOT NULL THEN minute_ms END) AS m_mark,
               MAX(CASE WHEN funding_8h IS NOT NULL THEN minute_ms END) AS m_fund,
               MAX(CASE WHEN oi_usd IS NOT NULL THEN minute_ms END) AS m_oi
        FROM bars_1m
        WHERE symbol = :sym AND minute_ms >= :since AND minute_ms < :until {ex_clause}
        GROUP BY exchange, t
    )
    SELECT g.exchange, g.t, g.minutes, o.open, g.high, g.low, c.close, g.buy, g.sell, g.nt, g.blk,
           g.ll, g.ls, g.nl, m.mark, f.funding_8h, i.oi_usd
    FROM g
    LEFT JOIN bars_1m o ON o.exchange = g.exchange AND o.symbol = :sym AND o.minute_ms = g.m_open
    LEFT JOIN bars_1m c ON c.exchange = g.exchange AND c.symbol = :sym AND c.minute_ms = g.m_close
    LEFT JOIN bars_1m m ON m.exchange = g.exchange AND m.symbol = :sym AND m.minute_ms = g.m_mark
    LEFT JOIN bars_1m f ON f.exchange = g.exchange AND f.symbol = :sym AND f.minute_ms = g.m_fund
    LEFT JOIN bars_1m i ON i.exchange = g.exchange AND i.symbol = :sym AND i.minute_ms = g.m_oi
    ORDER BY g.t, g.exchange
    """
    params = {"tf": tf_ms, "sym": symbol, "since": since, "until": until, "ex": exchange}
    return conn.execute(sql, params).fetchall()


def bar_json(r: tuple) -> dict[str, Any]:
    (ex, t, minutes, o, h, lo, c, buy, sell, nt, blk, ll, ls, nl, mark, fund, oi) = r
    return {
        "exchange": ex, "t_ms": t, "t": iso(t), "minutes": minutes,
        "open": o, "high": h, "low": lo, "close": c,
        "buy_usd": buy, "sell_usd": sell, "delta_usd": (buy or 0) - (sell or 0), "n_trades": nt, "block_usd": blk,
        "liq_long_usd": ll, "liq_short_usd": ls, "n_liqs": nl, "mark": mark, "funding_8h": fund, "oi_usd": oi,
    }


def combine_bars(bars: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Suma los exchanges por barra. Precio (OHLC y mark) del exchange de referencia presente (prioridad
    binance > bybit > okx > hyperliquid): no se promedian velas de mercados distintos. Funding = media de los
    exchanges con dato; OI = suma de los que lo informan (Binance no lo trae por WS)."""
    by_t: dict[int, list[dict[str, Any]]] = {}
    for b in bars:
        by_t.setdefault(b["t_ms"], []).append(b)
    out = []
    for t in sorted(by_t):
        group = by_t[t]
        ref = min(group, key=lambda b: EXCHANGE_PRIORITY.index(b["exchange"])
                  if b["exchange"] in EXCHANGE_PRIORITY else len(EXCHANGE_PRIORITY))
        fundings = [b["funding_8h"] for b in group if b["funding_8h"] is not None]
        ois = [b["oi_usd"] for b in group if b["oi_usd"] is not None]
        row = {
            "exchange": "all", "t_ms": t, "t": iso(t), "ref_exchange": ref["exchange"],
            "exchanges": sorted(b["exchange"] for b in group),
            "open": ref["open"], "high": ref["high"], "low": ref["low"], "close": ref["close"], "mark": ref["mark"],
            "funding_8h": sum(fundings) / len(fundings) if fundings else None,
            "oi_usd": sum(ois) if ois else None, "oi_exchanges": len(ois),
        }
        for k in ("buy_usd", "sell_usd", "delta_usd", "n_trades", "block_usd", "liq_long_usd", "liq_short_usd",
                  "n_liqs", "minutes"):
            row[k] = sum((b[k] or 0) for b in group)
        out.append(row)
    return out


# ---- checkpoints del grafo (respaldo de /api/cycles/{run_id}) --------------------------------------

def checkpoint_report_sync(checkpoint_db: Path, run_id: str) -> dict[str, Any] | None:
    """Ultimo estado del grafo para `run_id` leido de los checkpoints (solo lectura, en otro hilo).

    thread_id = "<simbolos>:<run_id>" (agents/checkpoint.py): se busca por sufijo. Devuelve run_view del
    estado final, las decisiones y las hipotesis emitidas, o None si no hay un estado con reporte.
    """
    import sqlite3

    from ..agents.checkpoint import make_serializer
    from ..history.store import open_readonly
    from ..pipeline.analysis import run_view

    if not checkpoint_db.exists():
        return None
    conn = open_readonly(checkpoint_db)
    try:
        try:
            row = conn.execute(
                "SELECT type, checkpoint FROM checkpoints WHERE checkpoint_ns = '' AND thread_id LIKE ? ESCAPE '\\' "
                "ORDER BY checkpoint_id DESC LIMIT 1", ("%:" + _escape_like(run_id),)).fetchone()
        except sqlite3.OperationalError:  # base sin tabla de checkpoints (grafo nunca corrio)
            return None
    finally:
        conn.close()
    if row is None:
        return None
    values = make_serializer().loads_typed((row[0], row[1])).get("channel_values", {})
    if "report" not in values:
        return None
    decisions = [{"symbol": d.symbol, "outcome": d.outcome, "reason": d.reason, "strategy_id": d.strategy_id}
                 for d in values.get("synthesis_decisions") or []]
    return {"report": run_view(values), "decisions": decisions,
            "n_hypotheses": len(values.get("pending_hypotheses") or [])}


# ---- system --------------------------------------------------------------------------------------

def _code_version() -> dict[str, Any]:
    """Commit si se puede saber: .git del repo (desarrollo) o un archivo REVISION en la raiz (deploy con
    `git archive`: escribir `git rev-parse HEAD > REVISION`). `source_mtime`: git archive conserva la fecha
    del commit como mtime de los archivos, asi que sirve de aproximacion de la version desplegada."""
    here = Path(__file__).resolve()
    out: dict[str, Any] = {"commit": None, "source": None}
    for parent in here.parents:
        rev = parent / "REVISION"
        if rev.is_file():
            out.update(commit=rev.read_text().strip()[:40] or None, source="REVISION")
            break
        git = parent / ".git"
        if git.is_dir():
            try:
                head = (git / "HEAD").read_text().strip()
                if head.startswith("ref:"):
                    ref = head.split(" ", 1)[1]
                    out["branch"] = ref.rsplit("/", 1)[-1]
                    ref_file = git / ref
                    if ref_file.is_file():
                        out["commit"] = ref_file.read_text().strip()
                    else:
                        packed = git / "packed-refs"
                        for line in packed.read_text().splitlines() if packed.is_file() else []:
                            if line.endswith(" " + ref):
                                out["commit"] = line.split(" ", 1)[0]
                else:
                    out["commit"] = head
                out["source"] = "git"
            except OSError:
                pass
            break
    try:
        mtime = max(p.stat().st_mtime for p in here.parent.parent.rglob("*.py"))
        out["source_mtime_ms"] = int(mtime * 1000)
        out["source_mtime_at"] = iso(mtime * 1000)
    except (OSError, ValueError):
        out["source_mtime_ms"] = None
    return out


def _file_info(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    files = [p for p in path.parent.glob(path.name + "*") if p.is_file()] if path.parent.exists() else []
    if not files:
        return {"path": str(path), "exists": False, "size_bytes": 0}
    main = path.stat().st_mtime if path.exists() else None
    return {"path": str(path), "exists": path.exists(), "size_bytes": sum(p.stat().st_size for p in files),
            "modified_ms": None if main is None else int(main * 1000), "modified_at": iso(None if main is None else main * 1000)}


def _rss_bytes() -> int | None:
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


# ---- rutas ---------------------------------------------------------------------------------------

def _cio_lookup(db: Path | None, run_ids: set[str]) -> dict[tuple[str, str], dict[str, Any]]:
    """Veredicto del CIO por (run_id, simbolo) para cerrar el debate en el panel. {} sin base o sin tabla."""
    from ..pipeline.analysis import cio_conclusion

    if db is None or not Path(db).exists():
        return {}
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for rid in run_ids:
        for v in _cio_by_run(Path(db), rid):
            out[(rid, v["symbol"])] = cio_conclusion(v)
    return out


def with_cio(analysis: dict[str, Any] | None, verdict: dict[str, Any] | None) -> dict[str, Any] | None:
    """El de la base gana (trae el veto del CRO y el resultado); si no esta, queda el del reporte."""
    if not analysis or verdict is None:
        return analysis
    return {**analysis, "cio": verdict}


def _cio_by_run(db: Path, run_id: str) -> list[dict[str, Any]]:
    from ..evaluation.cio_verdicts import by_run
    from ..history.store import open_readonly

    conn = open_readonly(db)
    try:
        return by_run(conn, run_id)
    finally:
        conn.close()


def register_api(app: FastAPI, ctx: PanelContext, build_id: str) -> None:  # noqa: C901 - una ruta por bloque
    from .panel import _cycle_view, _history_summary, _history_view, _lab_view, _per_symbol_view, json_safe

    version = _code_version()

    def _require_eval() -> None:
        if ctx.registry is None or ctx.store is None:
            raise HTTPException(status_code=503, detail="evaluacion no disponible (ciclo de analisis apagado)")

    def _require_history() -> Any:
        if ctx.history is None:
            raise HTTPException(status_code=503, detail="grabacion historica apagada (HEATSIGNAL_RECORD=0)")
        return Path(ctx.history.store.path)

    def _strategy_stats() -> tuple[float, dict[str, dict[str, Any]]]:
        return cached("strategy_stats", ctx.store, SUMMARY_TTL_S, ctx.store.stats_by_strategy)

    def _configured_symbols() -> list[str]:
        return [internal_symbol(s) for s in ctx.config.get("symbols", [])]

    # ---------------------------------------------------------------- summary

    @app.get("/api/summary")
    async def summary() -> dict[str, Any]:
        ctx.health.sample()
        now = now_ms()
        workers = [{k: w[k] for k in ("worker", "connected", "last_message_age_s", "reconnects", "uptime_ratio")}
                   for w in ctx.health.snapshot()]
        memory = None
        if ctx.memory is not None:
            symbols = {}
            for sym, row in ctx.memory.summary().items():
                marks = row["mark_by_source"]
                last_trade = row["last_trade"]
                symbols[sym] = {
                    "counts": row["counts"], "mark_by_source": marks,
                    "mark": sum(marks.values()) / len(marks) if marks else None,
                    "last_trade_age_s": None if last_trade is None else round((now - last_trade["ts_ms"]) / 1000, 1),
                }
            memory = {"started_at_ms": ctx.memory.started_at_ms, "started_at": iso(ctx.memory.started_at_ms),
                      "accumulated_s": round(ctx.memory.accumulated_s(), 1), "stats": ctx.memory.stats.as_dict(),
                      "symbols": symbols}

        last = None if ctx.analysis is None else ctx.analysis.last_result
        last_ran = None if ctx.analysis is None else ctx.analysis.last_ran

        def _brief(r: Any, with_decisions: bool) -> dict[str, Any] | None:
            if r is None:
                return None
            from ..pipeline.cycle_log import ts_from_run_id

            ts = ts_from_run_id(r.run_id) or None
            out = {"run_id": r.run_id, "ts_ms": ts, "ts_at": iso(ts), "status": r.status,
                   "n_hypotheses": r.n_hypotheses, "detail": r.detail,
                   "age_s": None if ts is None else round((now - ts) / 1000, 1)}
            if with_decisions:
                out["decisions"] = r.decisions
            return out

        interval_s = ctx.config.get("analysis_interval_s")
        last_brief = _brief(last, False)
        next_ms = None
        if last_brief and last_brief["ts_ms"] and interval_s:
            next_ms = int(last_brief["ts_ms"] + interval_s * 1000)

        counts: dict[str, Any] = {"strategies": None, "hypotheses": None, "cycles": None, "news_window": None}
        if ctx.registry is not None and ctx.store is not None:
            strategies = ctx.registry.get_all()
            by_status: dict[str, int] = {}
            for s in strategies:
                by_status[s.status.value] = by_status.get(s.status.value, 0) + 1
            counts["strategies"] = {"total": len(strategies), "by_status": by_status}
            _, stats = _strategy_stats()
            agg = {k: sum(st[k] for st in stats.values()) for k in
                   ("total", "pending", "due", "resolved", "expired_no_data", "wins")}
            counts["hypotheses"] = agg
        if ctx.cycle_log is not None:
            c = ctx.cycle_log.counts()
            counts["cycles"] = {"total": sum(c.values()), "by_status": c}
        if ctx.news is not None:
            counts["news_window"] = ctx.news.summary()["items"]

        hist = await _history_summary(ctx) if ctx.history is not None else None
        recording: dict[str, Any] = {"enabled": ctx.history is not None, "status": "off"}
        if ctx.history is not None:
            st = ctx.history.stats.as_dict()
            last_flush = st.get("last_flush_ms")
            age = None if last_flush is None else round((now - last_flush) / 1000, 1)
            if last_flush is None:
                status = "starting" if time.time() - ctx.started_at < 120 else "stale"
            else:
                status = "ok" if age is not None and age < 120 else "stale"
            recording = {"enabled": True, "status": status, "last_flush_age_s": age, "stats": st,
                         "rows": None if hist is None else {k: hist[1][k]["rows"] for k in ("bars_1m", "liquidations", "news")},
                         "size_bytes": None if hist is None else hist[1]["size_bytes"],
                         "summary_age_s": None if hist is None else round(time.time() - hist[0], 1)}

        news_fresh = None
        if ctx.news is not None:
            news_fresh = {name: {"last_ok_age_s": None if f["last_ok_ms"] is None else round((now - f["last_ok_ms"]) / 1000, 1),
                                 "error": f["error"]}
                          for name, f in ctx.news.summary()["feeds"].items()}
        lab = _lab_view(ctx)
        lab_brief = None
        if isinstance(lab, dict) and "strategies" in lab:
            lab_brief = {"generated_at": lab.get("generated_at"), "strategies": len(lab["strategies"]),
                         "passing": sum(1 for s in lab["strategies"] if (s.get("verdict") or {}).get("pasa"))}
        elif lab is not None:
            lab_brief = lab  # {"error": ...}

        return {
            "build": build_id,
            "now_ms": now,
            "now_at": iso(now),
            "uptime_s": round(time.time() - ctx.started_at, 1),
            "workers": workers,
            "memory": memory,
            "analysis": {
                "enabled": ctx.analysis is not None,
                "graph_enabled": ctx.analysis is not None and ctx.analysis.graph_enabled,
                "llm_providers": [] if ctx.analysis is None else list(getattr(ctx.analysis, "llm_providers", [])),
                "llm_cooldowns": _llm_cooldowns(),
                "llm_budget": _llm_budget(ctx),
                "interval_s": interval_s,
                "last_cycle": last_brief,
                "last_ran": _brief(last_ran, True),
                "next_cycle_eta_ms": next_ms,
            },
            "counts": counts,
            "freshness": {
                "workers_last_message_age_s": {w["worker"]: w["last_message_age_s"] for w in workers},
                "last_cycle_age_s": None if last_brief is None else last_brief["age_s"],
                "news_feeds": news_fresh,
                "recorder_last_flush_age_s": recording.get("last_flush_age_s"),
            },
            "recording": recording,
            "lab": lab_brief,
            "paper": await app.state.paper_brief(),
        }

    # ---------------------------------------------------------------- hipotesis

    @app.get("/api/hypotheses")
    async def hypotheses(
        strategy_id: UUID | None = None,
        symbol: str | None = Query(None, max_length=30),
        status: Literal["pending", "resolved", "expired_no_data"] | None = None,
        win: bool | None = None,
        since: str | None = Query(None, description="created_at >= since (epoch ms o ISO)"),
        until: str | None = Query(None, description="created_at < until (epoch ms o ISO)"),
        timeframe: Literal["1h", "2h", "4h", "none"] | None = Query(None, description="'none' = sin temporalidad (viejas)"),
        daily_trend: Literal["alcista", "bajista", "lateral", "sin_datos", "none"] | None = None,
        trend_alignment: Literal["a_favor", "en_contra", "lateral", "sin_datos", "none"] | None = None,
        session: str | None = Query(None, pattern=r"^[a-z0-9_]{1,20}$", description="'none' = sin sesion"),
        family: str | None = Query(None, pattern=r"^[a-z0-9_-]{1,40}$",
                                   description="entry_conditions.family, p.ej. 1h-lateralidad (las 3 de dias laterales)"),
        order: Literal["desc", "asc"] = "desc",
        limit: int = Query(50, ge=1, le=MAX_PAGE),
        offset: int = Query(0, ge=0, le=MAX_OFFSET),
    ) -> dict[str, Any]:
        _require_eval()
        a, b = time_range(since, until)
        sym = internal_symbol(symbol) if symbol else None
        fam_ids = None
        if family is not None:
            fam_ids = [s.strategy_id for s in (ctx.registry.get_all() if ctx.registry is not None else [])
                       if s.entry_conditions.get("family") == family]
        total, recs = ctx.store.query(
            strategy_id=strategy_id, symbol=sym, status=None if status is None else HypothesisStatus(status),
            win=win, since_ts=None if a is None else a / 1000, until_ts=None if b is None else b / 1000,
            timeframe=timeframe, daily_trend=daily_trend, trend_alignment=trend_alignment, session=session,
            strategy_ids=fam_ids, limit=limit, offset=offset, newest_first=order == "desc")
        now = datetime.now(timezone.utc)
        return page(total, limit, offset, [hypothesis_json(r, now) for r in recs],
                    filters={"strategy_id": None if strategy_id is None else str(strategy_id), "symbol": sym,
                             "status": status, "win": win, "since_ms": a, "until_ms": b, "order": order,
                             "timeframe": timeframe, "daily_trend": daily_trend, "trend_alignment": trend_alignment,
                             "session": session, "family": family})

    @app.get("/api/hypotheses/by-trend")
    async def hypotheses_by_trend(
        strategy_id: UUID | None = None,
        symbol: str | None = Query(None, max_length=30),
        timeframe: Literal["1h", "2h", "4h", "none"] | None = None,
    ) -> dict[str, Any]:
        """Tasa de acierto cortada por tendencia del dia y por a favor / en contra (n, IC de Wilson, alfa)."""
        from ..evaluation.segments import trend_segments

        _require_eval()
        sym = internal_symbol(symbol) if symbol else None
        rows = ctx.store.trend_rows(strategy_id=strategy_id, symbol=sym, timeframe=timeframe)
        return {"filters": {"strategy_id": None if strategy_id is None else str(strategy_id), "symbol": sym,
                            "timeframe": timeframe},
                "rule": "htf-trend-v1 (features/htf.py)", **trend_segments(rows)}

    @app.get("/api/hypotheses/excursions")
    async def hypotheses_excursions(strategy_id: UUID | None = None) -> dict[str, Any]:
        """MAE/MFE de las hipotesis resueltas por estrategia y corte "¿un stop de X ATR la hubiera sacado antes?".
        DESCRIPTIVO: no pre-registrado, no se usa para decidir nada (evaluation/excursion.py)."""
        _require_eval()
        from ..evaluation.excursion import NOT_PREREGISTERED

        rows = await asyncio.to_thread(ctx.store.excursion_summary, strategy_id)
        for r in rows:
            try:
                s = ctx.registry.get(UUID(r["strategy_id"]))
            except ValueError:
                s = None
            r["name"] = None if s is None else s.description
        return {"strategies": rows, "nota": NOT_PREREGISTERED, "descriptivo": True}

    @app.get("/api/hypotheses/{hypothesis_id}")
    async def hypothesis_detail(hypothesis_id: UUID) -> dict[str, Any]:
        _require_eval()
        rec = ctx.store.get_record(hypothesis_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"hipotesis {hypothesis_id} no existe")
        out = hypothesis_json(rec)
        s = ctx.registry.get(rec.hypothesis.strategy_id)
        out["strategy"] = None if s is None else {
            "strategy_id": str(s.strategy_id), "description": s.description, "status": s.status.value,
            "entry_conditions": s.entry_conditions, "exit_conditions": s.exit_conditions}
        out["exit_rule"] = exit_rule(rec.hypothesis)
        out["excursion"] = ctx.store.excursion(hypothesis_id) if hasattr(ctx.store, "excursion") else None
        cycle = None
        run_id = rec.hypothesis.run_id
        if run_id and ctx.cycle_log is not None:
            row = ctx.cycle_log.get(run_id)
            if row is not None:
                decision = next((d for d in row["decisions"] if d.get("symbol") == rec.hypothesis.symbol), None)
                cycle = {"run_id": row["run_id"], "ts_ms": row["ts_ms"], "ts_at": iso(row["ts_ms"]),
                         "status": row["status"], "detail": row["detail"], "decision": decision,
                         "has_report": row["report"] is not None,
                         "analysis": ((row["report"] or {}).get("symbols") or {}).get(rec.hypothesis.symbol)}
                try:
                    v = (await asyncio.to_thread(_cio_lookup, ctx.db_paths.get("eval"), {run_id})).get(
                        (run_id, rec.hypothesis.symbol))
                except Exception:  # noqa: BLE001
                    v = None
                cycle["analysis"] = with_cio(cycle["analysis"], v)
        out["cycle"] = cycle
        out["cycle_url"] = None if not run_id else f"/api/cycles/{run_id}"
        return out

    # ---------------------------------------------------------------- estrategias

    @app.get("/api/strategies")
    async def strategies() -> dict[str, Any]:
        _require_eval()
        ts, stats = _strategy_stats()
        items = [strategy_json(s, stats.get(str(s.strategy_id).lower())) for s in ctx.registry.get_all()]
        return {"total": len(items), "items": items, "stats_age_s": round(time.time() - ts, 1)}

    @app.get("/api/strategies/{strategy_id}")
    async def strategy_detail(
        strategy_id: UUID,
        limit: int = Query(50, ge=1, le=MAX_PAGE, description="hipotesis a incluir (mas nuevas primero)"),
    ) -> dict[str, Any]:
        _require_eval()
        s = ctx.registry.get(strategy_id)
        if s is None:
            raise HTTPException(status_code=404, detail=f"estrategia {strategy_id} no esta registrada")
        stats = ctx.store.stats_by_strategy().get(str(strategy_id).lower())
        out = strategy_json(s, stats)
        out["entry_conditions"] = s.entry_conditions
        out["exit_conditions"] = s.exit_conditions
        out["status_history"] = [{"status": st.value, "changed_at": t.isoformat(), "changed_ms": to_ms(t)}
                                 for st, t in ctx.registry.status_history(strategy_id)]
        out["calibration"] = calibration(ctx.store.calibration_pairs(strategy_id))
        total, recs = ctx.store.query(strategy_id=strategy_id, limit=limit)
        now = datetime.now(timezone.utc)
        out["hypotheses_page"] = page(total, limit, 0, [hypothesis_json(r, now) for r in recs],
                                      next=f"/api/hypotheses?strategy_id={strategy_id}&offset={limit}"
                                      if total > limit else None)
        return out

    # ---------------------------------------------------------------- ciclos

    @app.get("/api/cycles")
    async def cycles(
        status: Literal["warmup", "no_strategies", "no_llm", "ran", "error"] | None = None,
        limit: int = Query(50, ge=1, le=MAX_PAGE),
        offset: int = Query(0, ge=0, le=MAX_OFFSET),
    ) -> dict[str, Any]:
        if ctx.cycle_log is None:
            raise HTTPException(status_code=503, detail="historial de ciclos no disponible (analisis apagado)")
        total, rows = ctx.cycle_log.page(status=status, limit=limit, offset=offset)
        return page(total, limit, offset, [cycle_json(r) for r in rows], counts=ctx.cycle_log.counts())

    _checkpoint_cache: dict[str, dict[str, Any] | None] = {}

    def _cold_checkpoint(run_id: str) -> dict[str, Any] | None:
        from ..pipeline.cycle_log import ts_from_run_id

        ms = ts_from_run_id(run_id)
        if not ms:
            return None
        cold_path, _ = ctx.archive.checkpoint_file(ms)  # ColdError -> se informa como error del respaldo
        if cold_path is None:
            return None
        found = checkpoint_report_sync(cold_path, run_id)
        return None if found is None else {**found, "from_drive": True}

    async def _from_checkpoint(run_id: str) -> dict[str, Any] | None:
        if ctx.checkpoint_db is None:
            return None
        if run_id in _checkpoint_cache:  # un checkpoint final no cambia: se cachea (acotado)
            return _checkpoint_cache[run_id]
        try:
            found = await asyncio.wait_for(
                asyncio.to_thread(checkpoint_report_sync, Path(ctx.checkpoint_db), run_id), CHECKPOINT_TIMEOUT_S)
            if found is None and ctx.archive is not None:  # checkpoints viejos: archivados en Drive
                found = await asyncio.wait_for(asyncio.to_thread(_cold_checkpoint, run_id), COLD_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - el respaldo nunca tumba el endpoint: se informa
            return {"error": f"{type(exc).__name__}: {exc}"[:300]}
        if len(_checkpoint_cache) > 64:
            _checkpoint_cache.clear()
        _checkpoint_cache[run_id] = found
        return found

    @app.get("/api/cycles/{run_id}")
    async def cycle_detail(run_id: str = PathParam(..., max_length=120)) -> dict[str, Any]:
        if not RUN_ID.match(run_id):
            raise HTTPException(status_code=400, detail=f"run_id invalido: {run_id!r}")
        row = None if ctx.cycle_log is None else ctx.cycle_log.get(run_id)
        source = None
        notes: list[str] = []
        if row is not None and row["report"] is not None:
            source = "cycle_log"
        elif row is None or row["status"] == "ran":
            ck = await _from_checkpoint(run_id)
            if ck is not None and "error" in ck:
                notes.append(f"no se pudo leer el checkpoint: {ck['error']}")
            elif ck is not None:
                source = "checkpoint_drive" if ck.get("from_drive") else "checkpoint"
                if ck.get("from_drive"):
                    notes.append("razonamiento leido de los checkpoints archivados en Drive")
                if row is None:
                    from ..pipeline.cycle_log import ts_from_run_id

                    row = {"run_id": run_id, "ts_ms": ts_from_run_id(run_id), "status": "ran",
                           "n_hypotheses": ck["n_hypotheses"], "detail": "(solo en checkpoints)",
                           "decisions": ck["decisions"]}
                row = {**row, "report": ck["report"]}
        if row is None:
            raise HTTPException(status_code=404, detail=f"ciclo {run_id} no existe")
        if source is None and row["status"] != "ran":
            notes.append(f"estado {row['status']}: el grafo no corrio, no hay razonamiento")
        elif source is None:
            notes.append("ciclo sin reporte guardado ni checkpoint disponible")
        hyps: list[dict[str, Any]] = []
        if ctx.store is not None:
            _, recs = ctx.store.query(run_id=run_id, limit=MAX_PAGE, newest_first=False)
            hyps = [hypothesis_json(r) for r in recs]
        cio: list[dict[str, Any]] = []
        eval_db = ctx.db_paths.get("eval")
        if eval_db is not None and Path(eval_db).exists():
            try:
                cio = await asyncio.to_thread(_cio_by_run, Path(eval_db), run_id)
            except Exception as exc:  # noqa: BLE001 - el veredicto nunca tumba el detalle: se informa
                notes.append(f"no se pudo leer el veredicto del CIO: {type(exc).__name__}: {exc}"[:300])
        from ..pipeline.analysis import cio_conclusion

        rep = row.get("report") if isinstance(row, dict) else None
        if rep and isinstance(rep.get("symbols"), dict):
            by_sym = {v["symbol"]: cio_conclusion(v) for v in cio}
            row = {**row, "report": {**rep, "symbols": {s: with_cio(a, by_sym.get(s)) for s, a in rep["symbols"].items()}}}
        return {**cycle_json(row), "report_source": source, "hypotheses": hyps, "notes": notes, "cio_verdicts": cio}

    @app.get("/api/analysis/latest")
    async def analysis_latest() -> dict[str, Any]:
        per = _per_symbol_view(ctx)
        last_ran = None if ctx.analysis is None else _cycle_view(ctx.analysis, ran=True)
        try:
            cio = await asyncio.to_thread(_cio_lookup, ctx.db_paths.get("eval"),
                                          {v["run_id"] for v in per.values() if v.get("run_id")})
        except Exception:  # noqa: BLE001 - sin veredicto el debate se muestra igual (con lo que traiga el reporte)
            cio = {}
        per = {s: {**v, "analysis": with_cio(v.get("analysis"), cio.get((v.get("run_id"), s)))} for s, v in per.items()}
        return {"symbols": {s: {**v, "ts_at": iso(v.get("ts_ms"))} for s, v in per.items()},
                "last_ran": None if last_ran is None else {k: last_ran[k] for k in
                                                           ("run_id", "status", "n_hypotheses", "detail", "decisions")}}

    # ---------------------------------------------------------------- noticias

    @app.get("/api/news/world")
    async def news_world() -> dict[str, Any]:
        """Lo que recibe el grafo como bloque "Mundo" ahora (news/window.py): titulares seleccionados y el texto."""
        if ctx.news is None:
            raise HTTPException(status_code=503, detail="noticias apagadas (sin ventana en memoria)")
        now = int(time.time() * 1000)
        items = ctx.news.world_items(now)
        return {"block": ctx.news.world_block(now), "items": [news_json(_news_from_model(it), False) for it in items],
                "feeds_sin_respuesta": ctx.news.world_feed_gaps(now), "topics": dict(TOPIC_LABEL),
                "read_at": iso(now)}

    @app.get("/api/news")
    async def news(
        symbol: str | None = Query(None, max_length=30, description="activo base: XRP, XRPUSDT o XRP-USDT"),
        source: str | None = Query(None, max_length=60),
        primary: bool | None = None,
        kind: str | None = Query(None, pattern="^(cripto|mundo|economia|tecnologia)$", description="clase del feed"),
        topic: str | None = Query(None, pattern="^(geopolitica|politica|economia|tecnologia)$",
                                  description="tema newstopics-v1"),
        q: str | None = Query(None, min_length=2, max_length=100, description="texto en titulo o resumen"),
        since: str | None = Query(None, description="published >= since"),
        until: str | None = Query(None, description="published < until"),
        limit: int = Query(50, ge=1, le=MAX_NEWS_PAGE),
        offset: int = Query(0, ge=0, le=10_000),
    ) -> dict[str, Any]:
        if ctx.history is None and ctx.news is None:
            raise HTTPException(status_code=503, detail="noticias apagadas y sin base historica")
        a, b = time_range(since, until)
        asset = base_asset(symbol) if symbol else None

        def match(it: dict[str, Any]) -> bool:
            if asset is not None and asset not in it["symbols"]:
                return False
            if source is not None and it["source"] != source:
                return False
            if primary is not None and bool(it["primary"]) != primary:
                return False
            if kind is not None and (it.get("kind") or FEED_KIND.get(it["source"], "cripto")) != kind:
                return False
            if topic is not None and topic not in (it["topics"] if it.get("topics") is not None
                                                   else classify_topics(f"{it['title']} {it['summary']}")):
                return False
            if q is not None and q.lower() not in f"{it['title']} {it['summary']}".lower():
                return False
            if a is not None and it["published_ms"] < a:
                return False
            return b is None or it["published_ms"] < b

        window = [d for d in (_news_from_model(it) for it in (ctx.news.items() if ctx.news else [])) if match(d)]

        if ctx.history is None:
            window.sort(key=lambda d: (-d["published_ms"], d["item_id"]))
            return page(len(window), limit, offset, [news_json(d, False) for d in window[offset:offset + limit]],
                        sources={"db": 0, "window_only": len(window)})

        where, params = [], []
        if asset is not None:
            where.append("(',' || symbols || ',') LIKE ?")
            params.append(f"%,{asset},%")
        if source is not None:
            where.append("source = ?")
            params.append(source)
        if primary is not None:
            where.append("is_primary = ?")
            params.append(int(primary))
        if kind is not None:
            other = sorted(n for n, k in FEED_KIND.items() if k != "cripto")
            if kind == "cripto":
                where.append(f"source NOT IN ({','.join('?' * len(other))})")
                params += other
            else:
                names = sorted(n for n, k in FEED_KIND.items() if k == kind)
                where.append(f"source IN ({','.join('?' * len(names))})")
                params += names
        if q is not None:
            where.append("(title LIKE ? ESCAPE '\\' OR summary LIKE ? ESCAPE '\\')")
            params += [f"%{_escape_like(q)}%"] * 2
        if a is not None:
            where.append("published_ms >= ?")
            params.append(a)
        if b is not None:
            where.append("published_ms < ?")
            params.append(b)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        cols = "item_id, source, is_primary, title, summary, url, published_ms, fetched_ms, symbols, market_wide"
        ids = [d["item_id"] for d in window]

        def work(conn: Any) -> tuple[int, list[tuple], set[str], int]:
            total = int(conn.execute(f"SELECT COUNT(*) FROM news {clause}", params).fetchone()[0])
            stored: set[str] = set()
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                stored |= {r[0] for r in conn.execute(
                    f"SELECT item_id FROM news WHERE item_id IN ({','.join('?' * len(chunk))})", chunk)}
            extras = len(ids) - len(stored)
            # con items solo-en-memoria hay que mezclar: se trae desde 0 hasta offset+limit y se corta en Python
            lim, off = (offset + limit, 0) if extras else (limit, offset)
            rows = conn.execute(f"SELECT {cols} FROM news {clause} ORDER BY published_ms DESC, item_id LIMIT ? OFFSET ?",
                                [*params, lim, off]).fetchall()
            return total, rows, stored, extras

        if topic is not None:
            # el tema no esta en la base (se calcula sobre titulo + resumen): se filtran en Python las ultimas
            # NEWS_TOPIC_SCAN filas que cumplen el resto de los filtros, mezcladas con las de la ventana en memoria
            def work_topic(conn: Any) -> list[tuple]:
                return conn.execute(f"SELECT {cols} FROM news {clause} ORDER BY published_ms DESC, item_id LIMIT ?",
                                    [*params, NEWS_TOPIC_SCAN]).fetchall()

            rows = await asyncio.to_thread(ro_query, _require_history(), work_topic)
            db_items = [d for d in (_news_from_row(r) for r in rows) if match(d)]
            have = {d["item_id"] for d in db_items}
            mem = [d for d in window if d["item_id"] not in have]
            merged = [news_json(d, True) for d in db_items] + [news_json(d, False) for d in mem]
            merged.sort(key=lambda d: (-d["published_ms"], d["item_id"]))
            return page(len(merged), limit, offset, merged[offset:offset + limit],
                        sources={"db": len(db_items), "window_only": len(mem)}, scanned=len(rows),
                        scan_limit=NEWS_TOPIC_SCAN)

        total, rows, stored, extras = await asyncio.to_thread(ro_query, _require_history(), work)
        items = [news_json(_news_from_row(r), True) for r in rows]
        if extras:
            items += [news_json(d, False) for d in window if d["item_id"] not in stored]
            items.sort(key=lambda d: (-d["published_ms"], d["item_id"]))
            items = items[offset:offset + limit]
        return page(total + extras, limit, offset, items, sources={"db": total, "window_only": extras})

    # ---------------------------------------------------------------- historia

    async def _cold_read(table: str, a: int | None, b: int | None, work: Callable[[list[Any]], Any]) -> tuple[Any, Any]:
        """Lectura fria (Drive) de lo archivado de `table` en [a, b): (resultado, ColdRead) o (None, None).

        Corre en un hilo (rclone + gzip + sqlite). Drive caido / archivo alterado -> 503 claro; nunca datos
        parciales en silencio (con allow_partial, `work` devuelve lo que pudo y los errores van en la respuesta)."""
        if ctx.archive is None:
            return None, None
        entries = await asyncio.to_thread(ctx.archive.entries, table, a, b)
        if not entries:
            return None, None
        if len(entries) > MAX_COLD_FILES:
            raise HTTPException(status_code=400, detail=(
                f"el rango toca {len(entries)} archivos archivados en Drive (maximo {MAX_COLD_FILES} por consulta): "
                "acortar since/until"))
        from ..history.cold import ColdError

        try:
            return await asyncio.wait_for(asyncio.to_thread(work, entries), COLD_TIMEOUT_S)
        except TimeoutError:
            raise HTTPException(status_code=503, detail=(
                f"Drive tardo mas de {COLD_TIMEOUT_S:.0f} s en entregar lo archivado de {table}; reintentar en un "
                "rato (lo ya bajado queda en el cache)")) from None
        except ColdError as exc:
            raise HTTPException(status_code=503, detail=f"no se pudo leer de Drive lo archivado de {table}: {exc}") from None

    def _cold_fields(meta: Any, *, has_local: bool) -> dict[str, Any]:
        """`source` local|drive|mixed, detalle del archivo frio y `partial` con motivos si algo no se leyo."""
        if meta is None:
            return {"source": "local", "archive": None, "partial": False, "partial_reasons": []}
        return {"source": "mixed" if has_local else "drive", "archive": {**meta.meta(), "note": COLD_NOTE},
                "partial": bool(meta.errors), "partial_reasons": list(meta.errors)}

    @app.get("/api/history/summary")
    async def history_summary() -> dict[str, Any]:
        _require_history()
        view = await _history_view(ctx)
        upload = ctx.history.store.path.parent / "last_upload.json"
        try:
            last_upload = json.loads(upload.read_text()) if upload.is_file() else None
        except (OSError, ValueError):
            last_upload = {"error": "last_upload.json ilegible"}
        if isinstance(last_upload, dict) and "ts_ms" in last_upload:
            last_upload["ts_at"] = iso(last_upload["ts_ms"])
        return {**view, "last_upload": last_upload}

    @app.get("/api/history/bars")
    async def history_bars(
        symbol: str = Query(..., max_length=30),
        exchange: Literal["binance", "bybit", "okx", "hyperliquid"] | None = None,
        tf: Literal["1m", "5m", "15m", "1h"] = "1m",
        since: str | None = Query(None, description=f"default: until - {DEFAULT_BARS} barras"),
        until: str | None = Query(None, description="default: ahora"),
        combine: bool = Query(False, description="sumar exchanges en una sola serie (exchange='all')"),
        allow_partial: bool = Query(False, description="si un archivo de Drive falla: devolver el resto marcado partial"),
    ) -> dict[str, Any]:
        path = _require_history()
        sym = internal_symbol(symbol)
        tf_ms = TF_MS[tf]
        a, b = time_range(since, until)
        b = now_ms() if b is None else b
        a = b - DEFAULT_BARS * tf_ms if a is None else a
        if a >= b:
            raise HTTPException(status_code=400, detail="since debe ser anterior a until")
        a -= a % tf_ms  # barras completas: arranca en el borde de la temporalidad
        n_bars = math.ceil((b - a) / tf_ms)
        if n_bars > MAX_BARS:
            raise HTTPException(status_code=400, detail=(
                f"rango demasiado grande: {n_bars} barras de {tf} (maximo {MAX_BARS}); "
                "acortar since/until o usar una temporalidad mayor"))
        rows = await asyncio.to_thread(ro_query, path, lambda c: query_bars(c, sym, exchange, a, b, tf_ms))

        def keep(r: tuple) -> bool:  # fila de bars_1m: (exchange, symbol, minute_ms, ...)
            return r[1] == sym and (exchange is None or r[0] == exchange) and a <= r[2] < b

        # archivos frios de un dia UTC y barras de hasta 1 h: cada barra sale entera de un solo archivo
        cold_rows, meta = await _cold_read("bars_1m", a, b, lambda es: ctx.archive.per_file(
            "bars_1m", es, keep, lambda m: query_bars(m, sym, exchange, a, b, tf_ms), allow_partial=allow_partial))
        if cold_rows:
            rows = sorted([*rows, *cold_rows], key=lambda r: (r[1], r[0]))
        bars = [bar_json(r) for r in rows]
        exchanges = sorted({x["exchange"] for x in bars})
        if combine:
            bars = combine_bars(bars)
        return {"symbol": sym, "tf": tf, "tf_ms": tf_ms, "since_ms": a, "since_at": iso(a), "until_ms": b,
                "until_at": iso(b), "exchange": exchange, "combined": combine, "exchanges": exchanges,
                "count": len(bars), "bars": bars,
                **_cold_fields(meta, has_local=len(rows) > len(cold_rows or []))}

    @app.get("/api/history/liquidations")
    async def history_liquidations(
        symbol: str | None = Query(None, max_length=30),
        exchange: Literal["binance", "bybit", "okx", "hyperliquid"] | None = None,
        side: Literal["long", "short"] | None = Query(None, description="posicion liquidada"),
        since: str | None = None,
        until: str | None = None,
        min_usd: float = Query(0.0, ge=0),
        limit: int = Query(200, ge=1, le=MAX_LIQ_PAGE),
        offset: int = Query(0, ge=0, le=MAX_OFFSET),
        allow_partial: bool = Query(False, description="si un archivo de Drive falla: devolver el resto marcado partial"),
    ) -> dict[str, Any]:
        path = _require_history()
        a, b = time_range(since, until)
        sym = internal_symbol(symbol) if symbol else None
        where, params = [], []
        if symbol:
            where.append("symbol = ?")
            params.append(internal_symbol(symbol))
        if exchange:
            where.append("exchange = ?")
            params.append(exchange)
        if side:  # la orden de liquidacion de un long es SELL
            where.append("side = ?")
            params.append("sell" if side == "long" else "buy")
        if min_usd > 0:
            where.append("notional_usd >= ?")
            params.append(min_usd)
        if a is not None:
            where.append("ts_ms >= ?")
            params.append(a)
        if b is not None:
            where.append("ts_ms < ?")
            params.append(b)
        clause = f"WHERE {' AND '.join(where)}" if where else ""

        def work(conn: Any, lim: int = limit, off: int = offset) -> tuple[tuple, list[tuple]]:
            agg = conn.execute(
                "SELECT COUNT(*), SUM(CASE WHEN side = 'sell' THEN notional_usd ELSE 0 END), "
                f"SUM(CASE WHEN side = 'buy' THEN notional_usd ELSE 0 END) FROM liquidations {clause}", params).fetchone()
            rows = conn.execute(
                "SELECT exchange, symbol, ts_ms, side, price, qty, notional_usd, coverage FROM liquidations "
                f"{clause} ORDER BY ts_ms DESC LIMIT ? OFFSET ?", [*params, lim, off]).fetchall()
            return agg, rows

        meta = None
        archive_note = None
        local_n = 0
        if a is None:  # sin `since` no se baja nada de Drive: se avisa si hay historia archivada
            if ctx.archive is not None:
                older = await asyncio.to_thread(ctx.archive.entries, "liquidations", None, b)
                if older:
                    archive_note = (f"hay {len(older)} archivos de liquidaciones en Drive "
                                    f"({iso(older[0].start_ms)} a {iso(older[-1].end_ms)}): pedir `since` para incluirlos")
            agg, rows = await asyncio.to_thread(ro_query, path, work)
        else:
            want_side = None if side is None else ("sell" if side == "long" else "buy")

            def keep(r: tuple) -> bool:  # (exchange, symbol, ts_ms, side, price, qty, notional_usd, coverage)
                return ((sym is None or r[1] == sym) and (exchange is None or r[0] == exchange)
                        and (want_side is None or r[3] == want_side) and r[6] >= min_usd
                        and r[2] >= a and (b is None or r[2] < b))

            def cold_work(entries: list[Any]) -> tuple[tuple[tuple, list[tuple]], Any]:
                mem, res = ctx.archive.combined("liquidations", entries, keep, allow_partial=allow_partial)
                try:
                    return work(mem, offset + limit, 0), res
                finally:
                    mem.close()

            cold, meta = await _cold_read("liquidations", a, b, cold_work)
            if cold is None:
                agg, rows = await asyncio.to_thread(ro_query, path, work)
            else:
                lagg, lrows = await asyncio.to_thread(ro_query, path, lambda c: work(c, offset + limit, 0))
                cagg, crows = cold
                agg = (int(lagg[0]) + int(cagg[0]), (lagg[1] or 0.0) + (cagg[1] or 0.0), (lagg[2] or 0.0) + (cagg[2] or 0.0))
                rows = sorted([*lrows, *crows], key=lambda r: r[2], reverse=True)[offset:offset + limit]
                local_n = int(lagg[0])
        items = [{"exchange": e, "symbol": s, "ts_ms": t, "ts_at": iso(t), "side": sd,
                  "position": "long" if sd == "sell" else "short", "price": p, "qty": qty, "notional_usd": n,
                  "coverage": cov} for e, s, t, sd, p, qty, n, cov in rows]
        extra = _cold_fields(meta, has_local=meta is None or local_n > 0)
        if archive_note:
            extra["archive_note"] = archive_note
        return page(int(agg[0]), limit, offset, items,
                    totals={"n": int(agg[0]), "long_usd": agg[1] or 0.0, "short_usd": agg[2] or 0.0}, **extra)

    @app.get("/api/history/storage")
    async def history_storage() -> dict[str, Any]:
        """Almacenamiento por niveles: disco con umbral, caliente (VM) vs frio (Drive) por tabla, ultimo archivado."""
        path = _require_history()
        from ..history import archive as arch
        from ..history import catalog as cat
        from ..history.store import open_readonly

        cfg = arch.ArchiveConfig.from_env(history_db=path, checkpoints_db=ctx.checkpoint_db)

        def work() -> dict[str, Any]:
            conn = open_readonly(path)
            try:
                cold = cat.summary(conn)
                runs = cat.last_runs(conn)
                vac = {"auto_vacuum": {0: "none", 1: "full", 2: "incremental"}.get(
                    int(conn.execute("PRAGMA auto_vacuum").fetchone()[0]), "?"),
                       "freelist_bytes": arch.freelist_bytes(conn)}
            finally:
                conn.close()
            return {"disk": arch.disk_info(cfg.data_dir), "cold": cold, "runs": runs, "vacuum": vac,
                    "last_check": arch.read_status_file(cfg.data_dir),
                    "cache": ctx.archive.cache.stats() if ctx.archive is not None else None}

        info = await asyncio.to_thread(work)
        hist = await _history_summary(ctx)
        hot = hist[1] if hist else {}
        kl = hot.get("klines") or []
        kl1 = [k for k in kl if k.get("interval") == "1m"]
        hot_tables = {
            "bars_1m": hot.get("bars_1m"), "liquidations": hot.get("liquidations"), "news": hot.get("news"),
            "klines_1m": {"rows": sum(k["rows"] for k in kl1), "symbols": len(kl1),
                          "first_ms": min((k["first_ms"] for k in kl1), default=None),
                          "last_ms": max((k["last_ms"] for k in kl1), default=None)} if kl1 else None,
            "checkpoints": _file_info(Path(ctx.checkpoint_db)) if ctx.checkpoint_db is not None else None,
            "export": {"days": hot.get("export_days"), "last_day": hot.get("last_export_day")},
        }
        labels = {"bars_1m": "Barras de 1 min (propias)", "liquidations": "Liquidaciones", "news": "Noticias",
                  "klines_1m": "Velas 1m de Binance", "checkpoints": "Checkpoints del grafo",
                  "export": "Export diario local (data/export)"}
        cold = info["cold"]
        tables = []
        for key, label in labels.items():
            c = cold.get("export_local") if key == "export" else cold.get(key)
            if c:
                c = {**c, "first_at": iso(c["first_ms"]), "end_at": iso(c["end_ms"]),
                     "last_archived_at": iso(c["last_archived_ms"])}
            tables.append({"table": key, "label": label, "hot": hot_tables.get(key), "cold": c})
        d = info["disk"]
        runs = [{**r, "started_at": iso(r["started_ms"]), "finished_at": iso(r["finished_ms"])} for r in info["runs"]]
        return {
            "disk": {**d, "threshold_pct": cfg.threshold_pct, "target_pct": cfg.target_pct,
                     "over_threshold": d["used_pct"] >= cfg.threshold_pct},
            "tables": tables,
            "last_run": runs[0] if runs else None, "runs": runs, "last_check": info["last_check"],
            "history_db": {**info["vacuum"], "size_bytes": hot.get("size_bytes")},
            "cache": info["cache"],
            "remote": arch.join_remote(cfg.remote_base, cfg.archive_prefix) if cfg.remote_base else None,
            "remote_error": None if ctx.archive is None else ctx.archive.remote_error,
            "cold_reads": ctx.archive is not None,
            "keep_days": cfg.keep_days, "checkpoint_keep_days": cfg.checkpoint_keep_days,
            "protected": list(arch.PROTECTED_NAMES),
            "summary_age_s": round(time.time() - hist[0], 1) if hist else None,
        }

    # ---------------------------------------------------------------- acciones: analizar ahora

    analyze_jobs: dict[str, dict[str, Any]] = {}
    analyze_last: dict[str, float] = {}  # simbolo -> momento del ultimo pedido aceptado
    analyze_tasks: set[asyncio.Task] = set()

    def _analyze_view(job: dict[str, Any]) -> dict[str, Any]:
        return {k: job.get(k) for k in ("run_id", "symbol", "status", "detail", "n_hypotheses", "queued_at",
                                         "queued_ms", "started_ms", "finished_ms")} | {
            "cycle_url": f"/api/cycles/{job['run_id']}" if job["status"] not in ("queued", "running") else None}

    async def _run_analyze(job: dict[str, Any]) -> None:
        job["status"], job["started_ms"] = "running", now_ms()
        try:
            res = await ctx.analysis.run_symbols([job["symbol"]], reason="manual", run_id=job["run_id"])
            job.update(status=res.status, detail=res.detail, n_hypotheses=res.n_hypotheses)
        except Exception as exc:  # noqa: BLE001 - el estado del trabajo lo informa
            job.update(status="error", detail=f"{type(exc).__name__}: {exc}"[:500])
        job["finished_ms"] = now_ms()

    @app.post("/api/analyze", status_code=202)
    async def analyze(request: Request) -> Any:
        body = await action_body(request, AnalyzeBody)
        if ctx.analysis is None or not ctx.analysis.graph_enabled:
            raise HTTPException(status_code=503, detail="el grafo LLM esta deshabilitado (sin API key o analisis apagado)")
        sym = internal_symbol(body.symbol)
        if sym not in ctx.analysis.symbols:
            raise HTTPException(status_code=400, detail=f"simbolo no configurado: {body.symbol!r}")
        busy = [j for j in analyze_jobs.values() if j["status"] in ("queued", "running")]
        if busy:
            return JSONResponse(status_code=429, headers={"Retry-After": str(ANALYZE_BUSY_RETRY_S)}, content={
                "detail": f"ya hay un analisis manual en curso ({busy[0]['symbol']})",
                "retry_after_s": ANALYZE_BUSY_RETRY_S, "run_id": busy[0]["run_id"]})
        wait = ANALYZE_COOLDOWN_S - (time.time() - analyze_last.get(sym, -1e18))
        if wait > 0:
            return JSONResponse(status_code=429, headers={"Retry-After": str(math.ceil(wait))}, content={
                "detail": f"{sym} ya se analizo a mano hace menos de {ANALYZE_COOLDOWN_S / 60:.0f} min",
                "retry_after_s": math.ceil(wait)})
        queued = now_ms()
        run_id = f"manual-{queued}"
        job = {"run_id": run_id, "symbol": sym, "status": "queued", "detail": None, "n_hypotheses": None,
               "queued_ms": queued, "queued_at": iso(queued), "started_ms": None, "finished_ms": None}
        analyze_jobs[run_id] = job
        analyze_last[sym] = time.time()
        while len(analyze_jobs) > MAX_ANALYZE_JOBS:
            analyze_jobs.pop(next(iter(analyze_jobs)))
        task = asyncio.create_task(_run_analyze(job), name=f"analyze-{sym}")
        analyze_tasks.add(task)  # referencia fuerte: si no, la tarea puede recolectarse a mitad de camino
        task.add_done_callback(analyze_tasks.discard)
        return {"run_id": run_id, "symbol": sym, "queued_at": job["queued_at"], "queued_ms": queued, "status": "queued"}

    @app.get("/api/analyze/{run_id}")
    async def analyze_status(run_id: str = PathParam(..., max_length=120)) -> dict[str, Any]:
        if not RUN_ID.match(run_id):
            raise HTTPException(status_code=400, detail=f"run_id invalido: {run_id!r}")
        job = analyze_jobs.get(run_id)
        if job is not None:
            return _analyze_view(job)
        row = None if ctx.cycle_log is None else ctx.cycle_log.get(run_id)  # tras un reinicio: del historial
        if row is None:
            raise HTTPException(status_code=404, detail=f"analisis {run_id} no existe")
        return {"run_id": run_id, "symbol": (row["decisions"][0]["symbol"] if row["decisions"] else None),
                "status": row["status"], "detail": row["detail"], "n_hypotheses": row["n_hypotheses"],
                "queued_at": None, "queued_ms": None, "started_ms": None, "finished_ms": row["ts_ms"],
                "cycle_url": f"/api/cycles/{run_id}"}

    # ---------------------------------------------------------------- acciones: cola del laboratorio
    # (se registran ANTES que /api/lab/{strategy_id}: si no, "requests" se tomaria como un strategy_id)

    def _require_queue() -> Any:
        if ctx.lab_requests is None:
            raise HTTPException(status_code=503, detail="cola del laboratorio no disponible")
        return ctx.lab_requests

    @app.post("/api/lab/requests", status_code=201)
    async def lab_request_create(request: Request) -> Any:
        body = await action_body(request, LabRequestBody)
        return _create_lab_request(body)

    def _create_lab_request(body: LabRequestBody) -> Any:
        queue = _require_queue()
        lab_view = _lab_view(ctx)
        if not isinstance(lab_view, dict) or not isinstance(lab_view.get("strategies"), list):
            raise HTTPException(status_code=503, detail="no hay resumen del laboratorio publicado: no se pueden validar las estrategias")
        valid = sorted({str(s["strategy_id"]) for s in lab_view["strategies"] if s.get("strategy_id")})
        ids = list(dict.fromkeys(body.strategy_ids))
        if "*" in ids:
            if len(ids) > 1:
                raise HTTPException(status_code=400, detail='"*" va solo (todas las estrategias publicadas)')
            ids = valid
        unknown = [i for i in ids if i not in valid]
        if unknown:
            raise HTTPException(status_code=400, detail=f"estrategias desconocidas: {unknown} (validas: {valid})")
        configured = {binance_symbol(s) for s in ctx.config.get("symbols", [])}
        syms = list(dict.fromkeys(binance_symbol(s) for s in body.symbols))
        bad = [s for s in syms if s not in configured]
        if bad:
            raise HTTPException(status_code=400, detail=f"simbolos no configurados: {bad}")
        if queue.count("pending") >= MAX_PENDING_LAB_REQUESTS:
            return JSONResponse(status_code=429, content={
                "detail": f"ya hay {MAX_PENDING_LAB_REQUESTS} solicitudes pendientes: esperar a que el worker las procese",
                "retry_after_s": 300})
        return lab_request_json(queue.create(ids, syms, body.note.strip()))

    @app.get("/api/lab/requests")
    async def lab_requests_list(
        status: Literal["pending", "running", "done", "error"] | None = None,
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0, le=MAX_OFFSET),
    ) -> dict[str, Any]:
        queue = _require_queue()
        total, items = queue.list(status=status, limit=limit, offset=offset)
        return page(total, limit, offset, [lab_request_json(r) for r in items],
                    pending=queue.count("pending"), max_pending=MAX_PENDING_LAB_REQUESTS)

    def _request_or_404(request_id: str) -> dict[str, Any]:
        if not LAB_REQUEST_ID.match(request_id):
            raise HTTPException(status_code=400, detail=f"request_id invalido: {request_id!r}")
        r = _require_queue().get(request_id)
        if r is None:
            raise HTTPException(status_code=404, detail=f"solicitud {request_id} no existe")
        return r

    @app.get("/api/lab/requests/{request_id}")
    async def lab_request_detail(request_id: str = PathParam(..., max_length=64)) -> dict[str, Any]:
        r = _request_or_404(request_id)
        return lab_request_json(r, ctx.lab_requests.events(request_id))

    # editar la cola (etapa 4, 2026-12-08): cancelar una pendiente; reenviar (igual o cambiada) = solicitud NUEVA.
    # Las solicitudes son inmutables: "editar" = reenviar cambiada, y si la original seguia pendiente se cancela.
    def _lab_log(action: str, status: str, target: str, params: dict[str, Any], detail: str = "",
                 result: dict[str, Any] | None = None) -> None:
        if getattr(ctx, "manual", None) is not None:
            from ..paper.manual import ActionLog

            ActionLog(ctx.manual.log_path).record(action, status, target=target, params=params, detail=detail,
                                                  result=result, section="laboratorio")

    @app.post("/api/lab/requests/{request_id}/cancel")
    async def lab_request_cancel(request: Request, request_id: str = PathParam(..., max_length=64)) -> Any:
        body = await action_body(request, LabCancelBody)
        _request_or_404(request_id)
        from ..evaluation.lab_requests import LabRequestError

        try:
            r = ctx.lab_requests.cancel(request_id, body.note.strip())
        except LabRequestError as exc:
            _lab_log("cancelar", "rechazada", request_id, body.model_dump(), detail=str(exc))
            raise HTTPException(status_code=400, detail=str(exc)) from None
        _lab_log("cancelar", "ok", request_id, body.model_dump())
        return lab_request_json(r)

    @app.post("/api/lab/requests/{request_id}/resend", status_code=201)
    async def lab_request_resend(request: Request, request_id: str = PathParam(..., max_length=64)) -> Any:
        body = await action_body(request, LabResendBody)
        old = _request_or_404(request_id)
        new_body = LabRequestBody(strategy_ids=body.strategy_ids or old["strategy_ids"],
                                  symbols=body.symbols or old["symbols"],
                                  note=(body.note.strip() + f" (reenvio de {request_id[:8]})")[:500])
        out = _create_lab_request(new_body)
        if isinstance(out, JSONResponse):
            _lab_log("reenviar", "rechazada", request_id, body.model_dump(), detail="cola llena")
            return out
        replaced = False
        if old["status"] == "pending":
            from ..evaluation.lab_requests import LabRequestError

            try:
                ctx.lab_requests.cancel(request_id, f"reemplazada por {out['request_id'][:8]}")
                replaced = True
            except LabRequestError:  # el worker la tomo justo: queda corriendo, se declara
                pass
        _lab_log("reenviar", "ok", request_id, body.model_dump(),
                 result={"new": out["request_id"], "replaced": replaced})
        return {**out, "replaced": replaced, "resend_of": request_id}

    @app.get("/api/lab/requests/{request_id}/result")
    async def lab_request_result(request_id: str = PathParam(..., max_length=64)) -> Any:
        r = _request_or_404(request_id)
        path = ctx.lab_requests.results_dir / f"{request_id}.json"
        if r["status"] != "done" or not path.is_file():
            raise HTTPException(status_code=404, detail=f"la solicitud esta {r['status']}: todavia no hay resultado")
        try:
            return json_safe(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            raise HTTPException(status_code=500, detail=f"{path.name} ilegible") from None

    # ---------------------------------------------------------------- laboratorio

    _lab_detail_cache: dict[str, tuple[float, Any]] = {}

    @app.get("/api/lab")
    async def lab() -> dict[str, Any]:
        view = _lab_view(ctx)
        if view is None:
            raise HTTPException(status_code=404, detail="no hay resumen del laboratorio publicado (lab.publish --upload)")
        if not isinstance(view, dict) or not isinstance(view.get("strategies"), list):
            return view
        from ..lab.exits import ficha_json  # ficha de salidas (mapa aparte del Spec: no cambia spec_hash)

        return {**view, "strategies": [{**s, "exits": ficha_json(str(s.get("strategy_id")))} if isinstance(s, dict) else s
                                       for s in view["strategies"]]}

    @app.get("/api/lab/generated")
    async def lab_generated() -> dict[str, Any]:
        """Estrategias armadas por bloques (lab/builder.py): registro append-only + su resultado en el laboratorio
        si ya corrio (lab_summary.json). Sin pandas: solo lee el JSONL y valida."""
        from ..lab import builder as B

        path = (ctx.lab_summary_path.parent / "lab_generated.jsonl") if ctx.lab_summary_path is not None else B.registry_path()

        def work() -> dict[str, Any]:
            entries, warns = B.load_entries(path)
            view = _lab_view(ctx)
            done = {s.get("strategy_id"): s for s in (view or {}).get("strategies", []) if isinstance(s, dict)} \
                if isinstance(view, dict) else {}
            out = []
            for e in reversed(entries):  # las mas nuevas primero
                r = done.get(e["strategy_id"])
                out.append({"strategy_id": e["strategy_id"], "origin": e["origin"], "created_at": e["created_at"],
                            "note": e.get("note") or "", "describe": B.describe(e["spec"]), "spec": e["spec"],
                            "lab": None if r is None else {k: r.get(k) for k in (
                                "sharpe", "sharpe_ci95", "dsr", "trades", "max_drawdown", "total_return", "verdict")}})
            return json_safe({"registro": str(path), "avisos": warns, "bloques": {
                "timeframes": sorted(B.TIMEFRAMES), "entradas": ["breakout", "rsi", "ema_cross", "vwap_dev", "opening_range"],
                "filtros": ["daily_trend", "atr_pct", "session"], "direcciones": list(B.DIRECTIONS)}, "estrategias": out})

        return await asyncio.to_thread(work)

    # ---------------------------------------------------------------- investigacion semanal (Managed Agents)
    def _research_base() -> Path:
        if ctx.lab_summary_path is None:
            raise HTTPException(status_code=404, detail="investigacion no configurada")
        return ctx.lab_summary_path.parent

    @app.get("/api/research")
    async def research_index() -> Any:
        from ..research.managed import read_index

        return json_safe(read_index(_research_base()))

    @app.get("/api/research/{run_id}")
    async def research_report(run_id: str = PathParam(..., max_length=90)) -> Any:
        if not RESEARCH_RUN_ID.match(run_id):
            raise HTTPException(status_code=400, detail=f"run_id invalido: {run_id!r}")
        from ..research.managed import read_report

        r = read_report(_research_base(), run_id)
        if r is None:
            raise HTTPException(status_code=404, detail=f"sin corrida {run_id}")
        return json_safe(r)

    @app.get("/api/lab/{strategy_id}")
    async def lab_detail(strategy_id: str = PathParam(..., max_length=100)) -> Any:
        if not LAB_ID.match(strategy_id):
            raise HTTPException(status_code=400, detail=f"strategy_id de laboratorio invalido: {strategy_id!r}")
        if ctx.lab_summary_path is None:
            raise HTTPException(status_code=404, detail="laboratorio no configurado")
        path = ctx.lab_summary_path.parent / f"lab_detail_{strategy_id}.json"
        if not path.is_file():
            raise HTTPException(status_code=404, detail=f"sin detalle publicado para {strategy_id}")
        mtime = path.stat().st_mtime
        hit = _lab_detail_cache.get(strategy_id)
        if hit is None or hit[0] != mtime:  # se relee solo si el archivo cambio
            try:
                hit = (mtime, json_safe(json.loads(path.read_text(encoding="utf-8"))))
            except (OSError, ValueError):
                raise HTTPException(status_code=500, detail=f"{path.name} ilegible") from None
            _lab_detail_cache[strategy_id] = hit
        from ..lab.exits import ficha_json

        return {**hit[1], "exits": ficha_json(strategy_id)} if isinstance(hit[1], dict) else hit[1]

    # ---------------------------------------------------------------- paper trading (Freqtrade dry-run)

    paper_cache: dict[str, tuple[float, Any]] = {}
    paper_locks: dict[str, asyncio.Lock] = {}

    def _paper_sources() -> Any:
        if ctx.paper is None:
            raise HTTPException(status_code=503, detail="paper trading no configurado en este proceso")
        return ctx.paper

    INTRADAY_TIMEOUT_S = 150

    async def _paper_cached(key: str, ttl_s: float, fn: Callable[[], Any]) -> Any:
        """Lectura en otro hilo (conexion SQLite read-only propia y HTTP a Freqtrade), cache corto y una a la vez."""
        hit = paper_cache.get(key)
        if hit is not None and time.time() - hit[0] <= ttl_s:
            return hit[1]
        async with paper_locks.setdefault(key, asyncio.Lock()):
            hit = paper_cache.get(key)
            if hit is None or time.time() - hit[0] > ttl_s:
                hit = (time.time(), await asyncio.to_thread(fn))
                paper_cache[key] = hit
        return hit[1]

    def _paper_dump(src: Any) -> dict[str, Any]:
        """Volcado de la base de Freqtrade; 503 claro si Freqtrade no esta (sin base) o la base no se puede leer."""
        import sqlite3

        from ..paper import freqtrade_db as ftdb

        try:
            return ftdb.dump(src.db_path)
        except FileNotFoundError:
            raise HTTPException(status_code=503, detail=f"Freqtrade no esta: no existe la base del dry-run ({src.db_path})") from None
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail=f"no se pudo leer la base de Freqtrade: {exc}") from None

    def _paper_compare_file(src: Any) -> Any:
        path = src.summary_path
        if path is None or not Path(path).is_file():
            return None
        mtime = Path(path).stat().st_mtime
        hit = paper_cache.get("compare_file")
        if hit is None or hit[0] != mtime:
            try:
                hit = (mtime, json_safe(json.loads(Path(path).read_text(encoding="utf-8"))))
            except (OSError, ValueError):
                hit = (mtime, {"error": f"{Path(path).name} ilegible"})
            paper_cache["compare_file"] = hit
        return hit[1]

    def _compare_brief(cmp: Any) -> dict[str, Any] | None:
        if not isinstance(cmp, dict):
            return None
        if "error" in cmp:
            return {"error": cmp["error"]}
        latest = cmp.get("latest") or {}
        tot = latest.get("totals") or {}
        return {"generated_at": cmp.get("generated_at"), "status": latest.get("status"), "window": latest.get("window"),
                "paper_total": (tot.get("paper") or {}).get("total"), "sim_total": (tot.get("sim") or {}).get("total"),
                "diff": tot.get("diff"), "runs": len(cmp.get("history") or [])}

    async def _paper_brief() -> dict[str, Any] | None:
        """Para /api/summary: conteos de la base (cache 15 s, sin llamar a la API REST)."""
        if ctx.paper is None:
            return None
        src = ctx.paper

        def work() -> dict[str, Any]:
            from ..paper import freqtrade_db as ftdb

            try:
                return {"available": True, **ftdb.brief(_paper_dump(src))}
            except HTTPException as exc:
                return {"available": False, "error": exc.detail}

        out = await _paper_cached("brief", 15.0, work)
        return {**out, "compare": _compare_brief(_paper_compare_file(src))}

    app.state.paper_brief = _paper_brief  # lo usa /api/summary (registrado antes; se resuelve al atender el pedido)

    @app.get("/api/wallet")
    async def wallet() -> dict[str, Any]:
        """Tenencias personales de largo plazo (NO son estrategias: no entran al grafo ni al laboratorio).

        Archivo `wallet.json` en el directorio de datos de la VM (fuera de git): {"holdings": [{"asset": "XRP",
        "symbol": "XRP-USDT", "avg_price_usd": 2.5, "qty": null, "note": "..."}]}. `qty` es opcional: sin ella se
        informa el resultado en % por unidad. El precio actual es el mark medio de la ventana en memoria.
        """
        path = _wallet_path(ctx)
        if path is None or not path.exists():
            return {"configured": False, "path": None if path is None else str(path), "holdings": []}
        import json

        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=500, detail=f"wallet.json ilegible: {exc}") from exc
        marks = {} if ctx.memory is None else {
            sym: (sum(r["mark_by_source"].values()) / len(r["mark_by_source"])) if r["mark_by_source"] else None
            for sym, r in ctx.memory.summary().items()}
        out = []
        for h in raw.get("holdings") or []:
            avg, qty, price = h.get("avg_price_usd"), h.get("qty"), marks.get(h.get("symbol"))
            ok = isinstance(avg, (int, float)) and avg > 0 and isinstance(price, (int, float))
            out.append({**h, "price_usd": price,
                        "pnl_pct": (price / avg - 1) if ok else None,
                        "value_usd": price * qty if isinstance(qty, (int, float)) and price is not None else None,
                        "cost_usd": avg * qty if isinstance(qty, (int, float)) and isinstance(avg, (int, float)) else None,
                        "pnl_usd": (price - avg) * qty if ok and isinstance(qty, (int, float)) else None})
        return json_safe({"configured": True, "holdings": out, "ts_ms": now_ms()})

    @app.get("/api/paper")
    async def paper() -> dict[str, Any]:
        src = _paper_sources()

        def work() -> dict[str, Any]:
            from ..paper import freqtrade_db as ftdb

            d = _paper_dump(src)
            api = ftdb.api_snapshot(src.api_url, src.secrets_path, fetch=src.fetch) if src.api_url else \
                {"ok": False, "url": None, "error": "API de Freqtrade no configurada"}
            return json_safe(ftdb.paper_state(d, api=api, wallet_start=src.wallet))

        out = await _paper_cached("state", 10.0, work)
        cmp = _paper_compare_file(src)
        return {**out, "compare": _compare_brief(cmp),
                "frequi": {"url": "http://localhost:8081", "tunnel": "heatsignal-tunnel",
                           "help": "FreqUI escucha solo en 127.0.0.1:8081 de la VM y llega por el tunel permanente "
                                   "`heatsignal-tunnel` de la PC (se reconecta solo): `hs-ft-open` (o http://localhost:8081); "
                                   "estado con `hs-tunel`, reinicio con `hs-ft`; la clave sale con `hs-ft-pass`."}}

    @app.get("/api/paper/compare")
    async def paper_compare() -> Any:
        src = _paper_sources()
        cmp = _paper_compare_file(src)
        if cmp is None:
            raise HTTPException(status_code=404, detail="no hay comparacion publicada (python -m heatsignal.lab.paper_compare --upload en la PC)")
        if isinstance(cmp, dict) and "error" in cmp and len(cmp) == 1:
            raise HTTPException(status_code=500, detail=cmp["error"])
        return cmp

    # ---------------------------------------------------------------- alertas de oportunidad (alerts/)

    def _alert_store() -> Any:
        if ctx.alerts_db is None:
            raise HTTPException(status_code=503, detail="alertas no configuradas en este proceso")
        from ..alerts.store import AlertStore

        return AlertStore(ctx.alerts_db, timeout_s=5.0)

    def _executor_view(store: Any) -> dict[str, Any]:
        """Ejecutor en la demo (alerts/executor.py): si hay clave cargada (sin exponerla), posiciones virtuales por
        estrategia, ultimos eventos (fills, rechazos, candado, conciliacion)."""
        from ..alerts import executor as X

        keys = X.default_config().keys_path
        try:
            X.read_keys(keys)
            keys_ok, keys_msg = True, None
        except (X.DemoLockError, OSError, ValueError) as exc:
            keys_ok, keys_msg = False, str(exc)
        book = X.ExecBook(store)
        pos = [{"strategy_id": k[0], "symbol": k[1], **v} for k, v in book.positions().items()]
        events = book.recent(40)
        last_lock = next((e for e in events if e["kind"] == "candado"), None)
        last_fill = next((e for e in events if e["kind"] == "fill"), None)
        return {"keys_path": str(keys), "keys_ok": keys_ok, "keys_msg": keys_msg,
                "bloqueado": last_lock if last_lock and (last_fill is None or last_lock["id"] > last_fill["id"]) else None,
                "abiertas": [p for p in pos if p["qty"]], "realizado": sum(p["realized"] for p in pos),
                "comisiones": sum(p["fees"] for p in pos), "eventos": events,
                "conciliacion": next((e["detail"] for e in events if e["kind"] == "conciliacion"), None),
                "limites": {"notional_usdt": X.ExecConfig.notional_usdt, "max_open": X.ExecConfig.max_open,
                            "max_gross_usdt": X.ExecConfig.max_gross_usdt, "max_entry_age_min": X.ExecConfig.max_entry_age_s // 60}}

    @app.get("/api/alerts")
    async def alerts_list(hours: int = Query(48, ge=1, le=24 * 30), strategy: str | None = Query(None, max_length=100),
                          symbol: str | None = Query(None, max_length=20),
                          kind: Literal["entrada", "salida", "giro"] | None = None,
                          limit: int = Query(300, ge=1, le=2000)) -> dict[str, Any]:
        """Alertas de oportunidad (cambios de objetivo de cada estrategia sobre velas cerradas), con su estado en el
        laboratorio y en el bot paper, las acciones (enviada / auto / descartada / ejecutada) y el interruptor de
        automatico por estrategia. Sin base todavia: lista vacia y `configured: false`."""
        if ctx.alerts_db is None or not Path(ctx.alerts_db).is_file():
            return {"configured": False, "alerts": [], "runs": [], "auto": {}, "ts_ms": now_ms(),
                    "nota": "el motor de alertas todavia no corrio (heatsignal-alerts.timer, cada 5 min)"}

        def work() -> dict[str, Any]:
            store = _alert_store()
            try:
                since = now_ms() - hours * 3_600_000
                rows = store.recent(limit=limit, since_ms=since, strategy_id=strategy, symbol=symbol, kind=kind)
                return json_safe({"configured": True, "ts_ms": now_ms(), "hours": hours, "alerts": rows,
                                  "runs": store.runs(12), "auto": store.auto_map(), "queued": len(store.queued()),
                                  "ejecutor": _executor_view(store),
                                  "nota": "Las alertas no abren hipotesis. Lo mandado a la demo lo opera el ejecutor "
                                          "(cuenta demo de Bybit aparte, fondos ficticios; nunca plata real)."})
            finally:
                store.close()

        return await asyncio.to_thread(work)

    @app.post("/api/alerts/{alert_id}/action")
    async def alerts_action(request: Request, alert_id: str = PathParam(..., max_length=16)) -> Any:
        body = await action_body(request, AlertActionBody)
        if not ALERT_ID.match(alert_id):
            raise HTTPException(status_code=400, detail="alert_id invalido")

        def work() -> Any:
            from ..alerts.store import AlertError

            store = _alert_store()
            try:
                return json_safe(store.act(alert_id, body.action, origin="panel"))
            except AlertError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None
            finally:
                store.close()

        return await asyncio.to_thread(work)

    @app.post("/api/alerts/auto")
    async def alerts_auto(request: Request) -> Any:
        body = await action_body(request, AlertAutoBody)
        if not LAB_ID.match(body.strategy_id):
            raise HTTPException(status_code=400, detail="strategy_id invalido")

        def work() -> Any:
            store = _alert_store()
            try:
                store.set_auto(body.strategy_id, body.enabled, origin="panel")
                return {"strategy_id": body.strategy_id, "auto": body.enabled, "auto_map": store.auto_map()}
            finally:
                store.close()

        return await asyncio.to_thread(work)

    @app.get("/api/paper/demo")
    async def paper_demo() -> dict[str, Any]:
        """donchian-ensemble-v1 en la demo de Bybit (ordenes reales, fondos ficticios) y su comparacion operacion por
        operacion contra el dry-run de Binance. Sin la base de la demo: `configured: false` y los pasos para armarla."""
        src = ctx.demo
        setup = ["Bybit: entrar a la cuenta real, pasar a 'Demo Trading' (cuenta aparte, con su propio usuario) y en el "
                 "avatar -> API crear una clave (lectura + operar contratos; sin retiros). No usar claves de Testnet.",
                 "Pegar la clave y el secreto en ~/heatsignal/freqtrade/config.bybitdemo.secrets.json (fuera de git).",
                 "systemctl --user enable --now heatsignal-freqtrade-bybitdemo"]
        if src is None or not Path(src.db_path).is_file():
            return {"configured": False, "db": None if src is None else str(src.db_path), "setup": setup}

        def work() -> dict[str, Any]:
            from ..paper import freqtrade_db as ftdb

            d = _paper_dump(src)
            api = ftdb.api_snapshot(src.api_url, src.secrets_path, fetch=src.fetch) if src.api_url else \
                {"ok": False, "url": None, "error": "API de la demo no configurada"}
            state = ftdb.paper_state(d, api=api, wallet_start=src.wallet)
            vs = None
            if ctx.paper is not None:
                try:
                    vs = ftdb.demo_vs_dryrun(d, _paper_dump(ctx.paper))
                except HTTPException as exc:
                    vs = {"error": exc.detail}
            return json_safe({"configured": True, **state, "vs_dryrun": vs,
                              "nota": "Demo de Bybit: ordenes reales contra el libro de Bybit con fondos ficticios. "
                                      "La comparacion es contra el dry-run de Binance (misma estrategia): parte de la "
                                      "diferencia de precio es el spread entre exchanges, no slippage."})

        return await _paper_cached("demo", 10.0, work)

    # Temporalidad -> (etiqueta, clase de Freqtrade). La ficha de salidas de cada clase vive en lab/exits.py
    # (FREQTRADE_EXITS) y un test la compara con el archivo de la estrategia, asi que aca solo va el nombre.
    INTRADIA_BOTS = {"30m": ("Bybit 30m (dry-run)", "Donchian30mV1"),
                     "1h": ("Bybit 1h (dry-run)", "Donchian1hV1")}
    INTRADIA_LABEL = {k: v[0] for k, v in INTRADIA_BOTS.items()}

    @app.get("/api/paper/intradia")
    async def paper_intradia_list() -> dict[str, Any]:
        """Que bots intradia hay configurados, para que el panel sepa cuales pedir sin tenerlos hardcodeados."""
        return {"bots": [{"clave": k, "label": INTRADIA_LABEL.get(k, k), "estrategia": INTRADIA_BOTS.get(k, (None, None))[1],
                          "configurado": Path(src.db_path).is_file()}
                         for k, src in sorted(ctx.intradia.items())]}

    @app.get("/api/paper/intradia/{clave}")
    async def paper_intradia(clave: str) -> dict[str, Any]:
        """La regla del canal con HORIZONTE CORTO, en dry-run sobre datos reales de Bybit (2026-12-31).

        Por que dry-run y no la demo: la cuenta demo de Bybit tiene UNA posicion por simbolo, asi que tres bots
        con ordenes reales se pisarian el TP/SL entre si (tpslMode 'Full' aplica a la posicion entera). El de 4h
        sigue mandando ordenes de verdad y es el control de ejecucion; estos dos existen para generar muestra.
        """
        src = ctx.intradia.get(clave)
        if src is None:
            raise HTTPException(status_code=404, detail=f"no hay bot intradia '{clave}'; hay {sorted(ctx.intradia)}")
        setup = [f"systemctl --user enable --now heatsignal-freqtrade-bybit{clave}",
                 "No necesita claves de Bybit: es dry-run y solo lee datos publicos. El usuario y la clave de "
                 f"FreqUI se generan con deploy/gen-freqtrade-intradia-secrets.sh {clave}."]
        if not Path(src.db_path).is_file():
            return {"configured": False, "db": str(src.db_path), "setup": setup}

        def work() -> dict[str, Any]:
            from ..paper import freqtrade_db as ftdb

            d = _paper_dump(src)
            api = ftdb.api_snapshot(src.api_url, src.secrets_path, fetch=src.fetch) if src.api_url else \
                {"ok": False, "url": None, "error": "API del bot intradia no configurada"}
            state = ftdb.paper_state(d, api=api, wallet_start=src.wallet)
            return json_safe({"configured": True, "clave": clave, "label": INTRADIA_LABEL.get(clave, clave),
                              **state,
                              "nota": f"Canales de 20/40/80/160 VELAS de {clave}: el horizonte es "
                                      f"{'3,3 dias' if clave == '30m' else '6,7 dias'} en vez de los 26,7 del bot de "
                                      "4h, por eso opera mucho mas seguido. Dry-run: precios reales de Bybit, "
                                      "llenado simulado por Freqtrade (no mide slippage; eso lo mide el de 4h)."})

        return await _paper_cached(f"intradia_{clave}", 10.0, work)

    @app.get("/api/paper/hypotheses")
    async def paper_hypotheses() -> Any:
        """Hipotesis de 1h mandadas al Freqtrade de hipotesis (dry-run) y su comparacion con la resolucion."""
        src = ctx.hyp_bridge
        if src is None:
            raise HTTPException(status_code=503, detail="puente de hipotesis a Freqtrade no configurado en este proceso")

        def work() -> Any:
            import sqlite3

            from ..paper import freqtrade_db as ftdb
            from ..paper import ft_bridge_view as fbv

            api = ftdb.api_snapshot(src.api_url, src.secrets_path, fetch=src.fetch) if src.api_url else None
            try:
                return json_safe(fbv.overview(src.bridge_db, src.eval_db, src.ft_db, api=api))
            except FileNotFoundError as exc:
                raise HTTPException(status_code=503, detail=f"{exc} (el puente todavia no corrio: heatsignal-ft-bridge.timer)") from None
            except sqlite3.Error as exc:
                raise HTTPException(status_code=503, detail=f"no se pudo leer la base del puente o de evaluacion: {exc}") from None

        return await _paper_cached("hyp_bridge", 10.0, work)

    # ---------------------------------------------------------------- bot propio de paper trading (lote 3)

    def _paperbot_read(fn: Callable[[Path], Any]) -> Callable[[], Any]:
        """Lectura read-only de paperbot.sqlite (paperbot/view.py, sin pandas) con errores claros."""
        import sqlite3

        def work() -> Any:
            if ctx.paperbot_db is None:
                raise HTTPException(status_code=503, detail="bot de paper trading no configurado en este proceso")
            try:
                return json_safe(fn(Path(ctx.paperbot_db)))
            except FileNotFoundError:
                raise HTTPException(status_code=503, detail=f"el bot de paper trading todavia no corrio: no existe {ctx.paperbot_db} "
                                    "(heatsignal-paperbot.timer)") from None
            except sqlite3.Error as exc:
                raise HTTPException(status_code=503, detail=f"no se pudo leer la base del bot: {exc}") from None
        return work

    @app.get("/api/paperbot")
    async def paperbot() -> Any:
        from ..paperbot import view as pbv

        out = await _paper_cached("paperbot", 10.0, _paperbot_read(pbv.overview))
        lab = _lab_view(ctx)  # veredicto del backtest junto a cada estrategia del paper
        return {**out, "lab_generated_at": lab.get("generated_at") if isinstance(lab, dict) else None,
                "strategies": [{**s, "lab": pbv.lab_verdict(lab, s["strategy_id"], s.get("spec_hash"))}
                               for s in out.get("strategies") or []]}

    # ---------------------------------------------------------------- en vivo: 5m/15m + hipotesis abiertas (2026-11-19)

    def _live_provider() -> Any:
        prov = getattr(ctx.analysis, "live", None) if ctx.analysis is not None else None
        if prov is None and ctx.db_paths.get("history"):
            from ..history.live import LiveCandleProvider

            prov = LiveCandleProvider(ctx.db_paths["history"])
        return prov

    def _live_symbols() -> list[str]:
        if ctx.analysis is not None and getattr(ctx.analysis, "_symbols", None):
            return list(ctx.analysis._symbols)
        out = []
        for s in ctx.config.get("symbols", []):
            b = binance_symbol(s)
            out.append(f"{b[:-4]}-USDT" if b.endswith("USDT") else b)
        return out

    def _live_open() -> dict[str, list[dict[str, Any]]]:
        """Hipotesis abiertas por simbolo (en el hilo del event loop: el registry no es thread-safe)."""
        from ..evaluation.pending_store import HypothesisStatus

        open_by: dict[str, list[dict[str, Any]]] = {}
        if ctx.store is None:
            return open_by
        _, recs = ctx.store.query(status=HypothesisStatus.PENDING, limit=200)
        for rec in recs:
            h = rec.hypothesis
            s = ctx.registry.get(h.strategy_id) if ctx.registry is not None else None
            open_by.setdefault(h.symbol, []).append({
                "hypothesis_id": str(h.hypothesis_id), "symbol": h.symbol,
                "direction": getattr(h.direction, "value", str(h.direction)),
                "entry_price": float(h.entry_reference_price), "created_ms": int(h.created_at.timestamp() * 1000),
                "due_ms": int(rec.due_at.timestamp() * 1000), "strategy_id": str(h.strategy_id),
                "strategy": s.description.split(":", 1)[0] if s is not None else None, "timeframe": h.timeframe})
        return open_by

    def _live_work(open_by: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
        prov = _live_provider()
        if prov is None:
            raise HTTPException(status_code=503, detail="velas en vivo apagadas (HEATSIGNAL_LIVE=0 o sin base historica)")
        now_ms = int(time.time() * 1000)
        symbols = []
        for sym in _live_symbols():
            live, hyps = prov.monitor(sym, open_by.get(sym, []), now_ms)
            symbols.append({"symbol": sym, "live": live.model_dump(), "hypotheses": hyps})
        n_alerts = sum(len(h["alerts"]) for s in symbols for h in s["hypotheses"])
        return {"ts_ms": now_ms, "model_id": "live-5m15m-v1", "open_hypotheses": sum(len(v) for v in open_by.values()),
                "alerts": n_alerts, "symbols": symbols,
                "nota": "velas de 5m/15m cerradas con bars_1m propios; solo apoyo y monitoreo: no abren ni cierran "
                        "hipotesis (la resolucion es la del evaluador al vencimiento)"}

    @app.get("/api/live")
    async def live_view() -> Any:
        hit = paper_cache.get("live")
        if hit is not None and time.time() - hit[0] <= 20.0:
            return hit[1]
        open_by = _live_open()
        return json_safe(await _paper_cached("live", 20.0, lambda: _live_work(open_by)))

    # ---------------------------------------------------------------- velas chicas del dia (intraday-day-v1, 2026-12-07)

    def _intraday_work() -> dict[str, Any]:
        import json as _json
        import subprocess
        import sys

        if not ctx.db_paths.get("history"):
            raise HTTPException(status_code=503, detail="velas del dia apagadas (sin base historica)")
        # Proceso aparte y con prioridad baja: el calculo (Python puro) no le saca el GIL ni CPU a la ingesta.
        cmd = ["nice", "-n", "10", sys.executable, "-m", "heatsignal.history.intraday", str(ctx.db_paths["history"]),
               str(ctx.db_paths.get("macro") or ""), *_live_symbols()]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=INTRADAY_TIMEOUT_S, check=False)
        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=503, detail=f"velas del dia: el calculo tardo mas de {INTRADAY_TIMEOUT_S} s") from None
        if res.returncode != 0:
            tail = (res.stderr or "").strip().splitlines()[-1:] or ["sin detalle"]
            raise HTTPException(status_code=503, detail=f"velas del dia: fallo el calculo ({tail[0][:200]})")
        out = _json.loads(res.stdout)
        out["nota"] = ("velas de 1m/5m/15m cerradas del dia UTC: precio de Binance; flujo, liquidaciones, funding y OI "
                       "de los 4 exchanges. Descriptivo: no abre ni cierra hipotesis y no es una senal")
        return out

    @app.get("/api/intraday")
    async def intraday_view() -> Any:
        return json_safe(await _paper_cached("intraday", 120.0, _intraday_work))

    # ---------------------------------------------------------------- rangos de apertura por sesion (orb-v1, 2026-12-08)

    def _orb_work() -> dict[str, Any]:
        import json as _json
        import subprocess
        import sys

        if not ctx.db_paths.get("history"):
            raise HTTPException(status_code=503, detail="rangos de apertura apagados (sin base historica)")
        cmd = ["nice", "-n", "10", sys.executable, "-m", "heatsignal.history.orb", str(ctx.db_paths["history"]),
               *_live_symbols()]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=INTRADAY_TIMEOUT_S, check=False)
        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=503, detail=f"rangos de apertura: tardo mas de {INTRADAY_TIMEOUT_S} s") from None
        if res.returncode != 0:
            tail = (res.stderr or "").strip().splitlines()[-1:] or ["sin detalle"]
            raise HTTPException(status_code=503, detail=f"rangos de apertura: fallo el calculo ({tail[0][:200]})")
        out = _json.loads(res.stdout)
        out["nota"] = ("rango de los primeros 30 min de cada sesion y primer cierre de 1m fuera (precio de Binance). "
                       "Descriptivo: cuenta lo que paso en los ultimos 30 dias, no es una senal ni abre operaciones")
        return out

    @app.get("/api/orb")
    async def orb_view() -> Any:
        return json_safe(await _paper_cached("orb", 120.0, _orb_work))

    # Operaciones manuales y limites de riesgo (2026-12-08): api/manual_api.py
    from .manual_api import register_manual

    register_manual(app, ctx, json_safe)
    # Registro de actividad para el Resumen (2026-12-08): api/activity_api.py
    from .activity_api import register_activity

    register_activity(app, ctx, json_safe)
    # Editar estrategias (etapa 3): pausar, reanudar, archivar, version nueva
    from .strategy_edit_api import register_strategy_edit

    register_strategy_edit(app, ctx, json_safe, action_body)
    # Notas y etiquetas de hipotesis y ciclos (etapa 5)
    from .notes_api import register_notes

    register_notes(app, ctx, action_body)
    # Mesa de traders autonomos (2026-12-09): api/desks_api.py
    from .desks_api import register_desks

    register_desks(app, ctx, json_safe)

    # Enviar estrategias del laboratorio al bot (2026-11-19). Se registran ANTES que /api/paperbot/{strategy_id}.
    # Entran como 'seguimiento' (no deciden), "desde hoy", con los parametros que eligio el laboratorio.
    _enroll_lock = asyncio.Lock()

    _probe_cache: dict[tuple[str, str], str | None] = {}

    def _enroll_candidates(probe: int | None = None) -> dict[str, Any]:
        from ..lab.strategies import CATALOG  # trae pandas (se llama en un hilo)
        from ..paperbot import params as P

        bot_data = {"klines", "funding"}  # lo que el bot arma por hora (paperbot/engine.py): sin metrics de 5m

        lab = _lab_view(ctx)
        if not isinstance(lab, dict) or not isinstance(lab.get("strategies"), list):
            raise HTTPException(status_code=503, detail="no hay resumen del laboratorio publicado (lab.publish --local)")
        try:
            running = P.load(P.PARAMS_PATH)  # se lee en cada llamada (los tests lo redirigen)
        except P.ParamsError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from None
        base = ctx.lab_summary_path.parent if ctx.lab_summary_path else None
        items = []
        for s in lab["strategies"]:
            sid = str(s.get("strategy_id") or "")
            if not LAB_ID.match(sid) or sid in running:
                continue
            prog = s.get("veredicto_programa") if isinstance(s.get("veredicto_programa"), dict) else {}
            spec = CATALOG[sid][0] if sid in CATALOG else None
            why = ("no esta en el catalogo del laboratorio" if spec is None
                   else "no es backtesteable" if not spec.backtestable
                   else f"usa datos que el bot no tiene: {sorted(set(spec.needs) - bot_data)}"
                   if not set(spec.needs) <= bot_data else None)
            if why is None and s.get("spec_hash") and s.get("spec_hash") != spec.spec_hash():
                why = "el resultado del laboratorio es de otra version de la regla"
            items.append({"strategy_id": sid, "enviable": why is None, "motivo": why, "description": s.get("description"), "family": s.get("family"),
                          "direction": s.get("direction"), "sharpe": s.get("sharpe"), "sharpe_ci95": s.get("sharpe_ci95"),
                          "dsr": s.get("dsr"), "trades": s.get("trades"), "max_drawdown": s.get("max_drawdown"),
                          "pasa_lab": bool((s.get("verdict") or {}).get("pasa")), "pasa_programa": bool(prog.get("pasa")),
                          "has_detail": bool(base and (base / f"lab_detail_{sid}.json").is_file())})
        items.sort(key=lambda x: -(x["sharpe"] if isinstance(x["sharpe"], (int, float)) else float("-inf")))
        if probe is not None:  # prueba con los datos del bot (cacheada por version de la regla): las mejores `probe`
            from ..paperbot.engine import probe_rule

            left = probe
            for x in items:
                if left <= 0:
                    break
                if not x["enviable"] or not x["has_detail"]:
                    continue
                left -= 1
                spec, rule = CATALOG[x["strategy_id"]][0], CATALOG[x["strategy_id"]][1]
                key = (x["strategy_id"], spec.spec_hash())
                if key not in _probe_cache:
                    try:
                        d = json.loads((base / f"lab_detail_{x['strategy_id']}.json").read_text(encoding="utf-8"))
                        chosen = P.params_from_lab_detail(d, spec)[0] if spec.grid else {}
                        _probe_cache[key] = probe_rule(rule, {**spec.params, **chosen}, list(d.get("symbols") or []))
                    except (OSError, ValueError, P.ParamsError) as exc:
                        _probe_cache[key] = str(exc)
                if _probe_cache[key]:
                    x["enviable"], x["motivo"] = False, _probe_cache[key]
        return {"lab_generated_at": lab.get("generated_at"), "running": len(running), "items": items}

    @app.get("/api/paperbot/candidates")
    async def paperbot_candidates(all: bool = False) -> Any:  # noqa: A002 - nombre del parametro de la URL
        # por defecto se prueban las 15 mejores (lo que muestra el panel); ?all=1 prueba todas (unos segundos)
        return json_safe(await asyncio.to_thread(_enroll_candidates, 10_000 if all else 15))

    @app.post("/api/paperbot/enroll", status_code=201)
    async def paperbot_enroll(request: Request) -> Any:
        body = await action_body(request, PaperbotEnrollBody)
        ids = list(dict.fromkeys(body.strategy_ids))
        bad = [i for i in ids if not LAB_ID.match(i)]
        if bad:
            raise HTTPException(status_code=400, detail=f"strategy_id invalido: {bad}")

        def work() -> dict[str, Any]:
            from ..lab.strategies import CATALOG
            from ..paperbot import params as P

            cands = {c["strategy_id"]: c for c in _enroll_candidates()["items"]}
            unknown = [i for i in ids if i not in cands]
            if unknown:
                raise HTTPException(status_code=400, detail=f"no se pueden enviar (ya corren en el bot o no estan en el "
                                                            f"laboratorio): {unknown}")
            blocked = {i: cands[i]["motivo"] for i in ids if not cands[i]["enviable"]}
            if blocked:
                raise HTTPException(status_code=400, detail=f"no se pueden enviar: {blocked}")
            base = ctx.lab_summary_path.parent
            added, errors = [], {}
            for sid in ids:
                try:
                    detail = json.loads((base / f"lab_detail_{sid}.json").read_text(encoding="utf-8"))
                    spec, rule = CATALOG[sid][0], CATALOG[sid][1]
                    chosen = P.params_from_lab_detail(detail, spec)[0] if spec.grid else {}
                    from ..paperbot.engine import probe_rule

                    err = probe_rule(rule, {**spec.params, **chosen}, list(detail.get("symbols") or []))
                    if err:
                        raise P.ParamsError(err)
                    entry = P.enroll(sid, CATALOG[sid][0], detail, sharpe=cands[sid]["sharpe"], note=body.note.strip(),
                                     path=P.PARAMS_PATH)
                    added.append({"strategy_id": sid, **entry})
                except (OSError, ValueError, P.ParamsError) as exc:
                    errors[sid] = str(exc)
            return {"added": added, "errors": errors,
                    "nota": "entran en la proxima corrida del bot (:02 UTC) como seguimiento; params.json quedo "
                            "modificado: commitear el cambio"}

        async with _enroll_lock:
            out = await asyncio.to_thread(work)
        if not out["added"]:
            raise HTTPException(status_code=400, detail=f"no se agrego ninguna: {out['errors']}")
        return json_safe(out)

    @app.get("/api/paperbot/{strategy_id}")
    async def paperbot_detail(strategy_id: str = PathParam(..., max_length=100)) -> Any:
        if not LAB_ID.match(strategy_id):
            raise HTTPException(status_code=400, detail=f"strategy_id invalido: {strategy_id!r}")
        from ..paperbot import view as pbv

        out = await _paper_cached("paperbot:" + strategy_id, 10.0,
                                  _paperbot_read(lambda p: pbv.strategy_detail(p, strategy_id)))
        if out is None:
            raise HTTPException(status_code=404, detail=f"el bot no tiene datos de {strategy_id}")
        return {**out, "lab": pbv.lab_verdict(_lab_view(ctx), strategy_id, out.get("spec_hash"))}

    # ---------------------------------------------------------------- revision semanal (paper/weekly.py)

    def _weekly_read(fn: Callable[[Path], Any]) -> Callable[[], Any]:
        import sqlite3

        def work() -> Any:
            if ctx.weekly_db is None:
                raise HTTPException(status_code=503, detail="revision semanal no configurada en este proceso")
            try:
                return json_safe(fn(Path(ctx.weekly_db)))
            except FileNotFoundError:
                raise HTTPException(status_code=503, detail=f"no existe la base de evaluacion ({ctx.weekly_db})") from None
            except sqlite3.Error as exc:
                raise HTTPException(status_code=503, detail=f"no se pudo leer weekly_reviews: {exc}") from None
        return work

    @app.get("/api/weekly")
    async def weekly(limit: int = Query(52, ge=1, le=260, description="semanas del historial")) -> Any:
        """Revisiones semanales cerradas (lo mas nuevo primero) + la ultima completa con la comparacion semana contra semana."""
        from ..paper import weekly as wk

        return await _paper_cached(f"weekly:{limit}", 30.0, _weekly_read(lambda p: wk.list_reviews(p, limit)))

    @app.get("/api/weekly/{week}")
    async def weekly_detail(week: str = PathParam(..., max_length=10)) -> Any:
        from ..paper import weekly as wk

        if not WEEK_ID.match(week):
            raise HTTPException(status_code=400, detail=f"semana invalida: {week!r} (formato 2026-W42)")
        try:
            wk.week_bounds(week)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        out = await _paper_cached("weekly:" + week, 30.0, _weekly_read(lambda p: wk.get_review(p, week)))
        if out is None:
            raise HTTPException(status_code=404, detail=f"la semana {week} no esta cerrada (heatsignal-weekly.timer)")
        return out

    # ---------------------------------------------------------------- mercado (ventana en memoria)

    @app.get("/api/market/{symbol}")
    async def market(
        symbol: str = PathParam(..., max_length=30),
        trades: int = Query(50, ge=0, le=500, description="ultimos trades a incluir"),
        liquidations: int = Query(50, ge=0, le=500, description="ultimas liquidaciones a incluir"),
    ) -> dict[str, Any]:
        if ctx.memory is None:
            raise HTTPException(status_code=503, detail="ventana en memoria no disponible (modo persistent)")
        sym = internal_symbol(symbol)
        if sym not in _configured_symbols() and sym not in ctx.memory.symbols():
            raise HTTPException(status_code=404, detail=f"simbolo no configurado: {symbol!r}")
        now = now_ms()

        # ticker por exchange: ultimo valor NO nulo de cada campo (los exchanges mandan campos por separado)
        fields = ("mark_price", "last_price", "funding_rate", "open_interest", "open_interest_usd")
        per_ex: dict[str, dict[str, Any]] = {}
        for ev in ctx.memory.tail("ticker", sym, 30_000):
            row = per_ex.setdefault(ev.source.value, {})
            rest = getattr(ev, "coverage", "stream") == "rest_poll"  # OI por REST: no prueba que el WS este vivo
            if not rest and "ts_ms" not in row:
                row["ts_ms"] = ev.ts_ingest_ms
            for f in fields:
                v = getattr(ev, f)
                if v is not None and f not in row:
                    row[f] = v
                    row[f + "_ts_ms"] = ev.ts_ingest_ms
                    if f.startswith("open_interest") and "oi_source" not in row:
                        row["oi_source"] = "rest_poll" if rest else "stream"
        exchanges = {}
        for ex, row in sorted(per_ex.items()):
            oi_usd = row.get("open_interest_usd")
            if oi_usd is None and row.get("open_interest") is not None:
                ref = row.get("mark_price") or row.get("last_price")
                oi_usd = None if ref is None else row["open_interest"] * ref
            exchanges[ex] = {
                "mark": row.get("mark_price"), "last": row.get("last_price"), "funding_8h": row.get("funding_rate"),
                "open_interest": row.get("open_interest"), "oi_usd": oi_usd,
                "oi_source": row.get("oi_source"),
                "oi_age_s": None if not (t := row.get("open_interest_usd_ts_ms") or row.get("open_interest_ts_ms"))
                else round((now - t) / 1000, 1),
                "ts_ms": row.get("ts_ms"), "ts_at": iso(row["ts_ms"]) if row.get("ts_ms") else None,
                "age_s": round((now - row["ts_ms"]) / 1000, 1) if row.get("ts_ms") else None,
                "funding_age_s": None if "funding_rate_ts_ms" not in row else round((now - row["funding_rate_ts_ms"]) / 1000, 1),
            }
        marks = [e["mark"] for e in exchanges.values() if e["mark"] is not None]
        fundings = [e["funding_8h"] for e in exchanges.values() if e["funding_8h"] is not None]
        ois = [e["oi_usd"] for e in exchanges.values() if e["oi_usd"] is not None]

        # flujo taker de los ultimos 5 min por exchange (recorre desde el final hasta salir de la ventana)
        flow: dict[str, dict[str, float]] = {}
        cutoff = now - 5 * 60_000
        for ev in ctx.memory.tail("trade", sym, 200_000):
            if ev.ts_event_ms < cutoff:
                break
            f = flow.setdefault(ev.source.value, {"buy_usd": 0.0, "sell_usd": 0.0, "n": 0})
            usd = ev.price * ev.qty
            f["buy_usd" if ev.side.value == "buy" else "sell_usd"] += usd
            f["n"] += 1
        for f in flow.values():
            f["delta_usd"] = f["buy_usd"] - f["sell_usd"]

        # liquidaciones: totales 1 h y 24 h por exchange y lado (son pocas: se recorren todas)
        # orden por hora del evento (OKX manda liquidaciones tarde: la llegada no es el orden real)
        liqs = sorted(ctx.memory.tail("liquidation", sym, 200_000), key=lambda e: e.ts_event_ms, reverse=True)
        liq_tot: dict[str, dict[str, Any]] = {}
        for label, span in (("1h", 3_600_000), ("24h", 86_400_000)):
            t = {"long_usd": 0.0, "short_usd": 0.0, "n": 0, "by_exchange": {}}
            for ev in liqs:
                if ev.ts_event_ms < now - span:
                    continue
                k = "long_usd" if ev.side.value == "sell" else "short_usd"
                t[k] += ev.notional_usd
                t["n"] += 1
                e = t["by_exchange"].setdefault(ev.source.value, {"long_usd": 0.0, "short_usd": 0.0, "n": 0})
                e[k] += ev.notional_usd
                e["n"] += 1
            liq_tot[label] = t

        def trade_json(ev: Any) -> dict[str, Any]:
            return {"exchange": ev.source.value, "ts_ms": ev.ts_event_ms, "ts_at": iso(ev.ts_event_ms),
                    "side": ev.side.value, "price": ev.price, "qty": ev.qty, "usd": ev.price * ev.qty,
                    "block": ev.is_block_trade}

        def liq_json(ev: Any) -> dict[str, Any]:
            return {"exchange": ev.source.value, "ts_ms": ev.ts_event_ms, "ts_at": iso(ev.ts_event_ms),
                    "side": ev.side.value, "position": "long" if ev.side.value == "sell" else "short",
                    "price": ev.price, "qty": ev.qty, "notional_usd": ev.notional_usd, "coverage": ev.coverage.value}

        mem_counts = (ctx.memory.summary().get(sym) or {}).get("counts")
        per = _per_symbol_view(ctx).get(sym)
        open_h = None
        if ctx.store is not None:
            open_h, _ = ctx.store.query(symbol=sym, status=HypothesisStatus.PENDING, limit=1)
        return {
            "symbol": sym, "now_ms": now, "now_at": iso(now),
            "exchanges": exchanges,
            "mark_mean": sum(marks) / len(marks) if marks else None,
            "funding_8h_mean": sum(fundings) / len(fundings) if fundings else None,
            "oi_usd_total": sum(ois) if ois else None, "oi_exchanges": len(ois),
            "flow_5m": flow,
            "liquidations_window": liq_tot,
            "last_trades": [trade_json(ev) for ev in ctx.memory.tail("trade", sym, trades)],
            "last_liquidations": [liq_json(ev) for ev in liqs[:liquidations]],
            "window_counts": mem_counts,
            "open_hypotheses": open_h,
            "last_analysis": None if per is None else {**per, "ts_at": iso(per.get("ts_ms"))},
        }

    # ---------------------------------------------------------------- sistema

    @app.get("/api/sessions")
    async def sessions_day(day: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="dia UTC")
                           ) -> dict[str, Any]:
        """Diario del dia: sesiones (horario local con DST, apertura UTC, disparo) + analisis por codigo y del LLM."""
        from ..features.sessions import DAY_MS, HOUR_MS, next_trigger, opens_for_utc_day

        loop = ctx.analysis
        defs = list(getattr(loop, "sessions", None) or [])
        if not defs:
            raise HTTPException(status_code=503, detail="sesiones no configuradas (analisis apagado)")
        now = now_ms()
        if day is None:
            day0 = now - now % DAY_MS
        else:
            try:
                day0 = int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)
            except ValueError:
                raise HTTPException(status_code=400, detail=f"dia invalido: {day!r}") from None
        dstr = datetime.fromtimestamp(day0 / 1000, tz=timezone.utc).date().isoformat()
        journal = getattr(loop, "journal", None)
        entries = journal.day(dstr, with_data=True) if journal is not None else []
        by = {(e["session"], e["kind"]): e for e in entries}

        def entry(e: dict[str, Any] | None) -> dict[str, Any] | None:
            if e is None:
                return None
            return {**e, "created_at": iso(e["created_ms"])}

        items = []
        for d, o in opens_for_utc_day(defs, day0):
            items.append({"name": d.name, "label": d.label, "tz": d.tz, "local_time": f"{d.hour:02d}:{d.minute:02d}",
                          "role": d.role, "open_ms": o, "open_at": iso(o), "trigger_ms": o + HOUR_MS,
                          "trigger_at": iso(o + HOUR_MS), "triggered": o + HOUR_MS <= now,
                          "code": entry(by.get((d.name, "code"))), "llm": entry(by.get((d.name, "llm")))})
        nd, no, nt = next_trigger(defs, now)
        return {"day": dstr, "day_start_ms": day0, "mode": getattr(loop, "mode", None), "sessions": items,
                "next": {"name": nd.name, "label": nd.label, "open_ms": no, "trigger_ms": nt, "trigger_at": iso(nt)},
                "days": journal.days(30) if journal is not None else [],
                "journal_available": journal is not None}

    @app.get("/api/htf/{symbol}")
    async def htf(symbol: str = PathParam(..., max_length=30),
                  candles: int = Query(48, ge=0, le=48, description="velas de 1h a incluir")) -> dict[str, Any]:
        """Velas de 1h cerradas + tendencia del dia UTC (history/hourly.py + features/htf.py)."""
        loop = ctx.analysis
        provider = getattr(loop, "htf", None)
        if provider is None:
            raise HTTPException(status_code=503, detail="contexto 1h apagado (HEATSIGNAL_HTF=0 o analisis apagado)")
        sym = internal_symbol(symbol)
        if sym not in _configured_symbols() and sym not in getattr(loop, "symbols", []):
            raise HTTPException(status_code=404, detail=f"simbolo no configurado: {symbol!r}")
        now = now_ms()
        try:
            h = await asyncio.wait_for(run_heavy(provider.context, sym, now), timeout=30.0)
        except asyncio.TimeoutError:
            raise HTTPException(status_code=503, detail="el contexto 1h tardo demasiado (base o REST lentos)") from None
        out = h.model_dump(mode="json")
        out["data_gap_classes"] = gap_classes(h.data_gaps)
        out["candles_1h"] = [{**c, "open_at": iso(c["open_ms"])} for c in out["candles_1h"][len(out["candles_1h"]) - candles:]] \
            if candles else []
        out["ts_at"] = iso(h.ts_ms)
        out["last_closed_open_at"] = iso(h.last_closed_open_ms)
        out["day_start_at"] = iso(h.day_start_ms)
        return out

    @app.get("/api/system")
    async def system() -> dict[str, Any]:
        now = now_ms()
        dbs: dict[str, Any] = {name: _file_info(Path(p)) for name, p in ctx.db_paths.items()}
        if ctx.history is not None and "history" not in dbs:
            dbs["history"] = _file_info(Path(ctx.history.store.path))
        if ctx.checkpoint_db is not None and "checkpoints" not in dbs:
            dbs["checkpoints"] = _file_info(Path(ctx.checkpoint_db))
        if ctx.lab_summary_path is not None:
            dbs["lab_summary"] = _file_info(ctx.lab_summary_path)
            dbs["lab_details"] = len(list(ctx.lab_summary_path.parent.glob("lab_detail_*.json")))
        if ctx.hyp_bridge is not None:
            dbs["ft_bridge"] = _file_info(Path(ctx.hyp_bridge.bridge_db))
            dbs["freqtrade_hyp"] = _file_info(Path(ctx.hyp_bridge.ft_db))
        if ctx.paper is not None:
            dbs["freqtrade"] = _file_info(Path(ctx.paper.db_path))
            if ctx.paper.summary_path is not None:
                dbs["paper_summary"] = _file_info(Path(ctx.paper.summary_path))
        data_dir = next((Path(p).parent for p in ctx.db_paths.values()), None)
        if data_dir is None and ctx.history is not None:
            data_dir = Path(ctx.history.store.path).parent
        disk = None
        if data_dir is not None and data_dir.exists():
            import shutil

            du = shutil.disk_usage(data_dir)
            from ..history.archive import ArchiveConfig

            thr = ArchiveConfig.from_env(history_db=data_dir / "x.sqlite")
            disk = {"path": str(data_dir), "total_bytes": du.total, "free_bytes": du.free, "used_bytes": du.used,
                    "used_pct": round(100.0 * du.used / (du.used + du.free), 2) if du.used + du.free else 0.0,
                    "threshold_pct": thr.threshold_pct, "target_pct": thr.target_pct}

        export = None
        if ctx.history is not None:
            # Con el cache frio _history_summary devuelve None (stale-while-revalidate): la pagina Sistema no se
            # cae por eso, muestra la exportacion vacia y la trae el refresco siguiente.
            hist = await _history_summary(ctx)
            hot = {} if hist is None else hist[1]
            upload = Path(ctx.history.store.path).parent / "last_upload.json"
            try:
                last_upload = json.loads(upload.read_text()) if upload.is_file() else None
            except (OSError, ValueError):
                last_upload = {"error": "last_upload.json ilegible"}
            if isinstance(last_upload, dict) and "ts_ms" in last_upload:
                last_upload["ts_at"] = iso(last_upload["ts_ms"])
            export = {"last_export_day": hot.get("last_export_day"), "export_days": hot.get("export_days"),
                      "last_upload": last_upload, "summary_pendiente": hist is None}

        errors: dict[str, Any] = {
            "cycles": [], "news_feeds": {}, "workers_down": [w["worker"] for w in ctx.health.snapshot() if not w["connected"]],
            "recorder_write_errors": None if ctx.history is None else ctx.history.stats.write_errors,
            "memory_evicted_by_cap": None if ctx.memory is None else ctx.memory.stats.evicted_by_cap,
        }
        if ctx.cycle_log is not None:
            _, rows = ctx.cycle_log.page(status="error", limit=10)
            errors["cycles"] = [{"run_id": r["run_id"], "ts_ms": r["ts_ms"], "ts_at": iso(r["ts_ms"]),
                                 "detail": r["detail"]} for r in rows]
        if ctx.news is not None:
            errors["news_feeds"] = {n: f["error"] for n, f in ctx.news.summary()["feeds"].items() if f["error"]}
        return {
            "build": build_id,
            "version": version,
            "python": sys.version.split()[0],
            "pid": os.getpid(),
            "rss_bytes": _rss_bytes(),
            "started_ms": int(ctx.started_at * 1000), "started_at": iso(ctx.started_at * 1000),
            "uptime_s": round(time.time() - ctx.started_at, 1),
            "now_ms": now, "now_at": iso(now),
            "runtime": _runtime(),
            "config": ctx.config,
            "settings": ctx.settings,
            "llm": _llm_health(ctx),
            "salud": _salud(ctx),
            "databases": dbs,
            "disk": disk,
            "export": export,
            "errors": errors,
        }


def _runtime() -> dict | None:
    """Retraso del event loop, executors, endpoints pesados y RSS/swap (ingestion/loop_monitor.py)."""
    from ..ingestion import loop_monitor

    mon = loop_monitor.current()
    return None if mon is None else mon.snapshot()


_BUDGET_CACHE: dict[str, Any] = {}


def _llm_budget(ctx: PanelContext) -> dict | None:
    """Gasto de LLM de la semana contra el tope (agents/spend.py). Cache de 30 s: /api/summary se pollea cada 5 s."""
    if ctx.lab_summary_path is None:
        return None
    hit = _BUDGET_CACHE.get("v")
    if hit is not None and time.time() - hit[0] < 30:
        return hit[1]
    try:
        from ..agents.spend import SpendLedger, budget_state

        out = budget_state(SpendLedger(ctx.lab_summary_path.parent / "llm_spend.sqlite", timeout_s=1.0)).as_dict()
    except Exception as exc:  # noqa: BLE001 - el resumen sigue sin este dato, marcado
        out = {"error": f"{type(exc).__name__}: {exc}"[:200]}
    _BUDGET_CACHE["v"] = (time.time(), out)
    return out


#: Causas de que un ciclo muera por el LLM, de la mas especifica a la mas general (gana la primera).
#: Una llamada que FALLA no deja rastro en el registro de gasto -- no hay tokens que anotar --, asi que el dia
#: queda en cero igual que si nunca se hubiera intentado. El log de ciclos es el unico lugar donde se ve.
ERRORES_LLM = (
    ("sin credito", r"credit balance is too low"),
    ("key rechazada", r"authentication_error|invalid x-api-key|API key not valid|PERMISSION_DENIED|API_KEY_INVALID"),
    ("cuota diaria agotada", r"PerDay|RequestsPerDay"),
    ("proveedor saturado", r"high demand|UNAVAILABLE|[Oo]verloaded|529"),
    ("limite de pedidos", r"rate.?limit|RESOURCE_EXHAUSTED|429"),
    ("fallaron todos los proveedores", r"AllProvidersFailed|fallaron todos los modelos"),
    ("no se pudo conectar", r"ConnectionError|Connection error|APIConnection|[Tt]imeout|timed out"),
)


def clasificar_error_llm(detalle: str) -> str | None:
    """Causa corta de un ciclo en error, o None si el ciclo murio por otra cosa (no todo error es del LLM)."""
    for causa, patron in ERRORES_LLM:
        if re.search(patron, detalle or ""):
            return causa
    return None


def _errores_llm(ctx: PanelContext, mirar: int = 60) -> list[dict[str, Any]]:
    """Ciclos muertos por el LLM, agrupados por causa: cuantos, cuando fue el ultimo y con que texto."""
    if ctx.cycle_log is None:
        return []
    try:
        _, filas = ctx.cycle_log.page(status="error", limit=mirar)
    except Exception:  # noqa: BLE001 - el resto del diagnostico sigue sirviendo
        return []
    por_causa: dict[str, dict[str, Any]] = {}
    for r in filas:
        causa = clasificar_error_llm(r.get("detail") or "")
        if causa is None:
            continue
        e = por_causa.setdefault(causa, {"causa": causa, "n": 0, "ultimo_ms": 0, "run_id": "", "detalle": ""})
        e["n"] += 1
        if r["ts_ms"] > e["ultimo_ms"]:
            e.update(ultimo_ms=r["ts_ms"], run_id=r["run_id"], detalle=(r.get("detail") or "")[:300])
    return sorted(por_causa.values(), key=lambda e: -e["ultimo_ms"])


def _salud(ctx: PanelContext) -> dict[str, Any] | None:
    """Servicios y bots con problemas ahora (ops/salud.py), y los ultimos episodios cerrados.

    Lo escribe heatsignal-salud.timer cada 5 min. Si la base no existe todavia, el panel lo dice en vez de
    callarse: "no hay problemas" y "nadie esta mirando" no son lo mismo.
    """
    if ctx.lab_summary_path is None:
        return None
    db = ctx.lab_summary_path.parent / "salud.sqlite"
    if not db.exists():
        return {"vigilando": False, "motivo": "no corrio heatsignal-salud todavia (ver deploy/heatsignal-salud.timer)"}
    try:
        from ..ops.salud import SaludStore

        st = SaludStore(db)
        abiertos = st.abiertos()
        return {"vigilando": True, "abiertos": abiertos, "recientes": st.recientes(20),
                "peor": min((p["severidad"] for p in abiertos), key=lambda s: _ORDEN_SEV.get(s, 9), default=None),
                "ultima_revision_ms": max((p["visto_ms"] for p in abiertos), default=None),
                "db_modificada_ms": int(db.stat().st_mtime * 1000)}
    except Exception as exc:  # noqa: BLE001 - el resto de /api/system sigue sirviendo
        return {"vigilando": False, "motivo": f"{type(exc).__name__}: {exc}"[:200]}


_ORDEN_SEV = {"caido": 0, "trabado": 1, "degradado": 2}


def _llm_health(ctx: PanelContext) -> dict[str, Any]:
    """Si el LLM esta llamando y, si no, por que: key, tope semanal, enfriamientos y llamadas por dia.

    Nace de un corte real (2026-12-27): el grafo llevo 10 dias sin UNA sola llamada y el panel solo mostraba el
    ciclo en `no_llm` por la regla de dias, que es lo normal un sabado. El corte de verdad -- la Mac dormida, sin
    ciclos de ningun tipo -- habia que deducirlo cruzando el registro de gasto con el historial de ciclos a mano.
    `dias_sin_llamar` cuenta solo dias HABILES cerrados en cero: un fin de semana en cero no es una falla.
    """
    anthropic = bool(os.environ.get("ANTHROPIC_API_KEY"))
    google = bool(os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY"))
    out: dict[str, Any] = {
        "graph_enabled": ctx.analysis is not None and bool(getattr(ctx.analysis, "graph_enabled", False)),
        "providers": [] if ctx.analysis is None else list(getattr(ctx.analysis, "llm_providers", [])),
        "keys": {"anthropic": anthropic, "google": google},  # solo si estan: la key nunca sale del servidor
        "probe": None,  # si ADEMAS de estar, el proveedor las acepta
        "cooldowns": _llm_cooldowns(),
        "budget": _llm_budget(ctx),
        "last_call": None,
        "by_day": [],
        "dias_sin_llamar": None,
        "last_cycle": None,
        "errores": _errores_llm(ctx),
    }
    if ctx.lab_summary_path is not None:
        try:
            from ..agents.spend import SpendLedger

            led = SpendLedger(ctx.lab_summary_path.parent / "llm_spend.sqlite", timeout_s=1.0)
            out["last_call"] = led.last_call()
            out["by_day"] = led.by_day(10)
        except Exception as exc:  # noqa: BLE001 - el resto del diagnostico sigue sirviendo, marcado
            out["error"] = f"{type(exc).__name__}: {exc}"[:200]
    if out["last_call"] is not None:
        out["last_call"]["age_s"] = round((now_ms() - out["last_call"]["ts_ms"]) / 1000, 1)
    # Dias habiles SEGUIDOS en cero hasta hoy, no el total de la ventana: la pregunta es si anda ahora. Contando el
    # total, un corte de una semana dejaba el veredicto en "cortado" los 10 dias siguientes aunque ya funcionara;
    # el hueco viejo se sigue viendo en la tabla por dia, que es donde corresponde.
    # Una llamada buena corta la racha aunque haya caido un sabado. Filtrando a dias habiles ANTES de buscar el
    # corte, el dia de la llamada no existia para el contador y un hueco viejo se seguia reportando como actual:
    # el 2026-12-27 llamo bien a las 19:14 UTC y el veredicto decia "cortado, 6 dias habiles seguidos".
    ultimo_dia_bueno = ""
    if out["last_call"] is not None:
        ultimo_dia_bueno = datetime.fromtimestamp(
            out["last_call"]["ts_ms"] / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    racha = 0
    for d in reversed([x for x in out["by_day"] if x["llm_day"]]):
        if d["calls"]:
            break  # llamo: desde aca para atras ya no hay corte en curso
        if ultimo_dia_bueno and d["day"] <= ultimo_dia_bueno:
            break  # hubo una llamada buena ese dia o despues, aunque cayera en fin de semana
        if d["today"]:
            continue  # el dia en curso todavia puede llamar: no suma, pero tampoco corta la racha
        racha += 1
    out["dias_sin_llamar"] = racha
    if ctx.cycle_log is not None:
        rows = ctx.cycle_log.latest(1)
        if rows:
            r = rows[0]
            out["last_cycle"] = {"run_id": r["run_id"], "ts_ms": r["ts_ms"], "status": r["status"],
                                 "detail": r["detail"], "age_s": round((now_ms() - r["ts_ms"]) / 1000, 1)}
    try:
        from ..agents.llm_probe import probe

        out["probe"] = probe()
    except Exception as exc:  # noqa: BLE001 - sin la prueba el resto del diagnostico sigue sirviendo
        out["probe"] = {"error": f"{type(exc).__name__}: {exc}"[:200]}
    # Un error POSTERIOR a la ultima llamada buena significa que lo intento y no pudo: es distinto de no haberlo
    # intentado nunca, y el registro de gasto no los distingue porque una llamada fallida no anota tokens.
    ultimo_error = max((e["ultimo_ms"] for e in out["errores"]), default=0)
    ultima_buena = (out["last_call"] or {}).get("ts_ms") or 0
    out["fallando_desde_ms"] = ultimo_error if ultimo_error > ultima_buena else None

    probados = ((out["probe"] or {}).get("providers") or {})
    # Una key cargada que el proveedor rechaza es peor que no tenerla: el log dice "si hay key" y el ciclo igual
    # se queda sin LLM. Solo cuenta como utilizable la que contesto 200.
    rechazadas = [n for n, v in probados.items() if v.get("estado") == "rechazada"]
    sirven = [n for n, v in probados.items() if v.get("estado") == "ok"]
    out["keys_rechazadas"] = rechazadas

    budget = out["budget"] if isinstance(out["budget"], dict) else {}
    permitido = bool(budget.get("allowed"))
    if not (anthropic or google):
        estado, detalle = "sin_key", "no hay ANTHROPIC_API_KEY ni GOOGLE_API_KEY: el ciclo solo calcula features"
    elif rechazadas and not sirven:
        estado = "key_rechazada"
        detalle = ("el proveedor rechaza la(s) key(s) cargada(s) (" + ", ".join(
            f"{n}: HTTP {probados[n].get('http')}" for n in rechazadas) + "): hay que renovarla, "
            "estar cargada no alcanza")
    elif not out["graph_enabled"]:
        estado, detalle = "apagado", "el grafo esta apagado en este proceso"
    elif out["fallando_desde_ms"]:
        causa = next((e["causa"] for e in out["errores"] if e["ultimo_ms"] == out["fallando_desde_ms"]), "?")
        estado = "fallando"
        detalle = (f"el grafo lo intento y no pudo ({causa}); el ultimo exito es anterior. Una llamada fallida no "
                   "deja gasto anotado, asi que el dia figura en cero igual que si no se hubiera intentado")
    elif out["dias_sin_llamar"]:
        estado = "cortado"
        detalle = (f"{out['dias_sin_llamar']} dia(s) habil(es) seguidos sin una sola llamada: el proceso estuvo "
                   "caido o la Mac durmiendo, no es la regla de dias ni el tope")
    elif out["cooldowns"]:
        estado = "enfriamiento"
        detalle = "; ".join(f"{m}: {v['motivo']} ({v['segundos']} s)" for m, v in out["cooldowns"].items())
    elif not permitido:
        estado, detalle = "pausado", str(budget.get("reason") or "el tope o la regla de dias frenan las llamadas")
    else:
        estado, detalle = "ok", "dentro del tope y sin enfriamientos: el proximo ciclo llama al LLM"
    out["verdict"] = {"estado": estado, "detalle": detalle}
    return out


def _llm_cooldowns() -> dict:
    """Modelos LLM salteados ahora (cuota diaria agotada, sin credito, saturados) y por cuanto tiempo."""
    try:
        from ..agents.llm_factory import llm_status
    except Exception:  # noqa: BLE001 - sin dependencias del grafo: no hay modelos que mostrar
        return {}
    return llm_status()


def _wallet_path(ctx: PanelContext) -> Path | None:
    import os

    env = os.environ.get("HEATSIGNAL_WALLET_FILE")
    if env:
        return Path(env)
    base = next((Path(p).parent for p in ctx.db_paths.values()), None)
    if base is None and ctx.history is not None:
        base = Path(ctx.history.store.path).parent
    return None if base is None else base / "wallet.json"
