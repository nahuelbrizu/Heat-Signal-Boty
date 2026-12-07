"""
Velas chicas del dia (intraday-day-v1, 2026-12-07): 1m/5m/15m del dia UTC con flujo, liquidaciones, funding y OI de
los 4 exchanges, mas las noticias del dia y el contexto macro.

Pedido del usuario: "analisis de velas pequenas usando la data del dia, del mercado y la info mundial". Reglas:
  - Solo CODIGO, sin LLM. Fuente: `bars_1m` propios (los de "Datos guardados") y `liquidations`.
  - Precio de Binance (como features/live.py); flujo, liquidaciones, funding y OI suman o comparan los 4 exchanges.
  - Solo velas CERRADAS: el minuto en curso no cuenta; una vela de 5m/15m cuenta si cerro y tiene al menos `MIN_FILL`
    de sus minutos con precio. Lo descartado y los minutos sin datos se declaran en `data_gaps`.
  - DESCRIPTIVO: no abre hipotesis ni da senales (ninguna estrategia esta pre-registrada en estas temporalidades).
    Lenguaje historico: "hoy hizo", "desde las", nunca "va a".
Sin pandas (corre en el panel).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from typing import Any

MODEL_ID = "intraday-day-v1"
MIN_MS = 60_000
HOUR_MS = 3_600_000
DAY_MS = 86_400_000
TIMEFRAMES = {"1m": 1, "5m": 5, "15m": 15}
MIN_FILL = 0.8
EMA_FAST, EMA_SLOW, RSI_N, ATR_N = 20, 50, 14, 14
RECENT = 12            # velas recientes que se resumen por temporalidad
TOP_CANDLES = 3
PROFILE_BINS = 30
PRICE_EXCHANGE = "binance"

# columnas de bars_1m que usa este modulo, en este orden
COLS = ("exchange", "minute_ms", "open", "high", "low", "close", "buy_usd", "sell_usd", "block_usd",
        "liq_long_usd", "liq_short_usd", "funding_8h", "oi_usd")


def day_start(now_ms: int) -> int:
    return now_ms - now_ms % DAY_MS


def ema(values: Sequence[float], n: int) -> float | None:
    """EMA clasica sembrada con la SMA de las primeras `n`; None si no alcanzan."""
    if len(values) < n:
        return None
    k = 2 / (n + 1)
    e = sum(values[:n]) / n
    for v in values[n:]:
        e = v * k + e * (1 - k)
    return e


def rsi(closes: Sequence[float], n: int = RSI_N) -> float | None:
    """RSI de Wilder; None si hay <= n cierres."""
    if len(closes) <= n:
        return None
    d = [b - a for a, b in zip(closes[:-1], closes[1:])]
    up = sum(max(x, 0.0) for x in d[:n]) / n
    dn = sum(max(-x, 0.0) for x in d[:n]) / n
    for x in d[n:]:
        up = (up * (n - 1) + max(x, 0.0)) / n
        dn = (dn * (n - 1) + max(-x, 0.0)) / n
    if dn == 0:
        return 100.0 if up > 0 else 50.0
    return 100 - 100 / (1 + up / dn)


def atr(candles: Sequence[dict[str, float]], n: int = ATR_N) -> float | None:
    """ATR de Wilder sobre velas {o,h,l,c}; None si no alcanzan."""
    if len(candles) <= n:
        return None
    tr = [max(b["h"] - b["l"], abs(b["h"] - a["c"]), abs(b["l"] - a["c"])) for a, b in zip(candles[:-1], candles[1:])]
    a = sum(tr[:n]) / n
    for x in tr[n:]:
        a = (a * (n - 1) + x) / n
    return a


def merge_minutes(rows: Iterable[Sequence[Any]], start_ms: int, end_ms: int,
                  stats_from_ms: int | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Filas de bars_1m (COLS) de varios exchanges -> minutos con el precio de Binance y el flujo sumado.

    Devuelve (minutos ordenados, agregados por exchange desde `stats_from_ms`, o desde `start_ms`). Un minuto sin precio
    de Binance no entra en las velas, pero su flujo y sus liquidaciones si cuentan en los totales del dia."""
    stats_from = start_ms if stats_from_ms is None else stats_from_ms
    by_min: dict[int, dict[str, Any]] = {}
    per_ex: dict[str, dict[str, Any]] = {}
    for r in rows:
        ex, t = r[0], int(r[1])
        if t < start_ms or t + MIN_MS > end_ms:
            continue  # fuera de la ventana o minuto en curso
        m = by_min.setdefault(t, {"t": t, "price": None, "buy": 0.0, "sell": 0.0, "block": 0.0,
                                  "liq_long": 0.0, "liq_short": 0.0})
        m["buy"] += r[6] or 0.0
        m["sell"] += r[7] or 0.0
        m["block"] += r[8] or 0.0
        m["liq_long"] += r[9] or 0.0
        m["liq_short"] += r[10] or 0.0
        if ex == PRICE_EXCHANGE and None not in (r[2], r[3], r[4], r[5]):
            m["price"] = (float(r[2]), float(r[3]), float(r[4]), float(r[5]))
        if t < stats_from:
            continue
        e = per_ex.setdefault(ex, {"minutes": 0, "with_price": 0, "volume_usd": 0.0, "funding": [], "oi_first": None,
                                   "oi_last": None})
        e["minutes"] += 1
        if r[5] is not None:
            e["with_price"] += 1
        e["volume_usd"] += (r[6] or 0.0) + (r[7] or 0.0)
        if r[11] is not None:
            e["funding"].append((t, float(r[11])))
        if r[12]:
            if e["oi_first"] is None:
                e["oi_first"] = (t, float(r[12]))
            e["oi_last"] = (t, float(r[12]))
    return [by_min[t] for t in sorted(by_min)], per_ex


def candles(minutes: Sequence[dict[str, Any]], tf_min: int, now_ms: int, gaps: list[str] | None = None) -> list[dict[str, Any]]:
    """Minutos con precio -> velas de `tf_min` alineadas a UTC, solo cerradas y con >= MIN_FILL de minutos."""
    span = tf_min * MIN_MS
    groups: dict[int, list[dict[str, Any]]] = {}
    for m in minutes:
        if m["price"] is not None:
            groups.setdefault(m["t"] - m["t"] % span, []).append(m)
    need = max(1, math.ceil(tf_min * MIN_FILL))
    out, dropped = [], 0
    for start in sorted(groups):
        if start + span > now_ms:
            continue
        g = groups[start]
        if len(g) < need:
            dropped += 1
            continue
        out.append({"t": start, "o": g[0]["price"][0], "h": max(x["price"][1] for x in g),
                    "l": min(x["price"][2] for x in g), "c": g[-1]["price"][3],
                    "buy": sum(x["buy"] for x in g), "sell": sum(x["sell"] for x in g), "minutes": len(g)})
    if dropped and gaps is not None:
        gaps.append(f"{tf_min}m: {dropped} vela(s) descartadas por tener < {need} minutos con precio")
    return out


def _trend(last: float, fast: float | None, slow: float | None) -> str | None:
    if fast is None or slow is None:
        return None
    if last > fast > slow:
        return "alcista"
    if last < fast < slow:
        return "bajista"
    return "mixta"


def tf_summary(cs: Sequence[dict[str, Any]], tf: str, day_from_ms: int | None = None) -> dict[str, Any]:
    """Resumen descriptivo de una temporalidad: tendencia por EMAs, RSI, ATR, ultimas velas y las mas grandes.

    Las velas previas a `day_from_ms` solo calientan los indicadores; las mas grandes se buscan en el dia."""
    if not cs:
        return {"timeframe": tf, "status": "missing", "reason": f"sin velas de {tf} cerradas", "bars": 0}
    closes = [c["c"] for c in cs]
    last = closes[-1]
    f, s = ema(closes, EMA_FAST), ema(closes, EMA_SLOW)
    a = atr(cs)
    r = rsi(closes)
    recent = cs[-RECENT:]
    tot = sum(c["buy"] + c["sell"] for c in recent)
    status, reason = "ok", ""
    if s is None or r is None or a is None:
        status, reason = "partial", f"pocas velas para EMA{EMA_SLOW}/RSI{RSI_N}/ATR{ATR_N} ({len(cs)})"
    today = [c for c in cs if day_from_ms is None or c["t"] >= day_from_ms]
    big = sorted(today, key=lambda c: abs(c["c"] / c["o"] - 1) if c["o"] else 0.0, reverse=True)[:TOP_CANDLES]
    return {
        "timeframe": tf, "status": status, "reason": reason, "bars": len(cs), "last_open_ms": cs[-1]["t"],
        "close": last, "ema_fast": f, "ema_slow": s, "trend": _trend(last, f, s), "rsi14": r,
        "atr14": a, "atr14_pct": a / last * 100 if a and last else None,
        "recent": {"n": len(recent), "up": sum(1 for c in recent if c["c"] > c["o"]),
                   "down": sum(1 for c in recent if c["c"] < c["o"]),
                   "change_pct": (recent[-1]["c"] / recent[0]["o"] - 1) * 100 if recent[0]["o"] else None,
                   "flow_imbalance": (sum(c["buy"] - c["sell"] for c in recent) / tot) if tot else None},
        "largest": [{"open_ms": c["t"], "change_pct": (c["c"] / c["o"] - 1) * 100} for c in big if c["o"]],
        "candles": [(c["t"], c["o"], c["h"], c["l"], c["c"]) for c in recent],
    }


def volume_profile(cs: Sequence[dict[str, Any]], bins: int = PROFILE_BINS) -> dict[str, Any] | None:
    """Volumen (compra + venta USD) por nivel de precio tipico de cada vela de 1m; POC = nivel con mas volumen."""
    pts = [((c["h"] + c["l"] + c["c"]) / 3, c["buy"] + c["sell"]) for c in cs]
    if not pts:
        return None
    lo = min(c["l"] for c in cs)
    hi = max(c["h"] for c in cs)
    width = (hi - lo) / bins if hi > lo else 0.0
    vol = [0.0] * bins
    for p, v in pts:
        i = min(bins - 1, int((p - lo) / width)) if width else 0
        vol[i] += v
    total = sum(vol)
    if total <= 0:
        return None
    i = max(range(bins), key=vol.__getitem__)
    return {"poc": lo + (i + 0.5) * width if width else lo, "bins": bins, "low": lo, "high": hi,
            "levels": [(lo + (k + 0.5) * width, v) for k, v in enumerate(vol)]}


def vwap(cs: Sequence[dict[str, Any]]) -> float | None:
    """VWAP con el volumen USD de los 4 exchanges y el precio tipico de la vela de 1m de Binance."""
    pv = vv = 0.0
    for c in cs:
        v = c["buy"] + c["sell"]
        pv += (c["h"] + c["l"] + c["c"]) / 3 * v
        vv += v
    return pv / vv if vv else None


def symbol_day(symbol: str, rows: Iterable[Sequence[Any]], liqs: Sequence[Sequence[Any]], now_ms: int,
               *, start_ms: int | None = None, warmup_ms: int = 8 * HOUR_MS) -> dict[str, Any]:
    """Analisis del dia de un simbolo.

    `rows`: bars_1m (COLS) desde `start_ms - warmup_ms` (las horas previas solo calientan EMA/RSI/ATR).
    `liqs`: (exchange, ts_ms, side, price, notional_usd) del dia, las mas grandes primero."""
    start = day_start(now_ms) if start_ms is None else start_ms
    gaps: list[str] = []
    mins_all, per_ex = merge_minutes(rows, start - warmup_ms, now_ms, stats_from_ms=start)
    mins = [m for m in mins_all if m["t"] >= start]
    expected = max(0, (now_ms - now_ms % MIN_MS - start) // MIN_MS)
    for ex in sorted(per_ex):
        miss = expected - per_ex[ex]["with_price"]
        if expected and miss > 0.02 * expected:
            gaps.append(f"{ex}: {miss} de {expected} minutos del dia sin precio")
    for ex in ("binance", "bybit", "okx", "hyperliquid"):
        if ex not in per_ex:
            gaps.append(f"{ex}: sin minutos hoy")
    day1 = candles(mins, 1, now_ms)
    if not day1:
        return {"symbol": symbol, "status": "missing", "reason": "sin minutos con precio de Binance hoy",
                "data_gaps": gaps}
    tfs = {}
    for tf, n in TIMEFRAMES.items():
        cs = candles(mins_all, n, now_ms, gaps if n > 1 else None)
        tfs[tf] = tf_summary(cs, tf, start)
    o, last = day1[0]["o"], day1[-1]["c"]
    hi = max(day1, key=lambda c: c["h"])
    lo = min(day1, key=lambda c: c["l"])
    rng = hi["h"] - lo["l"]
    vw = vwap(day1)
    prof = volume_profile(day1)
    buy = sum(m["buy"] for m in mins)
    sell = sum(m["sell"] for m in mins)
    hourly: dict[int, list[float]] = {}
    for m in mins:
        h = m["t"] - m["t"] % HOUR_MS
        acc = hourly.setdefault(h, [0.0, 0.0, 0.0, 0.0])
        acc[0] += m["buy"]
        acc[1] += m["sell"]
        acc[2] += m["liq_long"]
        acc[3] += m["liq_short"]
    exchanges = {}
    for ex, e in sorted(per_ex.items()):
        fund = [f for _, f in e["funding"][-60:]]
        oi_chg = None
        if e["oi_first"] and e["oi_last"] and e["oi_first"][1]:
            oi_chg = (e["oi_last"][1] / e["oi_first"][1] - 1) * 100
        exchanges[ex] = {"minutes": e["minutes"], "with_price": e["with_price"], "volume_usd": e["volume_usd"],
                         "funding_8h_last_hour": sum(fund) / len(fund) if fund else None, "oi_change_pct": oi_chg,
                         "oi_usd": e["oi_last"][1] if e["oi_last"] else None}
    status = "ok" if not gaps else "partial"
    return {
        "symbol": symbol, "status": status, "price_exchange": PRICE_EXCHANGE,
        "day_start_ms": start, "first_minute_ms": day1[0]["t"], "last_minute_ms": day1[-1]["t"],
        "open": o, "last": last, "change_pct": (last / o - 1) * 100 if o else None,
        "high": hi["h"], "high_ms": hi["t"], "low": lo["l"], "low_ms": lo["t"],
        "range_pct": rng / o * 100 if o else None,
        "range_position": (last - lo["l"]) / rng if rng else None,
        "vwap": vw, "vs_vwap_pct": (last / vw - 1) * 100 if vw else None,
        "poc": prof["poc"] if prof else None, "vs_poc_pct": (last / prof["poc"] - 1) * 100 if prof and prof["poc"] else None,
        "volume_usd": buy + sell, "buy_share": buy / (buy + sell) if buy + sell else None,
        "liquidations": {"long_usd": sum(m["liq_long"] for m in mins), "short_usd": sum(m["liq_short"] for m in mins),
                         "largest": [{"exchange": x[0], "ts_ms": int(x[1]), "side": x[2], "price": x[3],
                                      "usd": x[4]} for x in liqs[:TOP_CANDLES]]},
        "hourly": [{"hour_ms": h, "buy_usd": v[0], "sell_usd": v[1], "net_usd": v[0] - v[1], "liq_long_usd": v[2],
                    "liq_short_usd": v[3]} for h, v in sorted(hourly.items())],
        "exchanges": exchanges, "tfs": tfs, "data_gaps": gaps,
    }


def market_moves(symbols: Sequence[dict[str, Any]], min_share: float = 0.6) -> list[dict[str, Any]]:
    """Minutos en que la mayoria de las criptos hizo su vela de 1m mas grande del dia en el mismo sentido:
    movimientos de todo el mercado (descriptivo, para cruzar con las noticias de esa hora)."""
    hits: dict[tuple[int, str], list[str]] = {}
    ok = [s for s in symbols if s.get("status") != "missing"]
    for s in ok:
        for c in s["tfs"]["1m"].get("largest", []):
            side = "sube" if c["change_pct"] > 0 else "baja"
            hits.setdefault((c["open_ms"], side), []).append(s["symbol"])
    need = max(2, math.ceil(len(ok) * min_share))
    return [{"minute_ms": t, "direction": side, "symbols": syms} for (t, side), syms in sorted(hits.items())
            if len(syms) >= need]
