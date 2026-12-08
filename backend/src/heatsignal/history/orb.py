"""
Rupturas del rango de apertura por sesion (orb-v1, 2026-12-08). Descriptivo: cuenta lo que paso, no predice.

Rango de apertura = maximo y minimo de los primeros RANGE_MIN minutos de cada sesion (misma definicion que la
entrada `opening_range` del laboratorio, lab/builder.py: Asia 09:00 Tokio todos los dias; Londres 08:00 y Nueva York
09:30 solo dias habiles; horario local con cambio de hora). Ruptura = primer cierre de 1m fuera del rango dentro de
las WINDOW_H horas siguientes. Despues de la ruptura:
  - "sigue": el precio llega a 1 ancho de rango mas alla del borde roto antes de cerrar del otro lado del rango;
  - "falla": cierra del otro lado del rango (el borde opuesto) antes de eso;
  - "abierta": ninguna de las dos dentro de la ventana (hoy: todavia).
Rango incompleto (faltan > 10 % de los minutos) -> ese dia no cuenta y se declara.

Datos: hoy de bars_1m (en vivo); los HISTORY_DAYS dias anteriores de klines 1m de Binance.
    python -m heatsignal.history.orb HISTORY_DB BTC-USDT ETH-USDT ...
"""

from __future__ import annotations

import json
import sys
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

MIN_MS = 60_000
DAY_MS = 86_400_000
RANGE_MIN = 30
WINDOW_H = 8
HISTORY_DAYS = 30
MODEL_ID = "orb-v1"
SESSIONS_OPEN = {"asia": ("Asia/Tokyo", 9, 0), "londres": ("Europe/London", 8, 0), "ny": ("America/New_York", 9, 30)}
LABELS = {"asia": "Asia (09:00 Tokio)", "londres": "Londres (08:00)", "ny": "Nueva York (09:30)"}


def session_open_ms(session: str, day: date) -> int | None:
    """Apertura UTC (ms) de la sesion en ese dia local; None si es fin de semana y no es Asia."""
    tz, hh, mm = SESSIONS_OPEN[session]
    if day.weekday() >= 5 and session != "asia":
        return None
    local = datetime(day.year, day.month, day.day, hh, mm, tzinfo=ZoneInfo(tz))
    return int(local.astimezone(timezone.utc).timestamp() * 1000)


def analyze(bars: dict[int, tuple[float, float, float]], open_ms: int, now_ms: int) -> dict[str, Any]:
    """bars: minute_ms -> (high, low, close). Una sesion de un dia."""
    rng_end = open_ms + RANGE_MIN * MIN_MS
    out: dict[str, Any] = {"open_ms": open_ms, "range_end_ms": rng_end}
    if now_ms < rng_end:
        out["state"] = "formando" if now_ms >= open_ms else "por_abrir"
        return out
    rng = [bars[t] for t in range(open_ms, rng_end, MIN_MS) if t in bars]
    if len(rng) < 0.9 * RANGE_MIN:
        out["state"] = "sin_datos"
        out["gap"] = f"rango con {len(rng)} de {RANGE_MIN} minutos"
        return out
    hi, lo = max(b[0] for b in rng), min(b[1] for b in rng)
    width = hi - lo
    out.update(high=hi, low=lo, width_pct=width / lo * 100 if lo else None)
    end = min(open_ms + WINDOW_H * 3_600_000, now_ms - now_ms % MIN_MS)
    side = brk_ms = brk_px = None
    t = rng_end
    while t < end:
        b = bars.get(t)
        if b is not None and (b[2] > hi or b[2] < lo):
            side, brk_ms, brk_px = ("arriba" if b[2] > hi else "abajo"), t, b[2]
            break
        t += MIN_MS
    last = next((bars[x] for x in range(end - MIN_MS, rng_end - MIN_MS, -MIN_MS) if x in bars), None)
    out["last_close"] = last[2] if last else None
    if side is None:
        out["state"] = "dentro" if end < open_ms + WINDOW_H * 3_600_000 else "sin_ruptura"
        return out
    out.update(state="ruptura", side=side, break_ms=brk_ms, break_price=brk_px, outcome="abierta")
    target = hi + width if side == "arriba" else lo - width
    t = brk_ms + MIN_MS
    while t < end:
        b = bars.get(t)
        if b is not None:
            if (b[0] >= target) if side == "arriba" else (b[1] <= target):
                out.update(outcome="sigue", outcome_ms=t)
                break
            if (b[2] < lo) if side == "arriba" else (b[2] > hi):
                out.update(outcome="falla", outcome_ms=t)
                break
        t += MIN_MS
    out["target"] = target
    return out


def wilson(k: int, n: int, z: float = 1.96) -> list[float] | None:
    if n == 0:
        return None
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / d
    return [max(0.0, c - h), min(1.0, c + h)]


def summarize(days: list[dict[str, Any]]) -> dict[str, Any]:
    valid = [d for d in days if d["state"] in ("ruptura", "sin_ruptura")]
    brk = [d for d in valid if d["state"] == "ruptura"]
    closed = [d for d in brk if d["outcome"] in ("sigue", "falla")]
    sigue = sum(1 for d in closed if d["outcome"] == "sigue")
    by_side = {s: sum(1 for d in brk if d["side"] == s) for s in ("arriba", "abajo")}
    return {"days": len(valid), "no_data": sum(1 for d in days if d["state"] == "sin_datos"),
            "breaks": len(brk), "break_rate": len(brk) / len(valid) if valid else None, "by_side": by_side,
            "resolved": len(closed), "follow": sigue, "follow_rate": sigue / len(closed) if closed else None,
            "follow_ci95": wilson(sigue, len(closed)), "open": len(brk) - len(closed)}


def run(history_db: str, symbols: list[str], now_ms: int | None = None) -> dict[str, Any]:
    from .store import open_readonly

    now_ms = now_ms or int(time.time() * 1000)
    today = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).date()
    start_ms = (now_ms - now_ms % DAY_MS) - (HISTORY_DAYS + 1) * DAY_MS
    split = now_ms - now_ms % DAY_MS - DAY_MS  # klines hasta ayer 00:00 UTC; bars_1m desde ahi (en vivo)
    conn = open_readonly(history_db)
    out: dict[str, Any] = {"model_id": MODEL_ID, "ts_ms": now_ms, "range_min": RANGE_MIN, "window_h": WINDOW_H,
                           "history_days": HISTORY_DAYS, "symbols": {}}
    try:
        for sym in symbols:
            bars: dict[int, tuple[float, float, float]] = {}
            for t, h, lo, c in conn.execute(
                    "SELECT open_time_ms, high, low, close FROM klines WHERE exchange='binance' AND symbol=? AND "
                    "interval='1m' AND open_time_ms >= ? AND open_time_ms < ?", (sym, start_ms, split)):
                bars[t] = (h, lo, c)
            for t, h, lo, c in conn.execute(
                    "SELECT minute_ms, high, low, close FROM bars_1m WHERE exchange='binance' AND symbol=? AND "
                    "minute_ms >= ? AND close IS NOT NULL", (sym, split)):
                bars[t] = (h, lo, c)
            res: dict[str, Any] = {}
            for s in SESSIONS_OPEN:
                past, now_item = [], None
                for k in range(HISTORY_DAYS + 1, -2, -1):  # local: el "dia" de la sesion puede ser el UTC de ayer/mañana
                    d = today - timedelta(days=k)
                    o = session_open_ms(s, d)
                    if o is None or o > now_ms or o < start_ms:
                        continue
                    a = {"day": d.isoformat(), **analyze(bars, o, now_ms)}
                    if o + WINDOW_H * 3_600_000 > now_ms:
                        now_item = a  # la sesion en curso (o la ultima que abrio)
                    else:
                        past.append(a)
                res[s] = {"label": LABELS[s], "current": now_item, "history": summarize(past[-HISTORY_DAYS:]),
                          "recent": past[-5:][::-1]}
            out["symbols"][sym] = res
    finally:
        conn.close()
    return out


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 2:
        print("uso: python -m heatsignal.history.orb HISTORY_DB SIMBOLO...", file=sys.stderr)
        return 2
    json.dump(run(args[0], args[1:]), sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
