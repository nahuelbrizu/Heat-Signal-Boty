"""
Corazonadas + maquina del tiempo (etapa 1b, 2026-12-08). Nunca plata real.

Una corazonada es una operacion que el usuario imagina: par, direccion, stop %, toma %, horizonte y por que. Se GUARDA
ANTES de saber el resultado (anti-p-hacking: cuentan todas, no solo las que salieron bien) con la simulacion adjunta,
y se resuelve sola al vencer el horizonte con velas reales de 1m (Binance). Se puede mandar al bot manual o a la
demo (paper/manual.py, con la revision de riesgo de siempre).

Maquina del tiempo (adaptada de trader-timemachine, github.com/Jakeschincariol/day-trader-skill, MIT, a cripto 24/7):
  - Pool: velas de 5m de los ultimos 60 dias del par (bars_1m de Binance agregadas; una vela de 5m necesita >= 4
    minutos), cada una como 4 cocientes contra el cierre anterior. Sin el dia de hoy.
  - Replay: desde el precio de entrada, para cada vela del horizonte se sortea una vela pasada de la MISMA hora del
    dia (+-2 velas: en cripto la hora del dia reemplaza a la sesion de la bolsa) y se escala al precio actual. Se
    mira primero el stop y despues la toma: si una vela toca los dos, cuenta como stop.
  - Historia: la misma regla sobre cada dia real del pool, entrando a la misma hora.
  - Veredicto: entre las replicas que tocan un lado, la toma tiene que salir primero en 1/(1+R) para empatar
    (R = toma/stop). Menos de 5 puntos de diferencia: "moneda al aire"/"punto de equilibrio"; 5-15: "se inclina";
    15 o mas: "fuertemente". Semilla fija (19) para poder repetirlo.
  - Limite honesto: sortea velas como si fueran independientes (no ve rachas de volatilidad ni noticias). Es un
    chequeo de realidad, no una probabilidad ni una prediccion.

Corre en un subproceso con nice (como las velas del dia): Python puro, no compite con la ingesta.
    python -m heatsignal.paper.hunches sim HISTORY_DB '{"symbol": "BTC-USDT", ...}'
"""

from __future__ import annotations

import json
import random
import sqlite3
import sys
import time
import uuid
from pathlib import Path
from typing import Any

MIN_MS = 60_000
BAR_MS = 5 * MIN_MS
DAY_MS = 86_400_000
BUCKETS = DAY_MS // BAR_MS  # 288 velas de 5m por dia
POOL_DAYS = 60
MIN_POOL_DAYS = 20
REPLAYS = 5000
SEED = 19
WINDOW = 2
MAX_HORIZON_H = 48
MODEL_ID = "timemachine-v1"


# ---- velas -------------------------------------------------------------------------------------------------

def bars_5m(rows: list[tuple]) -> list[tuple[int, float, float, float, float]]:
    """(minute_ms, open, high, low, close) de 1m -> velas de 5m con >= 4 minutos."""
    out: list[tuple[int, float, float, float, float]] = []
    cur: list[tuple] = []
    for r in rows:
        if r[4] is None:
            continue
        t = r[0] - r[0] % BAR_MS
        if cur and cur[0][0] - cur[0][0] % BAR_MS != t:
            _flush(cur, out)
            cur = []
        cur.append(r)
    _flush(cur, out)
    return out


def _flush(cur: list[tuple], out: list) -> None:
    if len(cur) >= 4:
        t = cur[0][0] - cur[0][0] % BAR_MS
        out.append((t, float(cur[0][1]), max(float(r[2]) for r in cur), min(float(r[3]) for r in cur), float(cur[-1][4])))


def bucket(t_ms: int) -> int:
    return int((t_ms % DAY_MS) // BAR_MS)


def ratio_pool(bars: list[tuple]) -> list[list[tuple[float, float, float, float]]]:
    pool: list[list[tuple[float, float, float, float]]] = [[] for _ in range(BUCKETS)]
    for prev, b in zip(bars, bars[1:]):
        if b[0] - prev[0] != BAR_MS or prev[4] <= 0:
            continue
        pc = prev[4]
        pool[bucket(b[0])].append((b[1] / pc, b[2] / pc, b[3] / pc, b[4] / pc))
    return pool


# ---- simulacion ------------------------------------------------------------------------------------------

def _walk(side: str, entry: float, stop: float, take: float, steps) -> tuple[str, float]:
    """Recorre velas (o,h,l,c en precio) y devuelve (resultado, precio final). Stop antes que toma."""
    long = side == "long"
    stop_px = entry * (1 - stop) if long else entry * (1 + stop)
    take_px = entry * (1 + take) if long else entry * (1 - take)
    p = entry
    for _o, h, lo, c in steps:
        if (lo <= stop_px) if long else (h >= stop_px):
            return "stop", stop_px
        if (h >= take_px) if long else (lo <= take_px):
            return "toma", take_px
        p = c
    return "ninguno", p


def _r(outcome: str, final: float, entry: float, side: str, stop: float, take: float) -> float:
    if outcome == "stop":
        return -1.0
    if outcome == "toma":
        return take / stop
    move = (final / entry - 1) * (1 if side == "long" else -1)
    return move / stop


def simulate(pool: list[list[tuple]], *, entry: float, side: str, stop: float, take: float, start_bucket: int,
             n_bars: int, replays: int = REPLAYS, seed: int = SEED, window: int = WINDOW) -> dict[str, Any]:
    rng = random.Random(seed)
    cands = []
    for k in range(n_bars):
        b = (start_bucket + 1 + k) % BUCKETS
        merged = [x for d in range(-window, window + 1) for x in pool[(b + d) % BUCKETS]]
        if not merged:
            raise ValueError(f"sin velas en el pool para la hora {b}")
        cands.append(merged)
    counts = {"toma": 0, "stop": 0, "ninguno": 0}
    rs, finals, green = [], [], 0
    for _ in range(replays):
        p = entry
        steps = []
        for merged in cands:
            o, h, lo, c = rng.choice(merged)
            steps.append((p * o, p * h, p * lo, p * c))
            p *= c
        outcome, final = _walk(side, entry, stop, take, steps)
        counts[outcome] += 1
        r = _r(outcome, final if outcome == "ninguno" else p, entry, side, stop, take)
        rs.append(r)
        finals.append(p)
        green += outcome == "toma" or (outcome == "ninguno" and r > 0)
    finals.sort()
    q = lambda f: finals[min(len(finals) - 1, int(f * len(finals)))]  # noqa: E731
    return {"replays": replays, "seed": seed, "toma": counts["toma"] / replays, "stop": counts["stop"] / replays,
            "ninguno": counts["ninguno"] / replays, "green": green / replays, "avg_r": sum(rs) / len(rs),
            "final_p5": q(0.05), "final_p50": q(0.5), "final_p95": q(0.95)}


def history(bars: list[tuple], *, side: str, stop: float, take: float, start_bucket: int, n_bars: int) -> dict[str, Any]:
    """La misma regla sobre cada dia real: entra al cierre de la vela de esa hora y recorre las n_bars siguientes."""
    idx = {b[0]: i for i, b in enumerate(bars)}
    counts = {"toma": 0, "stop": 0, "ninguno": 0}
    rs = []
    for i, b in enumerate(bars):
        if bucket(b[0]) != start_bucket:
            continue
        nxt = [idx.get(b[0] + (k + 1) * BAR_MS) for k in range(n_bars)]
        if any(j is None for j in nxt):
            continue
        steps = [bars[j][1:] for j in nxt]
        outcome, final = _walk(side, b[4], stop, take, steps)
        counts[outcome] += 1
        rs.append(_r(outcome, final, b[4], side, stop, take))
    n = sum(counts.values())
    return {"n": n, **counts, "avg_r": sum(rs) / n if n else None}


def verdict(sim: dict[str, Any], stop: float, take: float) -> list[str]:
    R = take / stop
    be = 1 / (1 + R)
    hit = sim["toma"] + sim["stop"]
    lines = []
    if hit <= 0:
        return ["Ninguna replica toco el stop ni la toma: decide el precio al final del horizonte."]
    share = sim["toma"] / hit
    d = (share - be) * 100
    if abs(d) < 5:
        label = "Casi una moneda al aire" if abs(R - 1) < 1e-9 else "Cerca del punto de equilibrio"
    else:
        side = "la toma" if d > 0 else "el stop"
        label = ("Fuertemente hacia " if abs(d) >= 15 else "Se inclina hacia ") + side
    lines.append(f"{label}: toma primero {sim['toma']:.1%} vs stop primero {sim['stop']:.1%} (con R {R:.2f} hace falta "
                 f"que la toma salga primero en {be:.0%} de las que tocan un lado; salio en {share:.0%}).")
    if sim["ninguno"] > 0.4:
        lines.append(f"{sim['ninguno']:.1%} de las replicas no toco ninguno: los decide el precio al final del horizonte.")
    if abs(d) >= 5 and (sim["avg_r"] > 0) != (d > 0):
        lines.append(f"Ojo: el R medio ({sim['avg_r']:+.3f}) va en contra de esa inclinacion, por las que no tocan ninguno.")
    return lines


def run_sim(history_db: str | Path, p: dict[str, Any], now_ms: int | None = None) -> dict[str, Any]:
    """Simulacion completa para una corazonada. p: symbol, side, stop_pct, take_pct, horizon_h."""
    from ..history.store import open_readonly

    now_ms = now_ms or int(time.time() * 1000)
    side, stop, take = p["side"], float(p["stop_pct"]) / 100, float(p["take_pct"]) / 100
    n_bars = int(round(float(p["horizon_h"]) * 12))
    if side not in ("long", "short") or not (0 < stop < 0.5) or not (0 < take < 5) or not (1 <= n_bars <= MAX_HORIZON_H * 12):
        raise ValueError("parametros invalidos: lado long/short, stop 0-50 %, toma 0-500 %, horizonte 5 min a 48 h")
    day0 = now_ms - now_ms % DAY_MS
    conn = open_readonly(history_db)
    try:
        # pool: klines de 1m de Binance (historia larga); entrada: el ultimo minuto cerrado de bars_1m (en vivo)
        rows = conn.execute("SELECT open_time_ms, open, high, low, close FROM klines WHERE exchange='binance' AND "
                            "symbol=? AND interval='1m' AND open_time_ms >= ? AND open_time_ms < ? ORDER BY open_time_ms",
                            (p["symbol"], day0 - POOL_DAYS * DAY_MS, day0)).fetchall()
        last = conn.execute("SELECT minute_ms, close FROM bars_1m WHERE exchange='binance' AND symbol=? AND "
                            "minute_ms < ? AND close IS NOT NULL ORDER BY minute_ms DESC LIMIT 1",
                            (p["symbol"], now_ms - now_ms % MIN_MS)).fetchone()
    finally:
        conn.close()
    past = bars_5m(rows)
    if last is None:
        raise ValueError(f"sin precio reciente de {p['symbol']} en la base")
    entry, entry_ms = float(last[1]), int(last[0])
    days = len({b[0] // DAY_MS for b in past})
    out: dict[str, Any] = {"model_id": MODEL_ID, "symbol": p["symbol"], "side": side, "entry": entry,
                           "entry_ms": entry_ms, "stop_pct": stop * 100, "take_pct": take * 100,
                           "horizon_h": n_bars / 12, "pool_days": days, "data_gaps": []}
    if days < MIN_POOL_DAYS:
        out["status"] = "missing"
        out["reason"] = f"hacen falta {MIN_POOL_DAYS} dias de velas de 5m y hay {days}"
        return out
    start = bucket(entry_ms - entry_ms % BAR_MS)
    out["status"] = "ok"
    out["sim"] = simulate(ratio_pool(past), entry=entry, side=side, stop=stop, take=take, start_bucket=start,
                          n_bars=n_bars)
    out["history"] = history(past, side=side, stop=stop, take=take, start_bucket=start, n_bars=n_bars)
    out["verdict"] = verdict(out["sim"], stop, take)
    out["nota"] = ("Simulacion con las velas de 5m de los ultimos dias del par a la misma hora: no es una prediccion. "
                   "Noticias, eventos y rachas de volatilidad pueden hacer cosas que esos dias no hicieron.")
    return out


# ---- corazonadas (data/panel_actions.sqlite) ---------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS hunches (
  id TEXT PRIMARY KEY, ts_ms INTEGER NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL,
  entry REAL NOT NULL, entry_ms INTEGER NOT NULL, stop_pct REAL NOT NULL, take_pct REAL NOT NULL,
  horizon_h REAL NOT NULL, due_ms INTEGER NOT NULL, reason TEXT, sim TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hunch_outcomes (
  hunch_id TEXT PRIMARY KEY REFERENCES hunches(id), ts_ms INTEGER NOT NULL, outcome TEXT NOT NULL,
  exit_price REAL, exit_ms INTEGER, r REAL, data_gaps TEXT
);
CREATE TABLE IF NOT EXISTS hunch_trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT, hunch_id TEXT NOT NULL REFERENCES hunches(id), ts_ms INTEGER NOT NULL,
  bot TEXT NOT NULL, trade_id INTEGER NOT NULL
);
"""
for _t in ("hunches", "hunch_outcomes", "hunch_trades"):
    SCHEMA += (f"CREATE TRIGGER IF NOT EXISTS {_t}_no_update BEFORE UPDATE ON {_t} "
               f"BEGIN SELECT RAISE(ABORT, '{_t} es append-only'); END;\n"
               f"CREATE TRIGGER IF NOT EXISTS {_t}_no_delete BEFORE DELETE ON {_t} "
               f"BEGIN SELECT RAISE(ABORT, '{_t} es append-only'); END;\n")


def resolve(minutes: list[tuple], h: dict[str, Any]) -> dict[str, Any]:
    """Resultado real con velas de 1m (minute_ms, open, high, low, close) entre la entrada y el vencimiento."""
    side, stop, take, entry = h["side"], h["stop_pct"] / 100, h["take_pct"] / 100, h["entry"]
    steps = [(r[1], r[2], r[3], r[4]) for r in minutes if r[4] is not None]
    expected = int((h["due_ms"] - h["entry_ms"]) // MIN_MS)
    gaps = []
    if not steps:
        return {"outcome": "sin_datos", "exit_price": None, "exit_ms": None, "r": None,
                "data_gaps": ["sin velas de 1m entre la entrada y el vencimiento"]}
    if len(steps) < 0.9 * expected:
        gaps.append(f"{expected - len(steps)} de {expected} minutos sin precio")
    long = side == "long"
    stop_px = entry * (1 - stop) if long else entry * (1 + stop)
    take_px = entry * (1 + take) if long else entry * (1 - take)
    for r in minutes:
        if r[4] is None:
            continue
        if (r[3] <= stop_px) if long else (r[2] >= stop_px):
            return {"outcome": "stop", "exit_price": stop_px, "exit_ms": r[0], "r": -1.0, "data_gaps": gaps}
        if (r[2] >= take_px) if long else (r[3] <= take_px):
            return {"outcome": "toma", "exit_price": take_px, "exit_ms": r[0], "r": take / stop, "data_gaps": gaps}
    last = [r for r in minutes if r[4] is not None][-1]
    return {"outcome": "vencida", "exit_price": float(last[4]), "exit_ms": last[0],
            "r": _r("ninguno", float(last[4]), entry, side, stop, take), "data_gaps": gaps}


class HunchStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=5.0)
        c.execute("PRAGMA journal_mode=WAL")
        return c

    def add(self, sim: dict[str, Any], reason: str, now_ms: int | None = None) -> str:
        if sim.get("status") != "ok":
            raise ValueError(sim.get("reason") or "sin simulacion")
        hid = uuid.uuid4().hex[:12]
        now_ms = now_ms or int(time.time() * 1000)
        due = sim["entry_ms"] + MIN_MS + int(sim["horizon_h"] * 3_600_000)
        with self._conn() as c:
            c.execute("INSERT INTO hunches VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                      (hid, now_ms, sim["symbol"], sim["side"], sim["entry"], sim["entry_ms"], sim["stop_pct"],
                       sim["take_pct"], sim["horizon_h"], due, (reason or "").strip()[:500] or None, json.dumps(sim)))
        return hid

    def link_trade(self, hid: str, bot: str, trade_id: int, now_ms: int | None = None) -> None:
        with self._conn() as c:
            c.execute("INSERT INTO hunch_trades (hunch_id, ts_ms, bot, trade_id) VALUES (?,?,?,?)",
                      (hid, now_ms or int(time.time() * 1000), bot, int(trade_id)))

    def get(self, hid: str) -> dict[str, Any] | None:
        return next(iter(self.list(hid=hid)), None)

    def list(self, limit: int = 100, hid: str | None = None) -> list[dict[str, Any]]:
        q = ("SELECT h.id, h.ts_ms, h.symbol, h.side, h.entry, h.entry_ms, h.stop_pct, h.take_pct, h.horizon_h, h.due_ms, "
             "h.reason, h.sim, o.outcome, o.exit_price, o.exit_ms, o.r, o.data_gaps FROM hunches h "
             "LEFT JOIN hunch_outcomes o ON o.hunch_id = h.id")
        args: list[Any] = []
        if hid:
            q += " WHERE h.id = ?"
            args.append(hid)
        q += " ORDER BY h.ts_ms DESC LIMIT ?"
        args.append(limit)
        with self._conn() as c:
            rows = c.execute(q, args).fetchall()
            trades: dict[str, list] = {}
            for t in c.execute("SELECT hunch_id, bot, trade_id, ts_ms FROM hunch_trades ORDER BY id").fetchall():
                trades.setdefault(t[0], []).append({"bot": t[1], "trade_id": t[2], "ts_ms": t[3]})
        keys = ("id", "ts_ms", "symbol", "side", "entry", "entry_ms", "stop_pct", "take_pct", "horizon_h", "due_ms",
                "reason")
        out = []
        for r in rows:
            d = dict(zip(keys, r[:11]))
            d["sim"] = json.loads(r[11])
            d["outcome"] = None if r[12] is None else {"outcome": r[12], "exit_price": r[13], "exit_ms": r[14],
                                                       "r": r[15], "data_gaps": json.loads(r[16] or "[]")}
            d["trades"] = trades.get(d["id"], [])
            out.append(d)
        return out

    def resolve_due(self, history_db: str | Path | None, now_ms: int | None = None) -> int:
        """Resuelve las vencidas sin resultado. Devuelve cuantas resolvio."""
        from ..history.store import open_readonly

        now_ms = now_ms or int(time.time() * 1000)
        with self._conn() as c:
            due = c.execute("SELECT id, symbol, side, entry, entry_ms, stop_pct, take_pct, due_ms FROM hunches h "
                            "WHERE due_ms <= ? AND NOT EXISTS (SELECT 1 FROM hunch_outcomes o WHERE o.hunch_id = h.id)",
                            (now_ms - 2 * MIN_MS,)).fetchall()
        if not due or not history_db or not Path(history_db).exists():
            return 0
        conn = open_readonly(history_db)
        done = []
        try:
            for hid, sym, side, entry, entry_ms, stop, take, due_ms in due:
                rows = conn.execute("SELECT minute_ms, open, high, low, close FROM bars_1m WHERE exchange='binance' AND "
                                    "symbol=? AND minute_ms > ? AND minute_ms < ? ORDER BY minute_ms",
                                    (sym, entry_ms, due_ms)).fetchall()
                res = resolve(rows, {"side": side, "entry": entry, "entry_ms": entry_ms, "stop_pct": stop,
                                     "take_pct": take, "due_ms": due_ms})
                done.append((hid, res))
        finally:
            conn.close()
        with self._conn() as c:
            for hid, res in done:
                c.execute("INSERT OR IGNORE INTO hunch_outcomes VALUES (?,?,?,?,?,?,?)",
                          (hid, now_ms, res["outcome"], res["exit_price"], res["exit_ms"], res["r"],
                           json.dumps(res["data_gaps"])))
        return len(done)


def stats(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Cuanto aciertan las corazonadas: acierto = R > 0 (toma, o vencida a favor). Con IC de Wilson."""
    from .freqtrade_db import wilson

    res = [h["outcome"] for h in items if h["outcome"] and h["outcome"]["r"] is not None]
    wins = sum(1 for o in res if o["r"] > 0)
    sims = [h["sim"]["sim"]["green"] for h in items if h["outcome"] and h["outcome"]["r"] is not None]
    return {"total": len(items), "resolved": len(res), "pending": sum(1 for h in items if not h["outcome"]),
            "wins": wins, "rate": wins / len(res) if res else None, "ci95": wilson(wins, len(res)),
            "avg_r": sum(o["r"] for o in res) / len(res) if res else None,
            "sim_green_mean": sum(sims) / len(sims) if sims else None,
            "by_outcome": {k: sum(1 for o in res if o["outcome"] == k) for k in ("toma", "stop", "vencida")}}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 3 or args[0] != "sim":
        print("uso: python -m heatsignal.paper.hunches sim HISTORY_DB JSON", file=sys.stderr)
        return 2
    try:
        out = run_sim(args[1], json.loads(args[2]))
    except ValueError as exc:
        out = {"status": "error", "reason": str(exc)}
    json.dump(out, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
