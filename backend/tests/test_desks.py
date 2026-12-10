"""Mesa de traders autonomos (desks/job.py). Sin red ni LLM: agente falso, simulacion falsa."""

from __future__ import annotations

import sqlite3

import pytest

from heatsignal.desks import job as J
from heatsignal.history.store import HistoryStore

MIN = 60_000
NOW = 1_796_688_000_000 + 10 * 3_600_000


def _hist(tmp_path, minutes=600):
    db = tmp_path / "history.sqlite"
    st = HistoryStore(db)
    t0 = NOW - NOW % MIN
    with st._conn:  # noqa: SLF001 - fixture
        st._conn.executemany(  # noqa: SLF001
            "INSERT INTO bars_1m (exchange, symbol, minute_ms, open, high, low, close, buy_usd, sell_usd, liq_long_usd, "
            "funding_8h, oi_usd) VALUES (?, 'BTC-USDT', ?, ?, ?, ?, ?, 3, 1, 10, 0.0001, ?)",
            [(ex, t0 - (minutes - i) * MIN, 100 + i * 0.01, 100.2 + i * 0.01, 99.8 + i * 0.01, 100 + i * 0.01, 1e6 + i)
             for ex in ("binance", "bybit") for i in range(minutes)])
    st.close()
    return db


def _sim(_db, p, now_ms):
    return {"status": "ok", "model_id": "fake", "symbol": p["symbol"], "side": p["side"], "entry": 105.99,
            "entry_ms": now_ms - now_ms % MIN - MIN, "stop_pct": p["stop_pct"], "take_pct": p["take_pct"],
            "horizon_h": p["horizon_h"], "sim": {"green": 0.5}, "verdict": ["x"]}


class Agent:
    def __init__(self, *decisions):
        self.d, self.calls = list(decisions), []

    def invoke(self, msgs):
        self.calls.append(msgs)
        return self.d.pop(0)


def _trade(**kw):
    base = dict(action="operar", symbol="BTC-USDT", side="long", stop_pct=1.0, take_pct=2.0, horizon_h=4,
                thesis="rompe el rango con flujo comprador", invalidation="vuelve al rango")
    return J.DeskDecision(**{**base, **kw})


def _run(store, hist, agent, desks=("tendencia-v1",), now=NOW, jefe=None):
    return J.run(store, hist, agent_factory=lambda: (agent, "fake-model"), budget=lambda: (True, None), sim_fn=_sim,
                 now_ms=now, desks=list(desks), jefe_factory=lambda: (jefe or Jefe(), "fake-jefe"))


class Jefe:
    def __init__(self, veto=()):
        self.veto, self.calls = set(veto), []

    def invoke(self, msgs):
        import json as _j

        self.calls.append(msgs)
        props = _j.loads(msgs[1][1].split("Propuestas de esta ronda:\n")[1].split("\n\nCartera")[0])
        return J.JefeReview(reviews=[J.JefeItem(desk=p["desk"], approve=p["desk"] not in self.veto, reason="choca")
                                     for p in props], memo="cartera larga BTC")


def test_snapshot_reads_price_flow_and_derivatives(tmp_path):
    s = J.snapshot(_hist(tmp_path), NOW)
    b = s["symbols"]["BTC-USDT"]
    assert b["chg_1h_pct"] > 0 and b["taker_buy_share_1h"] == pytest.approx(0.75)
    assert b["funding_8h_pct"] == pytest.approx(0.01) and b["liq_long_usd_1h"] > 0 and b["oi_chg_4h_pct"] > 0
    assert any("ETH-USDT" in g for g in s["gaps"])  # sin datos se declara, no se inventa


def test_trade_is_recorded_before_outcome_and_pass_is_recorded(tmp_path):
    hist, store = _hist(tmp_path), J.DeskStore(tmp_path / "desks.sqlite")
    agent = Agent(_trade(), J.DeskDecision(action="pasar", thesis="nada claro"))
    assert _run(store, hist, agent, desks=("tendencia-v1", "flujo-v1")) == {"tendencia-v1": "operó", "flujo-v1": "pasó"}
    runs = {r["desk"]: r for r in store.runs()}
    assert runs["tendencia-v1"]["hunch_id"] and runs["flujo-v1"]["status"] == "pasó"
    by = store.trades_by_desk()
    assert len(by["tendencia-v1"]) == 1 and by["tendencia-v1"][0]["reason"].startswith("[Tendencia]")
    sys_msg = agent.calls[0][0][1]
    assert "dinero simulado" in sys_msg and "Tendencia" in sys_msg


def test_risk_blocks_bad_params_and_duplicates(tmp_path):
    hist, store = _hist(tmp_path), J.DeskStore(tmp_path / "desks.sqlite")
    agent = Agent(_trade(stop_pct=9, horizon_h=100), _trade(), _trade())
    assert _run(store, hist, agent)["tendencia-v1"] == "bloqueada"
    blocks = store.runs()[0]["risk"]["blocks"]
    assert any("stop" in b for b in blocks) and any("horizonte" in b for b in blocks)
    assert _run(store, hist, agent)["tendencia-v1"] == "operó"
    assert _run(store, hist, agent)["tendencia-v1"] == "bloqueada"
    assert "ya tiene BTC-USDT abierta" in " ".join(store.runs()[0]["risk"]["blocks"])


def test_no_budget_and_llm_errors_are_declared(tmp_path):
    hist, store = _hist(tmp_path), J.DeskStore(tmp_path / "desks.sqlite")
    out = J.run(store, hist, agent_factory=lambda: (_ for _ in ()).throw(AssertionError("no se llama")),
                budget=lambda: (False, "tope"), now_ms=NOW, desks=["tendencia-v1"])
    assert out == {"tendencia-v1": "sin_llm"} and store.runs()[0]["detail"] == "tope"

    class Boom:
        def invoke(self, _m):
            raise RuntimeError("caido")

    assert _run(store, hist, Boom())["tendencia-v1"] == "error"
    assert "caido" in store.runs()[0]["detail"]


def test_desk_runs_are_append_only(tmp_path):
    store = J.DeskStore(tmp_path / "desks.sqlite")
    store.record("tendencia-v1", "pasó")
    with sqlite3.connect(tmp_path / "desks.sqlite") as c, pytest.raises(sqlite3.DatabaseError):
        c.execute("DELETE FROM desk_runs")


def test_desk_subcap(monkeypatch):
    from heatsignal.agents import spend

    class B:
        allowed, reason, by_source = True, None, {"graph": 2.0, "desk": 1.2}

    monkeypatch.setattr(spend, "budget_state", lambda now=None: B)
    monkeypatch.setenv("HEATSIGNAL_DESK_WEEKLY_USD", "1")
    ok, why = J.desk_budget()
    assert not ok and "subtope" in why


def test_api_and_view_render(tmp_path, monkeypatch):
    import json
    import subprocess
    from pathlib import Path
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from heatsignal.api.desks_api import register_desks

    monkeypatch.setenv("HEATSIGNAL_DATA_DIR", str(tmp_path))
    hist = _hist(tmp_path)
    store = J.DeskStore(J.default_db())
    _run(store, hist, Agent(_trade(thesis="<b>rompe</b> el rango"), J.DeskDecision(action="pasar", thesis="nada")),
         desks=("tendencia-v1", "flujo-v1"))
    app = FastAPI()
    from heatsignal.paper.hunches import HunchStore

    HunchStore(tmp_path / "actions.sqlite")
    register_desks(app, SimpleNamespace(db_paths={"history": hist}, manual=SimpleNamespace(log_path=tmp_path / "actions.sqlite")),
                   lambda x: x)
    d = TestClient(app).get("/api/desks").json()
    assert d["status"] == "ok" and len(d["desks"]) == len(J.DESKS) + 1 and d["desks"][-1]["human"]
    tend = next(m for m in d["desks"] if m["id"] == "tendencia-v1")
    assert tend["stats"]["total"] == 1 and tend["counts"]["operó"] == 1
    f = tmp_path / "d.json"
    f.write_text(json.dumps(d))
    view = Path(__file__).resolve().parents[1] / "src/heatsignal/api/static/app/views/mesa.js"
    res = subprocess.run(["node", str(Path(__file__).parent / "js" / "render_mount.mjs"), str(view), str(f)],
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    text = json.loads(res.stdout)["text"]
    for want in ("Mesa de traders", "Discrecional (vos)", "Ranking de mesas", "Tendencia", "Flujo", "<b>rompe</b> el rango", "pasó",
                 "Agente de riesgo", "Jefe de mesa", "dinero simulado"):
        assert want in text, want


def test_jefe_vetoes_and_failure_is_declared(tmp_path):
    hist, store = _hist(tmp_path), J.DeskStore(tmp_path / "desks.sqlite")
    jefe = Jefe(veto={"reversion-v1"})
    out = _run(store, hist, Agent(_trade(), _trade(side="short")), desks=("tendencia-v1", "reversion-v1"), jefe=jefe)
    assert out == {"tendencia-v1": "operó", "reversion-v1": "vetada"} and len(jefe.calls) == 1
    runs = {r["desk"]: r for r in store.runs()}
    assert runs["jefe-v1"]["status"] == "revisó" and runs["jefe-v1"]["detail"] == "cartera larga BTC"
    assert runs["reversion-v1"]["risk"]["jefe"]["reason"] == "choca"

    class Boom:
        def invoke(self, _m):
            raise RuntimeError("jefe caido")

    out = _run(store, hist, Agent(_trade()), desks=("flujo-v1",), jefe=Boom())
    assert out == {"flujo-v1": "operó"}
    assert any(r["desk"] == "jefe-v1" and r["status"] == "error" and "jefe caido" in r["detail"] for r in store.runs())


def test_jefe_not_called_when_nobody_proposes(tmp_path):
    hist, store = _hist(tmp_path), J.DeskStore(tmp_path / "desks.sqlite")
    jefe = Jefe()
    _run(store, hist, Agent(J.DeskDecision(action="pasar", thesis="nada")), jefe=jefe)
    assert jefe.calls == []
