"""Corazonadas + maquina del tiempo (paper/hunches.py, /api/hunches*, views/corazonadas.js). Sin red."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

import httpx
import pytest

from heatsignal.history.store import HistoryStore
from heatsignal.paper import hunches as HM
from heatsignal.paper import manual as M

DAY = HM.DAY_MS
MIN = HM.MIN_MS
NOW = 1_796_688_000_000 + 10 * 3_600_000  # 2026-12-08 10:00 UTC
SRC = Path(__file__).resolve().parents[1] / "src"


def _minutes(start, n, price=lambda i: 100.0, spread=0.1):
    return [(start + i * MIN, price(i), price(i) + spread, price(i) - spread, price(i)) for i in range(n)]


def test_bars_5m_needs_four_minutes():
    rows = _minutes(0, 10)
    rows = [r for r in rows if r[0] not in (MIN, 2 * MIN)]  # la primera vela queda con 3 minutos
    bars = HM.bars_5m(rows)
    assert [b[0] for b in bars] == [5 * MIN] and bars[0][2] == pytest.approx(100.1)


def _flat_pool(up=1.0):
    # todas las horas: una vela que sube `up` por mil y toca +-0,2 %
    return [[(1.0, 1.002, 0.998, 1 + up / 1000)] for _ in range(HM.BUCKETS)]


def test_simulate_is_deterministic_and_counts_add_up():
    pool = [[(1.0, 1.0 + k / 1000, 1.0 - k / 1000, 1.0 + (k - 2) / 2000) for k in range(5)] for _ in range(HM.BUCKETS)]
    a = HM.simulate(pool, entry=100, side="long", stop=0.01, take=0.02, start_bucket=0, n_bars=48, replays=500)
    b = HM.simulate(pool, entry=100, side="long", stop=0.01, take=0.02, start_bucket=0, n_bars=48, replays=500)
    assert a == b and a["seed"] == HM.SEED
    assert a["toma"] + a["stop"] + a["ninguno"] == pytest.approx(1.0)
    assert a["final_p5"] <= a["final_p50"] <= a["final_p95"]


def test_stop_counts_first_when_one_bar_touches_both():
    pool = [[(1.0, 1.05, 0.95, 1.0)] for _ in range(HM.BUCKETS)]
    s = HM.simulate(pool, entry=100, side="long", stop=0.01, take=0.01, start_bucket=5, n_bars=3, replays=50)
    assert s["stop"] == 1.0 and s["avg_r"] == -1.0
    s = HM.simulate(pool, entry=100, side="short", stop=0.01, take=0.01, start_bucket=5, n_bars=3, replays=50)
    assert s["stop"] == 1.0


def test_trend_up_hits_take_for_long_and_stop_for_short():
    long = HM.simulate(_flat_pool(3), entry=100, side="long", stop=0.01, take=0.01, start_bucket=0, n_bars=12, replays=20)
    short = HM.simulate(_flat_pool(3), entry=100, side="short", stop=0.01, take=0.01, start_bucket=0, n_bars=12, replays=20)
    assert long["toma"] == 1.0 and short["stop"] == 1.0


def test_history_runs_the_rule_on_real_days():
    bars = [(i * HM.BAR_MS, 100.0, 100.0 * 1.003, 100.0, 100.0) for i in range(3 * HM.BUCKETS)]
    h = HM.history(bars, side="long", stop=0.01, take=0.002, start_bucket=0, n_bars=2)
    assert h["n"] == 3 and h["toma"] == 3


@pytest.mark.parametrize("toma,stop,R,text", [
    (0.30, 0.30, 1, "Casi una moneda al aire"),
    (0.20, 0.40, 2, "Cerca del punto de equilibrio"),  # 33 % de lo que toca: es el empate con R 2
    (0.40, 0.30, 1, "Se inclina hacia la toma"),
    (0.10, 0.60, 1, "Fuertemente hacia el stop"),
])
def test_verdict_weighs_reward_risk(toma, stop, R, text):
    v = HM.verdict({"toma": toma, "stop": stop, "ninguno": 1 - toma - stop, "avg_r": 0.0}, 0.01, 0.01 * R)
    assert v[0].startswith(text), v


def test_verdict_notes_neither_and_contradicting_r():
    v = HM.verdict({"toma": 0.05, "stop": 0.25, "ninguno": 0.7, "avg_r": 0.2}, 0.01, 0.01)
    assert any("no toco ninguno" in x for x in v) and any("va en contra" in x for x in v)
    assert "decide el precio" in HM.verdict({"toma": 0, "stop": 0, "ninguno": 1, "avg_r": 0}, 0.01, 0.01)[0]


def test_resolve_with_real_minutes():
    h = {"side": "long", "entry": 100.0, "entry_ms": 0, "stop_pct": 1.0, "take_pct": 2.0, "due_ms": 10 * MIN}
    up = [(i * MIN, 100 + i * 0.5, 100 + i * 0.5 + 0.1, 100 + i * 0.5 - 0.1, 100 + i * 0.5) for i in range(1, 10)]
    assert HM.resolve(up, h)["outcome"] == "toma" and HM.resolve(up, h)["r"] == 2.0
    down = [(i * MIN, 100 - i * 0.3, 100 - i * 0.3, 100 - i * 0.3 - 0.1, 100 - i * 0.3) for i in range(1, 10)]
    assert HM.resolve(down, h)["outcome"] == "stop"
    flat = [(i * MIN, 100.5, 100.6, 100.4, 100.5) for i in range(1, 10)]
    r = HM.resolve(flat, h)
    assert r["outcome"] == "vencida" and r["r"] == pytest.approx(0.5)
    assert HM.resolve([], h)["outcome"] == "sin_datos"
    assert "sin precio" in HM.resolve(flat[:3], h)["data_gaps"][0]


def _history_db(tmp_path, *, days=25, symbol="BTC-USDT", now=NOW):
    db = tmp_path / "history.sqlite"
    store = HistoryStore(db)
    day0 = now - now % DAY
    start = day0 - days * DAY
    # una vela de 1m cada 5 minutos alcanza? no: bars_5m pide >= 4 minutos -> minutos completos, precio ondulante
    rows = [(start + i * MIN, 100 + (i % 37) * 0.01) for i in range(days * 1440)]
    with store._conn:  # noqa: SLF001 - fixture
        store._conn.executemany(  # noqa: SLF001
            "INSERT INTO klines (exchange, symbol, interval, open_time_ms, open, high, low, close, volume, quote_volume, "
            "n_trades, taker_buy_quote) VALUES ('binance', ?, '1m', ?, ?, ?, ?, ?, 1, 1, 1, 1)", [(symbol, t, p, p + 0.05, p - 0.05, p) for t, p in rows])
        store._conn.executemany(  # noqa: SLF001
            "INSERT INTO bars_1m (exchange, symbol, minute_ms, open, high, low, close, buy_usd, sell_usd) "
            "VALUES ('binance', ?, ?, ?, ?, ?, ?, 1, 1)",
            [(symbol, now - now % MIN - (600 - i) * MIN, 100.0, 100.1, 99.9, 100.0) for i in range(600)])
    store.close()
    return db


def test_run_sim_with_klines_pool_and_live_entry(tmp_path):
    db = _history_db(tmp_path)
    out = HM.run_sim(db, {"symbol": "BTC-USDT", "side": "long", "stop_pct": 0.3, "take_pct": 0.3, "horizon_h": 1},
                     now_ms=NOW)
    assert out["status"] == "ok" and out["pool_days"] == 25 and out["entry"] == 100.0 and out["entry_ms"] < NOW
    assert out["history"]["n"] >= 20 and out["verdict"]
    (tmp_path / "x").mkdir()
    short = HM.run_sim(_history_db(tmp_path / "x", days=10),
                       {"symbol": "BTC-USDT", "side": "long", "stop_pct": 1, "take_pct": 1, "horizon_h": 1}, now_ms=NOW)
    assert short["status"] == "missing" and "hacen falta 20 dias" in short["reason"]
    with pytest.raises(ValueError, match="sin precio reciente"):
        HM.run_sim(db, {"symbol": "ETH-USDT", "side": "long", "stop_pct": 1, "take_pct": 1, "horizon_h": 1}, now_ms=NOW)
    with pytest.raises(ValueError, match="parametros invalidos"):
        HM.run_sim(db, {"symbol": "BTC-USDT", "side": "long", "stop_pct": 1, "take_pct": 1, "horizon_h": 100}, now_ms=NOW)


def test_store_add_resolve_link_and_append_only(tmp_path):
    db = _history_db(tmp_path)
    sim = HM.run_sim(db, {"symbol": "BTC-USDT", "side": "long", "stop_pct": 5, "take_pct": 5, "horizon_h": 1}, now_ms=NOW)
    st = HM.HunchStore(tmp_path / "actions.sqlite")
    hid = st.add(sim, "rebote en el soporte", now_ms=NOW)
    h = st.get(hid)
    assert h["outcome"] is None and h["reason"] == "rebote en el soporte" and h["sim"]["status"] == "ok"
    assert st.resolve_due(db, now_ms=NOW) == 0  # todavia no vencio
    n = st.resolve_due(db, now_ms=h["due_ms"] + 10 * MIN)
    o = st.get(hid)["outcome"]  # la base no tiene minutos despues de la entrada: se declara, no se inventa
    assert n == 1 and o["outcome"] == "sin_datos" and o["r"] is None and o["data_gaps"]
    assert st.resolve_due(db, now_ms=h["due_ms"] + 20 * MIN) == 0  # no se resuelve dos veces
    st.link_trade(hid, "manual", 7, now_ms=NOW)
    assert st.get(hid)["trades"][0]["trade_id"] == 7
    with sqlite3.connect(st.path) as c, pytest.raises(sqlite3.DatabaseError, match="append-only"):
        c.execute("DELETE FROM hunches")
    s = HM.stats(st.list())
    assert s["total"] == 1 and s["resolved"] == 0 and s["pending"] == 0 and s["rate"] is None
    with pytest.raises(ValueError):
        st.add({"status": "missing", "reason": "pocos dias"}, "")


# ---- endpoints -----------------------------------------------------------------------------------------------

async def test_hunch_endpoints(tmp_path, monkeypatch):
    from heatsignal.api.panel import PanelContext, create_panel_app
    from heatsignal.ingestion.health import HealthRegistry

    from test_manual import FakeFt  # noqa: PLC0415 - API de Freqtrade falsa

    import time

    monkeypatch.setenv("PYTHONPATH", str(SRC))
    db = _history_db(tmp_path, now=int(time.time() * 1000))  # el subproceso usa el reloj real
    sec = tmp_path / "s.json"
    sec.write_text(json.dumps({"api_server": {"username": "u", "password": "p"}}))
    ft = FakeFt()
    bots = {"manual": M.BotSpec("manual", "Bot manual", "http://ft", sec, can_short=True, shared=False)}
    ctx = PanelContext(health=HealthRegistry(), config={"symbols": ["BTCUSDT"]}, db_paths={"history": db},
                       manual=M.ManualSources(log_path=tmp_path / "actions.sqlite", bots=bots, call=ft))
    H = {"X-HeatSignal-Action": "1"}
    body = {"symbol": "BTC-USDT", "side": "long", "stop_pct": 2, "take_pct": 4, "horizon_h": 48, "reason": "idea"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_panel_app(ctx)), base_url="http://panel") as c:
        r = await c.post("/api/hunches/simulate", json=body, headers=H)
        assert r.status_code == 200 and r.json()["status"] == "ok", r.text
        assert (await c.get("/api/hunches")).json()["stats"]["total"] == 0  # simular no guarda
        r = await c.post("/api/hunches", json=body, headers=H)
        assert r.status_code == 201, r.text
        hid = r.json()["id"]
        lst = (await c.get("/api/hunches")).json()
        assert lst["items"][0]["id"] == hid and lst["stats"]["pending"] == 1
        r = await c.post(f"/api/hunches/{hid}/send", json={"bot": "manual", "stake": 100, "leverage": 1}, headers=H)
        assert r.status_code == 201, r.text
        sent = [p for _, n, p in ft.calls if n == "forceenter"][0]
        assert sent["entry_tag"].endswith(":200:400")
        assert (await c.get("/api/hunches")).json()["items"][0]["trades"][0]["bot"] == "manual"
        assert (await c.post("/api/hunches/nope/send", json={"bot": "manual", "stake": 100}, headers=H)).status_code == 404
        acts = (await c.get("/api/actions", params={"section": "corazonadas"})).json()["items"]
        assert acts[0]["action"] == "corazonada"


@pytest.mark.skipif(shutil.which("node") is None, reason="sin node")
def test_corazonadas_view_renders(tmp_path):
    db = _history_db(tmp_path)
    sim = HM.run_sim(db, {"symbol": "BTC-USDT", "side": "short", "stop_pct": 0.3, "take_pct": 0.6, "horizon_h": 1}, now_ms=NOW)
    st = HM.HunchStore(tmp_path / "a.sqlite")
    st.add(sim, "<i>idea</i>", now_ms=NOW)
    data = {"items": st.list(), "stats": HM.stats(st.list()), "data_gaps": []}
    f = tmp_path / "h.json"
    f.write_text(json.dumps(data))
    view = SRC / "heatsignal/api/static/app/views/corazonadas.js"
    res = subprocess.run(["node", str(Path(__file__).parent / "js" / "render_mount.mjs"), str(view), str(f)],
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    text = json.loads(res.stdout)["text"]
    for want in ("Corazonadas", "Nueva corazonada", "Simular y guardar", "Tus corazonadas", "BTC-USDT", "corto",
                 "<i>idea</i>", "abierta"):
        assert want in text, want
