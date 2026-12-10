"""
Mesa de traders autonomos (desk-v1, 2026-12-09). Pedido del usuario: "todo tiene que ser llevado a cabo por
agentes autonomos".

Cada mesa es un agente LLM (modelo barato) con un mandato fijo. En cada corrida (heatsignal-desks.timer):
  1. resuelve sus operaciones vencidas contra velas reales de 1m (misma regla que las corazonadas),
  2. mira el mercado (bars_1m de los 4 exchanges, ultimas 24 h) y sus propias operaciones,
  3. decide `operar` (una sola por corrida) o `pasar`, con tesis e invalidacion,
  4. el agente de Riesgo (codigo, sin LLM) aprueba o bloquea con motivo,
  5. el Jefe de mesa (LLM, una llamada por ronda y solo si hay propuestas) mira la cartera y puede vetar choques o
     concentracion (no opina de mercado); si falla, queda lo de riesgo y se declara,
  6. lo aprobado se guarda ANTES de saber el resultado con la simulacion de la maquina del tiempo.

Todo con plata simulada: nunca se manda a un exchange. Todas las decisiones (operar, pasar, bloqueada, sin LLM,
error) quedan en desk_runs, append-only. Las operaciones viven en <data>/desks.sqlite con el mismo esquema que las
corazonadas (paper/hunches.HunchStore), separadas de las tuyas.

Gasto: usa el tope semanal comun (agents/spend.py) y ademas un subtope propio HEATSIGNAL_DESK_WEEKLY_USD (default 1)
para no dejar sin LLM al grafo. Cambiar el mandato o las reglas de una mesa = mesa nueva (id nuevo), nunca editar.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

MODEL_ID = "desk-v1"
SYMBOLS = ("BTC-USDT", "ETH-USDT", "SOL-USDT", "XRP-USDT", "BNB-USDT", "XLM-USDT", "TRX-USDT")
HOUR_MS = 3_600_000

DESKS: dict[str, dict[str, str]] = {
    "tendencia-v1": {"name": "Tendencia", "mandate":
        "Seguís tendencias: entrás a favor de movimientos sostenidos de 4 a 24 h cuando el precio rompe su rango "
        "con flujo comprador/vendedor que acompaña. No peleás contra la tendencia."},
    "reversion-v1": {"name": "Reversión", "mandate":
        "Operás excesos: entrás en contra de movimientos bruscos (1 a 4 h) que llegan con liquidaciones masivas o "
        "funding extremo, buscando una vuelta parcial. Stops cortos."},
    "flujo-v1": {"name": "Flujo", "mandate":
        "Operás derivados: funding, open interest, liquidaciones y flujo taker de los 4 exchanges. Buscás "
        "posicionamiento desbalanceado (ej.: OI subiendo con funding muy positivo y precio que no sube)."},
    "sesiones-v1": {"name": "Sesiones", "mandate":
        "Operás aperturas de sesión (Asia 00:00, Londres 08:00, Nueva York 13:30-14:30 UTC): solo entrás cerca de "
        "una apertura, a favor de la ruptura de su primera media hora, con horizonte corto (1 a 6 h)."},
}

RISK = {"max_open_desk": 2, "max_open_symbol_all": 3, "stop": (0.3, 5.0), "take_max": 15.0, "horizon": (1.0, 48.0),
        "pause_last_n": 20, "pause_sum_r": -6.0}

SCHEMA = """
CREATE TABLE IF NOT EXISTS desk_runs (
  id TEXT PRIMARY KEY, ts_ms INTEGER NOT NULL, desk TEXT NOT NULL, status TEXT NOT NULL,
  decision TEXT, risk TEXT, hunch_id TEXT, model TEXT, detail TEXT
);
CREATE TRIGGER IF NOT EXISTS desk_runs_no_update BEFORE UPDATE ON desk_runs
  BEGIN SELECT RAISE(ABORT, 'desk_runs es append-only'); END;
CREATE TRIGGER IF NOT EXISTS desk_runs_no_delete BEFORE DELETE ON desk_runs
  BEGIN SELECT RAISE(ABORT, 'desk_runs es append-only'); END;
"""


class DeskDecision(BaseModel):
    action: Literal["operar", "pasar"] = Field(description="operar = abrir UNA operacion simulada; pasar = nada")
    symbol: str | None = Field(None, description="uno de los pares del snapshot, ej. BTC-USDT")
    side: Literal["long", "short"] | None = None
    stop_pct: float | None = Field(None, description="distancia al stop en % del precio")
    take_pct: float | None = Field(None, description="distancia a la toma en % del precio")
    horizon_h: float | None = Field(None, description="horas hasta cerrar si no toca stop ni toma")
    thesis: str = Field(description="por que, con los numeros del snapshot (max 400 caracteres)")
    invalidation: str = Field("", description="que te haria estar equivocado")


# ---- mercado -----------------------------------------------------------------------------------------------

def _pct(a: float | None, b: float | None) -> float | None:
    return round((a / b - 1) * 100, 3) if a and b else None


def snapshot(history_db: str | Path, now_ms: int) -> dict[str, Any]:
    from ..history.store import open_readonly

    t0 = now_ms - now_ms % 60_000 - 24 * HOUR_MS
    conn = open_readonly(history_db)
    out: dict[str, Any] = {"utc": datetime.fromtimestamp(now_ms / 1000, timezone.utc).strftime("%a %Y-%m-%d %H:%M"),
                           "symbols": {}, "gaps": []}
    try:
        for sym in SYMBOLS:
            px = conn.execute("SELECT minute_ms, high, low, close FROM bars_1m WHERE exchange='binance' AND symbol=? "
                              "AND minute_ms >= ? AND close IS NOT NULL ORDER BY minute_ms", (sym, t0)).fetchall()
            if len(px) < 60:
                out["gaps"].append(f"{sym}: {len(px)} minutos en 24 h")
                continue
            last_ms, last = px[-1][0], px[-1][3]

            def at(h: float) -> float | None:
                cut = last_ms - h * HOUR_MS
                prev = [r[3] for r in px if r[0] <= cut]
                return prev[-1] if prev else None

            hi, lo = max(r[1] for r in px), min(r[2] for r in px)
            agg = conn.execute(
                "SELECT SUM(CASE WHEN minute_ms >= ? THEN buy_usd END), SUM(CASE WHEN minute_ms >= ? THEN sell_usd END), "
                "SUM(CASE WHEN minute_ms >= ? THEN liq_long_usd END), SUM(CASE WHEN minute_ms >= ? THEN liq_short_usd END), "
                "SUM(liq_long_usd), SUM(liq_short_usd) FROM bars_1m WHERE symbol=? AND minute_ms >= ?",
                (last_ms - HOUR_MS,) * 4 + (sym, t0)).fetchone()
            fund = conn.execute("SELECT AVG(f) FROM (SELECT funding_8h AS f, MAX(minute_ms) FROM bars_1m WHERE symbol=? "
                                "AND minute_ms >= ? AND funding_8h IS NOT NULL GROUP BY exchange)",
                                (sym, last_ms - HOUR_MS)).fetchone()[0]
            oi = conn.execute("SELECT SUM(CASE WHEN minute_ms >= ? THEN oi_usd END) / NULLIF(COUNT(CASE WHEN minute_ms >= ? "
                              "THEN oi_usd END), 0), SUM(CASE WHEN minute_ms < ? THEN oi_usd END) / NULLIF(COUNT(CASE WHEN "
                              "minute_ms < ? THEN oi_usd END), 0) FROM bars_1m WHERE symbol=? AND minute_ms >= ?",
                              (last_ms - 10 * 60_000,) * 2 + (last_ms - 4 * HOUR_MS + 10 * 60_000,) * 2
                              + (sym, last_ms - 4 * HOUR_MS)).fetchone()
            buy, sell = agg[0] or 0.0, agg[1] or 0.0
            out["symbols"][sym] = {
                "price": last, "chg_1h_pct": _pct(last, at(1)), "chg_4h_pct": _pct(last, at(4)),
                "chg_24h_pct": _pct(last, px[0][3]), "range_24h_pct": _pct(hi, lo),
                "pos_in_24h_range": round((last - lo) / (hi - lo), 3) if hi > lo else None,
                "taker_buy_share_1h": round(buy / (buy + sell), 3) if buy + sell else None,
                "liq_long_usd_1h": round(agg[2] or 0), "liq_short_usd_1h": round(agg[3] or 0),
                "liq_long_usd_24h": round(agg[4] or 0), "liq_short_usd_24h": round(agg[5] or 0),
                "funding_8h_pct": round(fund * 100, 4) if fund is not None else None,
                "oi_chg_4h_pct": _pct(oi[0], oi[1]),
                "minutes_since_last_bar": round((now_ms - last_ms) / 60_000, 1),
            }
    finally:
        conn.close()
    return out


# ---- registro ----------------------------------------------------------------------------------------------

class DeskStore:
    def __init__(self, path: str | Path) -> None:
        from ..paper.hunches import HunchStore

        self.path = Path(path)
        self.trades = HunchStore(self.path)
        with self._conn() as c:
            c.executescript(SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def record(self, desk: str, status: str, *, decision: dict | None = None, risk: dict | None = None,
               hunch_id: str | None = None, model: str | None = None, detail: str | None = None,
               now_ms: int | None = None) -> str:
        rid = uuid.uuid4().hex[:12]
        with self._conn() as c:
            c.execute("INSERT INTO desk_runs VALUES (?,?,?,?,?,?,?,?,?)",
                      (rid, now_ms or int(time.time() * 1000), desk, status,
                       json.dumps(decision, ensure_ascii=False) if decision else None,
                       json.dumps(risk, ensure_ascii=False) if risk else None, hunch_id, model, (detail or "")[:600]))
        return rid

    def runs(self, limit: int = 200, desk: str | None = None) -> list[dict[str, Any]]:
        q, a = "SELECT * FROM desk_runs", []
        if desk:
            q, a = q + " WHERE desk = ?", [desk]
        with self._conn() as c:
            rows = c.execute(q + " ORDER BY ts_ms DESC, rowid DESC LIMIT ?", (*a, limit)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["decision"] = json.loads(d["decision"]) if d["decision"] else None
            d["risk"] = json.loads(d["risk"]) if d["risk"] else None
            out.append(d)
        return out

    def desk_of(self) -> dict[str, str]:
        with self._conn() as c:
            return {h: d for h, d in c.execute("SELECT hunch_id, desk FROM desk_runs WHERE hunch_id IS NOT NULL")}

    def trades_by_desk(self) -> dict[str, list[dict[str, Any]]]:
        owner = self.desk_of()
        out: dict[str, list[dict[str, Any]]] = {}
        for h in self.trades.list(limit=5000):
            out.setdefault(owner.get(h["id"], "?"), []).append(h)
        return out


# ---- riesgo (agente de codigo, sin LLM) ----------------------------------------------------------------------

def risk_check(desk: str, d: DeskDecision, by_desk: dict[str, list[dict[str, Any]]], snap: dict[str, Any],
               now_ms: int) -> dict[str, Any]:
    blocks: list[str] = []
    mine = by_desk.get(desk, [])
    open_all = [h for hs in by_desk.values() for h in hs if not h["outcome"] and h["due_ms"] > now_ms]
    open_mine = [h for h in mine if not h["outcome"] and h["due_ms"] > now_ms]
    done = sorted([h for h in mine if h["outcome"] and h["outcome"]["r"] is not None], key=lambda h: h["ts_ms"])
    last = done[-RISK["pause_last_n"]:]
    sum_r = sum(h["outcome"]["r"] for h in last)
    if len(last) >= 10 and sum_r <= RISK["pause_sum_r"]:
        blocks.append(f"pausa automática: {sum_r:.1f} R en sus últimas {len(last)} operaciones")
    if d.symbol not in snap["symbols"]:
        blocks.append(f"par sin datos o fuera del universo: {d.symbol}")
    if not d.side:
        blocks.append("falta la dirección")
    lo, hi = RISK["stop"]
    if d.stop_pct is None or not lo <= d.stop_pct <= hi:
        blocks.append(f"stop fuera de {lo}–{hi} %")
    if d.take_pct is None or not (d.stop_pct or 0) <= d.take_pct <= RISK["take_max"]:
        blocks.append(f"toma tiene que ser ≥ stop y ≤ {RISK['take_max']} %")
    lo, hi = RISK["horizon"]
    if d.horizon_h is None or not lo <= d.horizon_h <= hi:
        blocks.append(f"horizonte fuera de {lo:.0f}–{hi:.0f} h")
    if len(open_mine) >= RISK["max_open_desk"]:
        blocks.append(f"la mesa ya tiene {len(open_mine)} abiertas (máx. {RISK['max_open_desk']})")
    if any(h["symbol"] == d.symbol for h in open_mine):
        blocks.append(f"la mesa ya tiene {d.symbol} abierta")
    n_sym = sum(1 for h in open_all if h["symbol"] == d.symbol)
    if n_sym >= RISK["max_open_symbol_all"]:
        blocks.append(f"{d.symbol} ya tiene {n_sym} abiertas entre todas las mesas")
    s = snap["symbols"].get(d.symbol or "")
    if s and s["minutes_since_last_bar"] > 5:
        blocks.append(f"precio de {d.symbol} viejo ({s['minutes_since_last_bar']} min)")
    return {"ok": not blocks, "blocks": blocks, "rules": RISK, "open_mine": len(open_mine), "last_sum_r": round(sum_r, 2)}


# ---- agente ----------------------------------------------------------------------------------------------------

def desk_budget(now: datetime | None = None) -> tuple[bool, str | None]:
    from ..agents.spend import budget_state

    b = budget_state(now=now)
    if not b.allowed:
        return False, b.reason
    cap = float(os.environ.get("HEATSIGNAL_DESK_WEEKLY_USD", "1"))
    used = sum(v for k, v in b.by_source.items() if k.startswith("desk"))
    if used >= cap:
        return False, f"subtope de las mesas alcanzado: US${used:.2f} de US${cap:.2f} desde el lunes"
    return True, None


def _own_summary(trades: list[dict[str, Any]], now_ms: int) -> dict[str, Any]:
    done = [h for h in trades if h["outcome"] and h["outcome"]["r"] is not None]
    return {
        "open": [{"symbol": h["symbol"], "side": h["side"], "entry": h["entry"], "stop_pct": h["stop_pct"],
                  "take_pct": h["take_pct"], "due_in_h": round((h["due_ms"] - now_ms) / HOUR_MS, 1)}
                 for h in trades if not h["outcome"] and h["due_ms"] > now_ms],
        "resolved": len(done), "sum_r": round(sum(h["outcome"]["r"] for h in done), 2),
        "last_5": [{"symbol": h["symbol"], "side": h["side"], "outcome": h["outcome"]["outcome"],
                    "r": round(h["outcome"]["r"], 2), "thesis": (h["reason"] or "")[:160]}
                   for h in sorted(done, key=lambda h: -h["ts_ms"])[:5]],
    }


def prompt(desk: str, snap: dict[str, Any], own: dict[str, Any]) -> list[tuple[str, str]]:
    m = DESKS[desk]
    sys = ("Sos el trader autónomo de la mesa '" + m["name"] + "' de HeatSignal. Operás SOLO con dinero simulado. "
           + m["mandate"] + " Decidís solo: `operar` UNA operación o `pasar`. Pasar es una buena decisión cuando no "
           "hay una situación clara de tu mandato; no operes por operar. Cada operación queda registrada antes del "
           "resultado y te juzgan por R (+1 R = ganar lo arriesgado al stop). Un agente de riesgo bloquea: stop "
           f"{RISK['stop'][0]}–{RISK['stop'][1]} %, toma ≥ stop y ≤ {RISK['take_max']} %, horizonte "
           f"{RISK['horizon'][0]:.0f}–{RISK['horizon'][1]:.0f} h, máx. {RISK['max_open_desk']} abiertas y un par a la vez. "
           "Usá solo los números del snapshot; no inventes datos. Respondé en español.")
    user = ("Snapshot de mercado (UTC " + snap["utc"] + "; cambios en %, liquidaciones en USD de los 4 exchanges, "
            "funding promedio equivalente 8 h en %):\n" + json.dumps(snap["symbols"], ensure_ascii=False)
            + ("\nHuecos de datos: " + "; ".join(snap["gaps"]) if snap["gaps"] else "")
            + "\n\nTu mesa:\n" + json.dumps(own, ensure_ascii=False))
    return [("system", sys), ("human", user)]


JEFE = "jefe-v1"


class JefeItem(BaseModel):
    desk: str = Field(description="id de la mesa de la propuesta")
    approve: bool = Field(description="true = se guarda; false = veto")
    reason: str = Field(description="por que (max 300 caracteres)")


class JefeReview(BaseModel):
    reviews: list[JefeItem]
    memo: str = Field(description="lectura de la cartera en 1-3 frases")


def _make(schema: Any) -> tuple[Any, str]:
    from ..agents.llm_factory import make_llms

    routing = make_llms(source="desk")
    cheap = routing.cheap
    models = getattr(cheap, "models", None)
    first = models[0] if models else cheap
    name = getattr(first, "model", None) or getattr(first, "model_name", None) or "cheap"
    return cheap.with_structured_output(schema), str(name)


def make_agent() -> tuple[Any, str]:
    return _make(DeskDecision)


def make_jefe() -> tuple[Any, str]:
    return _make(JefeReview)


def jefe_prompt(props: list[dict[str, Any]], by_desk: dict[str, list[dict[str, Any]]], now_ms: int) -> list[tuple[str, str]]:
    book = {DESKS[k]["name"] if k in DESKS else k: _own_summary(v, now_ms) for k, v in by_desk.items()}
    sys = ("Sos el jefe de la mesa de traders autónomos de HeatSignal (dinero simulado). Las mesas ya propusieron y el "
           "agente de riesgo aprobó estas operaciones. Tu trabajo es la cartera: vetá una propuesta solo si choca con "
           "otra (direcciones opuestas en el mismo par, entre propuestas o contra abiertas), si concentra demasiado "
           "riesgo en una misma dirección del mercado, o si la tesis no usa los números que cita. No vetes por "
           "opinión de mercado: cada mesa tiene su mandato y se la juzga por su resultado. Respondé una revisión por "
           "propuesta, en español.")
    user = ("Propuestas de esta ronda:\n" + json.dumps(props, ensure_ascii=False)
            + "\n\nCartera actual por mesa:\n" + json.dumps(book, ensure_ascii=False))
    return [("system", sys), ("human", user)]


def jefe_review(props: list[dict[str, Any]], by_desk: dict[str, list[dict[str, Any]]], jefe: Any, store: DeskStore,
                model: str, now_ms: int) -> dict[str, tuple[bool, str]]:
    """{desk: (aprueba, motivo)}. Si el jefe falla, aprueba lo que aprobo riesgo y lo declara (nunca en silencio)."""
    try:
        r = jefe.invoke(jefe_prompt(props, by_desk, now_ms))
        if isinstance(r, dict):
            r = JefeReview(**r)
        got = {i.desk: (bool(i.approve), i.reason[:300]) for i in r.reviews}
        out = {p["desk"]: got.get(p["desk"], (True, "el jefe no la revisó: queda lo de riesgo")) for p in props}
        store.record(JEFE, "revisó", decision=r.model_dump(), model=model, detail=r.memo, now_ms=now_ms)
        return out
    except Exception as exc:  # noqa: BLE001 - se declara
        store.record(JEFE, "error", model=model, detail=f"LLM: {type(exc).__name__}: {exc}"[:600], now_ms=now_ms)
        return {p["desk"]: (True, "jefe sin respuesta: queda lo aprobado por riesgo") for p in props}


def propose(desk: str, store: DeskStore, snap: dict[str, Any], agent: Any, model: str,
            by_desk: dict[str, list[dict[str, Any]]], now_ms: int) -> tuple[str, Any]:
    own = _own_summary(by_desk.get(desk, []), now_ms)
    try:
        d = agent.invoke(prompt(desk, snap, own))
        if isinstance(d, dict):
            d = DeskDecision(**d)
    except Exception as exc:  # noqa: BLE001 - se declara
        store.record(desk, "error", model=model, detail=f"LLM: {type(exc).__name__}: {exc}"[:600], now_ms=now_ms)
        return "error", None
    dec = d.model_dump()
    if d.action == "pasar":
        store.record(desk, "pasó", decision=dec, model=model, now_ms=now_ms)
        return "pasó", None
    risk = risk_check(desk, d, by_desk, snap, now_ms)
    if not risk["ok"]:
        store.record(desk, "bloqueada", decision=dec, risk=risk, model=model, now_ms=now_ms)
        return "bloqueada", None
    return "propuesta", (d, risk)


def place(desk: str, d: DeskDecision, risk: dict[str, Any], store: DeskStore, history_db: str | Path, model: str,
          sim_fn: Any, now_ms: int) -> str:
    dec = d.model_dump()
    try:
        sim = sim_fn(history_db, {"symbol": d.symbol, "side": d.side, "stop_pct": d.stop_pct, "take_pct": d.take_pct,
                                  "horizon_h": d.horizon_h}, now_ms)
        hid = store.trades.add(sim, f"[{DESKS[desk]['name']}] {d.thesis}"[:500], now_ms=now_ms)
    except Exception as exc:  # noqa: BLE001
        store.record(desk, "error", decision=dec, risk=risk, model=model,
                     detail=f"simulación: {type(exc).__name__}: {exc}"[:600], now_ms=now_ms)
        return "error"
    store.record(desk, "operó", decision=dec, risk=risk, hunch_id=hid, model=model, now_ms=now_ms)
    return "operó"


def run(store: DeskStore, history_db: str | Path, *, agent_factory: Any = make_agent, budget: Any = desk_budget,
        sim_fn: Any = None, now_ms: int | None = None, desks: list[str] | None = None,
        jefe_factory: Any = make_jefe) -> dict[str, str]:
    from ..paper.hunches import run_sim

    now_ms = now_ms or int(time.time() * 1000)
    sim_fn = sim_fn or run_sim
    store.trades.resolve_due(history_db, now_ms=now_ms)
    desks = desks or list(DESKS)
    ok, why = budget()
    if not ok:
        for k in desks:
            store.record(k, "sin_llm", detail=why, now_ms=now_ms)
        return {k: "sin_llm" for k in desks}
    try:
        agent, model = agent_factory()
    except Exception as exc:  # noqa: BLE001
        for k in desks:
            store.record(k, "sin_llm", detail=f"{type(exc).__name__}: {exc}"[:600], now_ms=now_ms)
        return {k: "sin_llm" for k in desks}
    snap = snapshot(history_db, now_ms)
    by_desk = store.trades_by_desk()
    out: dict[str, str] = {}
    pend: dict[str, tuple[DeskDecision, dict[str, Any]]] = {}
    for k in desks:
        out[k], p = propose(k, store, snap, agent, model, by_desk, now_ms)
        if p:
            pend[k] = p
    if not pend:
        return out
    props = [{"desk": k, "mesa": DESKS[k]["name"], **d.model_dump()} for k, (d, _r) in pend.items()]
    try:
        jefe, jmodel = jefe_factory()
        verdicts = jefe_review(props, by_desk, jefe, store, jmodel, now_ms)
    except Exception as exc:  # noqa: BLE001 - se declara
        store.record(JEFE, "sin_llm", detail=f"{type(exc).__name__}: {exc}"[:600], now_ms=now_ms)
        verdicts = {k: (True, "jefe sin LLM: queda lo aprobado por riesgo") for k in pend}
    for k, (d, risk) in pend.items():
        ok_j, why_j = verdicts[k]
        risk = {**risk, "jefe": {"approve": ok_j, "reason": why_j}}
        if not ok_j:
            store.record(k, "vetada", decision=d.model_dump(), risk=risk, model=model, detail=why_j, now_ms=now_ms)
            out[k] = "vetada"
        else:
            out[k] = place(k, d, risk, store, history_db, model, sim_fn, now_ms)
    return out


def default_db() -> Path:
    return Path(os.environ.get("HEATSIGNAL_DATA_DIR", str(Path.home() / "heatsignal" / "data"))) / "desks.sqlite"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Corre las mesas de traders autonomos (dinero simulado)")
    ap.add_argument("--db", default=str(default_db()))
    ap.add_argument("--history", default=os.environ.get("HEATSIGNAL_HISTORY_DB",
                                                         str(Path.home() / "heatsignal/data/heatsignal_history.sqlite")))
    ap.add_argument("--desk", action="append")
    a = ap.parse_args(argv)
    res = run(DeskStore(a.db), a.history, desks=a.desk)
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
