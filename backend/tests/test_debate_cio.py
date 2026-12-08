"""Conclusion del CIO como tercera parte del debate (2026-12-08): run_view la guarda en el reporte, los endpoints la
completan desde cio_verdicts (ciclos viejos, veto del CRO) y la UI la muestra debajo de los dos estrategas."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from heatsignal.agents.cio import CioDecision
from heatsignal.evaluation import cio_verdicts as cv
from heatsignal.pipeline.analysis import cio_conclusion, run_view
from heatsignal.pipeline.cycle_log import CycleLog

RUN = "run-1792312920000"
NOW = 1_792_312_920_000
DEBATE = [{"side": "bull", "round": 1, "strength": 0.6, "text": "compras dominan"},
          {"side": "bear", "round": 1, "strength": 0.4, "text": "rango lateral"}]


def test_cio_conclusion_from_decision_and_from_db_row():
    d = CioDecision(symbol="BTC-USDT", postura="alcista", peso=0.7, decision="tomar", strategy_id="abc",
                    direction="LONG", razones=["r1"])
    c = cio_conclusion(d.model_dump())
    assert c["postura"] == "alcista" and c["decision"] == "tomar" and c["razones"] == ["r1"] and c["rejection"] is None
    row = {"postura": "empate", "peso": 0.5, "decision": "no_operar", "razones": ["x"], "cio_rejection": "fuera",
           "cro_veto": "evento macro", "outcome": "no_hypothesis", "evaluation": {"status": "ok", "hit": True}}
    c = cio_conclusion(row)
    assert c["rejection"] == "fuera" and c["cro_veto"] == "evento macro" and c["evaluation"]["hit"] is True


def test_run_view_keeps_cio_per_symbol():
    final = {"features_by_symbol": {"BTC-USDT": object(), "ETH-USDT": object()},
             "cio_decisions": [CioDecision(symbol="BTC-USDT", postura="bajista", peso=0.6, decision="no_operar",
                                           razones=["ventas"])]}
    v = run_view(final)
    assert v["symbols"]["BTC-USDT"]["cio"]["postura"] == "bajista"
    assert v["symbols"]["ETH-USDT"]["cio"] is None
    # desde un checkpoint las decisiones vuelven como dict
    final["cio_decisions"] = [{"symbol": "ETH-USDT", "postura": "empate", "peso": None, "decision": "no_operar"}]
    assert run_view(final)["symbols"]["ETH-USDT"]["cio"]["postura"] == "empate"


@pytest.fixture()
def ctx(tmp_path):
    from heatsignal.api import panel, panel_api
    from heatsignal.api.panel import PanelContext
    from heatsignal.ingestion.health import HealthRegistry

    for c in (panel_api._CACHE, panel._HISTORY_CACHE, panel._PER_SYMBOL_CACHE):
        c.clear()
    db = tmp_path / "e.sqlite"
    cl = CycleLog(db)
    # ciclo viejo: el reporte no trae "cio"; el veredicto esta en cio_verdicts
    cl.append(RUN, "ran", 0, "x", [{"symbol": "BTC-USDT", "outcome": "no_hypothesis", "reason": "sin candidato"}],
              {"symbols": {"BTC-USDT": {"debate": DEBATE}, "ETH-USDT": {"debate": DEBATE}}})
    cv.CioVerdictLog(db).append([{"run_id": RUN, "ts_ms": NOW, "symbol": "BTC-USDT", "postura": "alcista", "peso": 0.7,
                                  "decision": "tomar", "strategy_id": "abc", "direction": "LONG",
                                  "razones": ["r1", "r2"], "cro_veto": "evento macro CPI",
                                  "graph_version": "graph-v2-cio"}])
    return PanelContext(health=HealthRegistry(), cycle_log=cl, db_paths={"eval": db})


def _client(ctx):
    from heatsignal.api.panel import create_panel_app

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_panel_app(ctx)), base_url="http://panel")


async def test_latest_and_cycle_detail_attach_cio(ctx):
    async with _client(ctx) as c:
        d = (await c.get("/api/analysis/latest")).json()
        btc = d["symbols"]["BTC-USDT"]["analysis"]
        assert btc["cio"]["postura"] == "alcista" and btc["cio"]["cro_veto"] == "evento macro CPI"
        assert btc["debate"] == DEBATE
        assert "cio" not in d["symbols"]["ETH-USDT"]["analysis"]  # sin veredicto: la UI lo declara
        cyc = (await c.get(f"/api/cycles/{RUN}")).json()
        assert cyc["report"]["symbols"]["BTC-USDT"]["cio"]["razones"] == ["r1", "r2"]
        assert cyc["cio_verdicts"][0]["symbol"] == "BTC-USDT"


async def test_latest_without_eval_db(ctx, tmp_path):
    ctx.db_paths = {"eval": tmp_path / "no-existe.sqlite"}
    async with _client(ctx) as c:
        d = (await c.get("/api/analysis/latest")).json()
        assert "cio" not in d["symbols"]["BTC-USDT"]["analysis"]


@pytest.mark.skipif(shutil.which("node") is None, reason="sin node")
def test_analysis_view_shows_cio_as_third_part(tmp_path):
    from heatsignal.api.panel_api import with_cio

    c = cio_conclusion({"postura": "bajista", "peso": 0.65, "decision": "no_operar", "razones": ["<b>ventas</b> dominan"],
                        "cro_veto": "tope por sesion", "evaluation": {"status": "ok", "hit": False}})
    data = {"available": False, "last_ran": None, "symbols": {
        "BTC-USDT": {"run_id": RUN, "ts_ms": NOW, "decision": None, "analysis": with_cio({"debate": DEBATE}, c)},
        "ETH-USDT": {"run_id": RUN, "ts_ms": NOW, "decision": None, "analysis": {"debate": DEBATE}}}}
    f = tmp_path / "a.json"
    f.write_text(json.dumps(data))
    view = Path(__file__).resolve().parents[1] / "src/heatsignal/api/static/app/views/analisis.js"
    res = subprocess.run(["node", str(Path(__file__).parent / "js" / "render_mount.mjs"), str(view), str(f)],
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    text = json.loads(res.stdout)["text"]
    for want in ("Debate alcista / bajista y conclusión del CIO", "Conclusión del CIO", "ganó la postura bajista",
                 "peso 0,65", "no operar", "<b>ventas</b> dominan", "Veto del CRO (reglas fijas): tope por sesion",
                 "falló la postura", "Sin veredicto del CIO guardado"):
        assert want in text, want
