"""
Endpoints de las operaciones manuales del panel (paper/manual.py). Las acciones (POST) exigen el header
`X-HeatSignal-Action: 1` y JSON chico, como el resto (panel_api.action_body).

  GET  /api/manual          estado: bots (abiertas, cerradas, saldo), limites, uso del dia, ultimas acciones, precios
  POST /api/manual/check    revision de riesgo SIN mandar nada (paso "Revisar" del formulario)
  POST /api/manual/open     revisa y manda (201); 400 con {"detail", "check"} si la revision lo bloquea
  POST /api/manual/close    cierra a mercado una operacion MANUAL abierta
  GET  /api/manual/limits   limites vigentes, rangos y versiones anteriores
  POST /api/manual/limits   edita limites (version nueva; queda en el registro)
  GET  /api/actions         registro de acciones del panel (todas las secciones)
  POST /api/hunches/simulate  maquina del tiempo de una corazonada (no guarda nada)
  POST /api/hunches           guarda una corazonada (antes de saber el resultado) con su simulacion
  GET  /api/hunches           corazonadas (resuelve las vencidas) y cuanto aciertan
  POST /api/hunches/{id}/send la manda al bot manual o a la demo (revision de riesgo de siempre)
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

SYMBOL_RE = r"^[A-Z0-9]{2,12}-USDT$"


def norm_symbol(raw: str) -> str:
    """'BTCUSDT' / 'btc-usdt' / 'BTC/USDT' -> 'BTC-USDT' (HEATSIGNAL_SYMBOLS viene sin guion)."""
    s = str(raw).upper().replace("/", "").replace("-", "").split(":")[0]
    return f"{s[:-4]}-USDT" if s.endswith("USDT") else s


class OpenBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bot: Literal["manual", "demo"]
    symbol: str = Field(pattern=SYMBOL_RE)
    side: Literal["long", "short"]
    stake: float = Field(gt=0, le=1_000_000)
    leverage: int = Field(1, ge=1, le=9)
    stop_pct: float | None = Field(None, ge=0, le=100)
    take_pct: float | None = Field(None, ge=0, le=1000)
    note: str = Field("", max_length=300)


class CloseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bot: Literal["manual", "demo"]
    trade_id: int = Field(ge=1)
    note: str = Field("", max_length=300)


class HunchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(pattern=SYMBOL_RE)
    side: Literal["long", "short"]
    stop_pct: float = Field(gt=0, lt=50)
    take_pct: float = Field(gt=0, le=500)
    horizon_h: float = Field(gt=0, le=48)
    reason: str = Field("", max_length=500)


class HunchSendBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bot: Literal["manual", "demo"]
    stake: float = Field(gt=0, le=1_000_000)
    leverage: int = Field(1, ge=1, le=9)


class LimitsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    changes: dict[str, float | int | bool] = Field(min_length=1, max_length=20)
    note: str = Field("", max_length=300)


def register_manual(app: FastAPI, ctx: Any, json_safe: Any) -> None:
    from ..paper import manual as M
    from .panel_api import action_body

    lock = asyncio.Lock()
    cache: dict[str, tuple[float, Any]] = {}
    state: dict[str, Any] = {}

    def src() -> M.ManualSources:
        s = getattr(ctx, "manual", None)
        if s is None:
            raise HTTPException(status_code=503, detail="operaciones manuales no configuradas en este proceso")
        return s

    def log() -> M.ActionLog:
        s = src()
        if state.get("path") != s.log_path:
            state["log"], state["path"] = M.ActionLog(s.log_path), s.log_path
        return state["log"]

    def bot(key: str) -> M.BotSpec:
        b = src().bots.get(key)
        if b is None:
            raise HTTPException(status_code=503, detail=f"destino {key!r} no configurado")
        return b

    def client(b: M.BotSpec) -> Any:
        try:
            return M.client_for(b, call=src().call)
        except M.ManualError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None

    def symbols() -> list[str]:
        return [norm_symbol(x) for x in ctx.config.get("symbols", [])]

    def prices() -> dict[str, Any]:
        """Ultimo cierre de 1m de Binance por par (base historica), para mostrar niveles de stop y toma."""
        from ..history.store import open_readonly

        path = getattr(ctx, "db_paths", {}).get("history")
        out: dict[str, Any] = {}
        if not path or not path.exists():
            return out
        conn = open_readonly(path)
        try:
            for s in symbols():
                r = conn.execute("SELECT minute_ms, close FROM bars_1m WHERE exchange='binance' AND symbol=? "
                                 "ORDER BY minute_ms DESC LIMIT 1", (s,)).fetchone()
                if r:
                    out[s] = {"minute_ms": r[0], "close": r[1]}
        except Exception:  # noqa: BLE001 - sin precio el formulario igual funciona (se declara)
            return out
        finally:
            conn.close()
        return out

    def state_work() -> dict[str, Any]:
        lg = log()
        bots = []
        for b in src().bots.values():
            try:
                c = M.client_for(b, call=src().call)
            except M.ManualError as exc:
                bots.append({**M.bot_state(b, None), "error": exc.detail})
                continue
            bots.append(M.bot_state(b, c))
        lim = lg.limits()
        now = int(time.time() * 1000)
        opens = lg.opens_since(M.utc_day_start(now))
        return {
            "ts_ms": now, "bots": bots, "limits": lim, "labels": M.LIMIT_LABELS,
            "day": {"trades": len(opens), "loss_used_usd": sum(float(o.get("max_loss_usd") or 0) for o in opens),
                    "day_start_ms": M.utc_day_start(now)},
            "actions": lg.recent(30, M.SECTION), "prices": prices(),
            "symbols": symbols(), "fee_roundtrip": M.FEE_ROUNDTRIP,
            "nota": "Nada de esto es plata real: el bot manual es paper (dry-run) y la demo de Bybit usa fondos "
                    "ficticios. Las operaciones manuales quedan fuera de las estadisticas de las estrategias.",
        }

    @app.get("/api/manual")
    async def manual_state() -> Any:
        hit = cache.get("state")
        if hit and time.time() - hit[0] < 5.0:
            return hit[1]
        out = json_safe(await asyncio.to_thread(state_work))
        cache["state"] = (time.time(), out)
        return out

    def req_of(body: OpenBody) -> dict[str, Any]:
        return body.model_dump()

    @app.post("/api/manual/check")
    async def manual_check(request: Request) -> Any:
        body = await action_body(request, OpenBody)
        b = bot(body.bot)

        def work() -> dict[str, Any]:
            from ..paper.ft_bridge import ApiDown

            c = client(b)
            lg = log()
            try:
                open_trades, wl = c.open_trades(), c.whitelist()
            except ApiDown as exc:
                raise HTTPException(status_code=503, detail=f"la API del bot no respondio: {exc}") from None
            return M.check_open(req_of(body), b, lg.limits()["limits"],
                                today_opens=lg.opens_since(M.utc_day_start(int(time.time() * 1000))),
                                open_trades=open_trades, whitelist=wl)

        return json_safe(await asyncio.to_thread(work))

    @app.post("/api/manual/open", status_code=201)
    async def manual_open(request: Request) -> Any:
        body = await action_body(request, OpenBody)
        b = bot(body.bot)
        async with lock:
            try:
                out = await asyncio.to_thread(lambda: M.open_trade(log(), b, client(b), req_of(body)))
            except M.ManualError as exc:
                raise HTTPException(status_code=exc.status, detail=exc.detail) from None
            finally:
                cache.pop("state", None)
        if out["status"] != "ok":
            return JSONResponse(status_code=400, content=json_safe(
                {"detail": "la revision de riesgo no la deja pasar: " + "; ".join(out["check"]["blocks"]),
                 "check": out["check"]}))
        return json_safe(out)

    @app.post("/api/manual/close")
    async def manual_close(request: Request) -> Any:
        body = await action_body(request, CloseBody)
        b = bot(body.bot)
        async with lock:
            try:
                out = await asyncio.to_thread(lambda: M.close_trade(log(), b, client(b), body.trade_id, body.note))
            except M.ManualError as exc:
                raise HTTPException(status_code=exc.status, detail=exc.detail) from None
            finally:
                cache.pop("state", None)
        return json_safe(out)

    @app.get("/api/manual/limits")
    async def manual_limits() -> Any:
        def work() -> dict[str, Any]:
            lg = log()
            return {**lg.limits(), "labels": M.LIMIT_LABELS, "defaults": M.DEFAULT_LIMITS,
                    "bounds": {k: {"type": t.__name__, "min": lo, "max": hi} for k, (t, lo, hi) in M.LIMIT_BOUNDS.items()},
                    "history": lg.limits_history()}

        return json_safe(await asyncio.to_thread(work))

    @app.post("/api/manual/limits")
    async def manual_limits_edit(request: Request) -> Any:
        body = await action_body(request, LimitsBody)
        async with lock:
            try:
                out = await asyncio.to_thread(lambda: log().set_limits(dict(body.changes), body.note))
            except M.ManualError as exc:
                raise HTTPException(status_code=exc.status, detail=exc.detail) from None
            finally:
                cache.pop("state", None)
        return json_safe(out)

    @app.get("/api/actions")
    async def actions(limit: int = Query(100, ge=1, le=500), section: str | None = Query(None, max_length=40)) -> Any:
        return json_safe({"items": await asyncio.to_thread(lambda: log().recent(limit, section))})

    # ---- corazonadas (paper/hunches.py) ----------------------------------------------------------------------

    def hunches() -> Any:
        from ..paper.hunches import HunchStore

        s = src()
        if state.get("hpath") != s.log_path:
            state["hunches"], state["hpath"] = HunchStore(s.log_path), s.log_path
        return state["hunches"]

    def simulate(body: HunchBody) -> dict[str, Any]:
        import json as _json
        import subprocess
        import sys

        hist = getattr(ctx, "db_paths", {}).get("history")
        if not hist:
            raise HTTPException(status_code=503, detail="maquina del tiempo apagada (sin base historica)")
        params = {k: getattr(body, k) for k in ("symbol", "side", "stop_pct", "take_pct", "horizon_h")}
        cmd = ["nice", "-n", "10", sys.executable, "-m", "heatsignal.paper.hunches", "sim", str(hist), _json.dumps(params)]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=503, detail="la maquina del tiempo tardo mas de 120 s") from None
        if res.returncode != 0:
            tail = (res.stderr or "").strip().splitlines()[-1:] or ["sin detalle"]
            raise HTTPException(status_code=503, detail=f"fallo la maquina del tiempo ({tail[0][:200]})")
        out = _json.loads(res.stdout)
        if out.get("status") == "error":
            raise HTTPException(status_code=400, detail=out.get("reason") or "parametros invalidos")
        return out

    @app.post("/api/hunches/simulate")
    async def hunch_simulate(request: Request) -> Any:
        body = await action_body(request, HunchBody)
        return json_safe(await asyncio.to_thread(simulate, body))

    @app.post("/api/hunches", status_code=201)
    async def hunch_add(request: Request) -> Any:
        body = await action_body(request, HunchBody)

        def work() -> dict[str, Any]:
            sim = simulate(body)
            if sim.get("status") != "ok":
                raise HTTPException(status_code=503, detail=sim.get("reason") or "sin simulacion")
            hid = hunches().add(sim, body.reason)
            log().record("corazonada", "ok", target=f"{body.symbol} {hid}", section="corazonadas",
                         params={**body.model_dump(), "entry": sim["entry"]}, result={"id": hid, "verdict": sim["verdict"]})
            return {"id": hid, "hunch": hunches().get(hid)}

        async with lock:
            return json_safe(await asyncio.to_thread(work))

    @app.get("/api/hunches")
    async def hunch_list(limit: int = Query(100, ge=1, le=500)) -> Any:
        from ..paper.hunches import stats

        def work() -> dict[str, Any]:
            hs = hunches()
            gaps = []
            try:
                hs.resolve_due(getattr(ctx, "db_paths", {}).get("history"))
            except Exception as exc:  # noqa: BLE001 - se declara: la lista se muestra igual
                gaps.append(f"no se pudieron resolver las vencidas: {type(exc).__name__}")
            items = hs.list(limit)
            return {"items": items, "stats": stats(hs.list(100_000)), "data_gaps": gaps}

        return json_safe(await asyncio.to_thread(work))

    @app.post("/api/hunches/{hunch_id}/send", status_code=201)
    async def hunch_send(hunch_id: str, request: Request) -> Any:
        body = await action_body(request, HunchSendBody)
        b = bot(body.bot)

        def work() -> Any:
            h = hunches().get(hunch_id)
            if h is None:
                raise HTTPException(status_code=404, detail=f"corazonada {hunch_id} no existe")
            if h["outcome"] is not None or h["due_ms"] <= time.time() * 1000:
                raise HTTPException(status_code=400, detail="la corazonada ya vencio: no se manda")
            req = {"symbol": h["symbol"], "side": h["side"], "stake": body.stake, "leverage": body.leverage,
                   "stop_pct": h["stop_pct"], "take_pct": h["take_pct"], "note": f"corazonada {hunch_id}"}
            try:
                out = M.open_trade(log(), b, client(b), req)
            except M.ManualError as exc:
                raise HTTPException(status_code=exc.status, detail=exc.detail) from None
            if out["status"] == "ok":
                hunches().link_trade(hunch_id, b.key, out["trade"]["trade_id"])
            return out

        async with lock:
            out = await asyncio.to_thread(work)
            cache.pop("state", None)
        if out["status"] != "ok":
            return JSONResponse(status_code=400, content=json_safe(
                {"detail": "la revision de riesgo no la deja pasar: " + "; ".join(out["check"]["blocks"]),
                 "check": out["check"]}))
        return json_safe(out)
