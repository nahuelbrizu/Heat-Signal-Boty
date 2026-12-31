"""
Registro de actividad (Resumen, etapa 2, 2026-12-08): todo lo que corre en HeatSignal, con que es.

  GET /api/activity              servicios y timers `heatsignal-*` (systemd de usuario): que es, estado, ultima
                                 corrida, duracion, resultado, reinicios, proxima; y una linea de tiempo con las
                                 corridas, los ciclos del grafo y las acciones del panel (operaciones, corazonadas,
                                 limites). Cache 30 s.
  GET /api/activity/logs/{unit}  ultimas lineas del journal de una unidad heatsignal-* (para ver que hizo)

Sin fallos silenciosos: si systemctl/journalctl no responden, la parte sale con `error` y el resto se muestra.
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import time
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, HTTPException, Path as PathParam, Query

UNIT_RE = re.compile(r"^heatsignal-[a-z0-9-]+\.(service|timer)$")
PROPS = ("Id", "Description", "Type", "ActiveState", "SubState", "Result", "ExecMainStartTimestamp",
         "ExecMainExitTimestamp", "ExecMainStatus", "NRestarts", "MemoryCurrent")

# que hace cada pieza, en palabras (la Description de la unidad queda como detalle)
WHAT: dict[str, str] = {
    "ingestion": "Ingesta 24/7 de los 4 exchanges, el grafo de análisis y este panel",
    "freqtrade": "Freqtrade paper de donchian-ensemble-v1 (Binance, dinero simulado)",
    "freqtrade-bybitdemo": "La misma estrategia en la demo de Bybit (fondos ficticios)",
    "freqtrade-bybit30m": "La regla del canal en velas de 30m, horizonte 3,3 dias (dry-run sobre Bybit)",
    "freqtrade-bybit1h": "La regla del canal en velas de 1h, horizonte 6,7 dias (dry-run sobre Bybit)",
    "freqtrade-hyp": "Freqtrade paper de las hipótesis de 1h del grafo",
    "freqtrade-manual": "Freqtrade paper de tus operaciones manuales",
    "desks": "Mesa de traders autónomos: agentes LLM que operan en paper, con agente de riesgo",
    "eval": "Resuelve las hipótesis vencidas contra el precio real",
    "alerts": "Alertas de oportunidad de las estrategias",
    "archive": "Archiva lo viejo en Drive (almacenamiento por niveles)",
    "backup": "Copia de seguridad de las bases",
    "ft-bridge": "Manda las hipótesis de 1h al Freqtrade de hipótesis",
    "history": "Baja velas e historia de Binance a la base",
    "lab-worker": "Corre los pedidos al laboratorio (backtests)",
    "macro": "Datos macro: FRED, Polymarket y calendario",
    "paper-compare": "Compara el paper con el backtest del laboratorio",
    "paperbot": "Bot paper propio con las estrategias del laboratorio",
    "research": "Investigación semanal",
    "weekly": "Revisión semanal",
    "watchdog": "Perro guardián: reinicia la ingesta si se cuelga (sin velas > 10 min o panel mudo, 2 chequeos)",
}

Runner = Callable[[list[str]], str]


def _run(cmd: list[str]) -> str:
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)
    if res.returncode != 0 and not res.stdout:
        raise RuntimeError((res.stderr or f"{cmd[0]} salio con {res.returncode}").strip()[:200])
    return res.stdout


def _ts(v: str | None) -> int | None:
    """'@1796701529' -> ms; '' / 'n/a' -> None."""
    if not v or not v.startswith("@"):
        return None
    try:
        return int(float(v[1:]) * 1000)
    except ValueError:
        return None


def parse_show(text: str) -> list[dict[str, str]]:
    """Salida de `systemctl show` de varias unidades (bloques separados por linea en blanco)."""
    out, cur = [], {}
    for line in text.splitlines():
        if not line.strip():
            if cur:
                out.append(cur)
                cur = {}
            continue
        k, _, v = line.partition("=")
        cur[k] = v
    if cur:
        out.append(cur)
    return out


def units(run: Runner = _run) -> list[dict[str, Any]]:
    names = [ln.split()[0] for ln in run(["systemctl", "--user", "list-units", "heatsignal-*", "--all", "--plain",
                                          "--no-legend"]).splitlines() if ln.strip()]
    names = [n for n in names if UNIT_RE.match(n)]
    if not names:
        return []
    shown = {d.get("Id"): d for d in parse_show(run(["systemctl", "--user", "show", *names, "--timestamp=unix",
                                                     "-p", ",".join(PROPS)]))}
    timers: dict[str, dict[str, Any]] = {}
    try:
        for t in json.loads(run(["systemctl", "--user", "list-timers", "heatsignal-*", "--all", "--output=json"]) or "[]"):
            timers[t.get("activates")] = {"timer": t.get("unit"), "next_ms": (t.get("next") or 0) // 1000 or None,
                                          "last_ms": (t.get("last") or 0) // 1000 or None}
    except (ValueError, RuntimeError):
        pass
    out = []
    for n in names:
        if not n.endswith(".service"):
            continue
        d = shown.get(n, {})
        stem = n[len("heatsignal-"):-len(".service")]
        start, end = _ts(d.get("ExecMainStartTimestamp")), _ts(d.get("ExecMainExitTimestamp"))
        oneshot = d.get("Type") == "oneshot"
        mem = d.get("MemoryCurrent", "")
        t = timers.get(n, {})
        status = d.get("ExecMainStatus")
        out.append({
            "unit": n, "name": stem, "what": WHAT.get(stem, d.get("Description") or stem),
            "description": d.get("Description"), "kind": "programado" if t else "permanente",
            "type": d.get("Type"), "state": d.get("ActiveState"), "substate": d.get("SubState"),
            "result": d.get("Result"), "exit_status": int(status) if status and status.isdigit() else None,
            "restarts": int(d["NRestarts"]) if d.get("NRestarts", "").isdigit() else None,
            "last_start_ms": start, "last_end_ms": end if oneshot or d.get("ActiveState") != "active" else None,
            "duration_s": (end - start) / 1000 if start and end and end >= start else None,
            "memory_bytes": int(mem) if mem.isdigit() else None,
            "timer": t.get("timer"), "next_ms": t.get("next_ms"), "last_trigger_ms": t.get("last_ms"),
            "ok": d.get("Result") == "success" and d.get("ActiveState") != "failed",
        })
    out.sort(key=lambda u: (u["kind"] != "permanente", u["name"]))
    return out


def timeline(us: list[dict[str, Any]], cycles: list[dict[str, Any]], actions: list[dict[str, Any]],
             limit: int = 80) -> list[dict[str, Any]]:
    ev = []
    for u in us:
        if u["last_start_ms"]:
            ev.append({"ts_ms": u["last_start_ms"], "kind": "corrida", "what": u["what"], "who": u["name"],
                       "status": "ok" if u["ok"] else "error",
                       "detail": ("terminó en " + f"{u['duration_s']:.0f} s" if u["duration_s"] is not None else
                                  "sigue corriendo" if u["state"] == "active" else u["result"] or "")})
    for c in cycles:
        ev.append({"ts_ms": c.get("ts_ms"), "kind": "ciclo del grafo", "what": "Análisis del grafo",
                   "who": c.get("run_id"), "status": "ok" if c.get("status") == "ran" else c.get("status"),
                   "detail": f"{c.get('n_hypotheses') or 0} hipótesis · {(c.get('detail') or '')[:160]}"})
    for a in actions:
        ev.append({"ts_ms": a.get("ts_ms"), "kind": "acción del panel", "what": f"{a.get('section')}: {a.get('action')}",
                   "who": a.get("target"), "status": a.get("status"), "detail": (a.get("detail") or "")[:200]})
    ev = [e for e in ev if e["ts_ms"]]
    ev.sort(key=lambda e: e["ts_ms"], reverse=True)
    return ev[:limit]


def register_activity(app: FastAPI, ctx: Any, json_safe: Any, run: Runner = _run) -> None:
    cache: dict[str, tuple[float, Any]] = {}

    def work(cycles: list[dict[str, Any]], errors: list[str]) -> dict[str, Any]:
        try:
            us = units(run)
        except Exception as exc:  # noqa: BLE001 - se declara
            us = []
            errors.append(f"systemd: {exc}"[:200])
        actions: list[dict[str, Any]] = []
        man = getattr(ctx, "manual", None)
        if man is not None:
            try:
                from ..paper.manual import ActionLog

                actions = ActionLog(man.log_path).recent(30)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"acciones: {type(exc).__name__}")
        failed = [u["name"] for u in us if not u["ok"]]
        return {"ts_ms": int(time.time() * 1000), "units": us, "events": timeline(us, cycles, actions),
                "summary": {"units": len(us), "running": sum(1 for u in us if u["state"] == "active"),
                            "failed": failed},
                "errors": errors}

    @app.get("/api/activity")
    async def activity() -> Any:
        hit = cache.get("a")
        if hit and time.time() - hit[0] < 30:
            return hit[1]
        # el historial de ciclos es SQLite del hilo del loop (como /api/cycles): se lee aca, no en el hilo de trabajo
        cycles: list[dict[str, Any]] = []
        errors: list[str] = []
        if getattr(ctx, "cycle_log", None) is not None:
            try:
                cycles = ctx.cycle_log.page(limit=20)[1]
            except Exception as exc:  # noqa: BLE001 - se declara
                errors.append(f"ciclos: {type(exc).__name__}")
        out = json_safe(await asyncio.to_thread(work, cycles, errors))
        cache["a"] = (time.time(), out)
        return out

    @app.get("/api/activity/logs/{unit}")
    async def activity_logs(unit: str = PathParam(..., max_length=80), lines: int = Query(40, ge=5, le=200)) -> Any:
        if not UNIT_RE.match(unit):
            raise HTTPException(status_code=400, detail="unidad invalida (solo heatsignal-*.service|timer)")

        def logs() -> list[str]:
            try:
                txt = run(["journalctl", "--user", "-u", unit, "-n", str(lines), "--no-pager", "-o", "short-iso"])
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=503, detail=f"journal no disponible: {exc}"[:200]) from None
            return [ln[:400] for ln in txt.splitlines()]

        return {"unit": unit, "lines": await asyncio.to_thread(logs)}
