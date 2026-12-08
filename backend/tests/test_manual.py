"""Operaciones manuales del panel (paper/manual.py, api/manual_api.py, manual-ui.js, ManualV1 y la proteccion en
DonchianEnsembleV1). Sin red: API de Freqtrade falsa en memoria."""

from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
import sys
import types
from pathlib import Path

import httpx
import pytest

from heatsignal.paper import freqtrade_db as ftdb
from heatsignal.paper import manual as M
from paper_fakes import make_db

ROOT = Path(__file__).resolve().parents[2]
MANUAL_STRAT = ROOT / "freqtrade/user_data_manual/strategies/ManualV1.py"
DONCHIAN = ROOT / "freqtrade/user_data/strategies/DonchianEnsembleV1.py"
MODULE = ROOT / "backend/src/heatsignal/paper/manual.py"
H = {"X-HeatSignal-Action": "1"}
NOW = 1_796_688_000_000  # 2026-12-08 00:00 UTC
WL = ["BTC/USDT:USDT", "SOL/USDT:USDT", "XRP/USDT:USDT", "ETH/USDT:USDT"]


# ---- API de Freqtrade falsa ----------------------------------------------------------------------------------

class FakeFt:
    def __init__(self) -> None:
        self.open: dict[int, dict] = {}
        self.closed: list[dict] = []
        self.calls: list[tuple[str, str, dict | None]] = []
        self.down = False
        self.reject_enter = False
        self.next_id = 1

    def strategy_trade(self, pair: str) -> None:
        self.open[self.next_id] = {"trade_id": self.next_id, "pair": pair, "is_open": True, "is_short": False,
                                   "enter_tag": "donchian", "open_rate": 1.0, "current_rate": 1.0}
        self.next_id += 1

    def __call__(self, method, url, headers, body, timeout):
        if self.down:
            raise OSError("connection refused")
        name = url.split("/api/v1/")[1]
        payload = json.loads(body) if body else None
        self.calls.append((method, name, payload))
        if name == "status":
            return 200, json.dumps(list(self.open.values())).encode()
        if name == "whitelist":
            return 200, json.dumps({"whitelist": WL}).encode()
        if name.startswith("trades"):
            return 200, json.dumps({"trades": list(self.open.values()) + self.closed}).encode()
        if name == "balance":
            return 200, json.dumps({"total": 10_000.0, "starting_capital": 10_000.0}).encode()
        if name == "forceenter":
            if self.reject_enter:
                return 400, json.dumps({"error": "Error entering long trade on XRP/USDT:USDT"}).encode()
            t = {"trade_id": self.next_id, "pair": payload["pair"], "is_open": True,
                 "is_short": payload["side"] == "short", "enter_tag": payload["entry_tag"], "open_rate": 2.0,
                 "current_rate": 2.1, "amount": 50.0, "stake_amount": payload["stakeamount"],
                 "leverage": payload["leverage"], "profit_abs": 5.0, "profit_ratio": 0.05, "open_timestamp": NOW}
            self.open[self.next_id] = t
            self.next_id += 1
            return 200, json.dumps(t).encode()
        if name == "forceexit":
            t = self.open.pop(int(payload["tradeid"]))
            self.closed.append({**t, "is_open": False, "close_rate": 2.1, "close_profit_abs": 5.0, "close_profit": 0.05,
                                "exit_reason": "force_exit", "close_timestamp": NOW + 60_000})
            return 200, json.dumps({"result": "Created exit order for trade"}).encode()
        return 404, b"{}"


@pytest.fixture()
def setup(tmp_path):
    sec = tmp_path / "s.json"
    sec.write_text(json.dumps({"api_server": {"username": "u", "password": "p"}}))
    ft = FakeFt()
    bots = {"manual": M.BotSpec("manual", "Bot manual (paper)", "http://ft", sec, can_short=True, shared=False),
            "demo": M.BotSpec("demo", "Demo de Bybit", "http://demo", sec, can_short=False, shared=True)}
    log = M.ActionLog(tmp_path / "actions.sqlite")
    return types.SimpleNamespace(ft=ft, bots=bots, log=log, sec=sec, tmp=tmp_path,
                                 client=lambda key: M.client_for(bots[key], call=ft))


REQ = {"symbol": "XRP-USDT", "side": "long", "stake": 100.0, "leverage": 1, "stop_pct": 2.0, "take_pct": 4.0, "note": ""}


# ---- tag compartido -----------------------------------------------------------------------------------------

def _block(path: Path) -> str:
    s = path.read_text()
    m = re.search(r"# >>> tag manual.*?# <<< tag manual", s, re.S)
    assert m, path
    return m.group(0)


def test_tag_block_identical_in_strategies_and_backend():
    assert _block(MANUAL_STRAT) == _block(DONCHIAN) == _block(MODULE)


def test_tag_roundtrip_and_invalid():
    tag = M.encode_manual_tag("1a2b3c4d", 2, 1.5, 3)
    assert tag == "man:1a2b3c4d:2:150:300"
    assert M.decode_manual_tag(tag) == {"id": "1a2b3c4d", "leverage": 2, "stop": 0.015, "take": 0.03}
    assert M.encode_manual_tag("1a2b3c4d", 1, None, None) == "man:1a2b3c4d:1:0:0"
    for bad in (None, "", "donchian", "hyp:1a2b3c4d:1792003600", "man:1A2B3C4D:1:1:1", "man:1a2b3c4d:0:1:1",
                "man:1a2b3c4d:1:12345:1", "man:1a2b3c4d:1:1"):
        assert M.decode_manual_tag(bad) is None, bad
    assert M.is_manual_tag("man:x") and not M.is_manual_tag("donchian") and not M.is_manual_tag(None)
    with pytest.raises(ValueError):
        M.encode_manual_tag("zz", 1, 1, 1)


def test_exit_reason_stop_and_take_with_leverage():
    tag = "man:1a2b3c4d:2:200:400"  # stop 2 %, toma 4 % del precio, 2x
    assert M.manual_exit_reason(tag, -0.03, 2) is None          # -1,5 % de precio
    assert M.manual_exit_reason(tag, -0.04, 2) == "manual_stop"  # -2 %
    assert M.manual_exit_reason(tag, 0.079, 2) is None
    assert M.manual_exit_reason(tag, 0.08, 2) == "manual_toma"
    assert M.manual_exit_reason("man:1a2b3c4d:1:0:0", -0.5, 1) is None  # sin stop ni toma: solo a mano
    assert M.manual_exit_reason("donchian", -0.9, 1) is None


def _load(path: Path, name: str, monkeypatch):
    ft = types.ModuleType("freqtrade")
    fs = types.ModuleType("freqtrade.strategy")
    fp = types.ModuleType("freqtrade.persistence")
    fs.IStrategy = type("IStrategy", (), {})
    fp.Trade = type("Trade", (), {})
    for n, mod in (("freqtrade", ft), ("freqtrade.strategy", fs), ("freqtrade.persistence", fp)):
        monkeypatch.setitem(sys.modules, n, mod)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_manual_strategy_only_accepts_manual_tags(monkeypatch):
    mod = _load(MANUAL_STRAT, "manual_v1_test", monkeypatch)
    s = mod.ManualV1()
    assert s.can_short and not s.use_exit_signal
    assert s.confirm_trade_entry("X", "market", 1, 1, "gtc", None, "man:1a2b3c4d:3:100:200", "long")
    assert not s.confirm_trade_entry("X", "market", 1, 1, "gtc", None, "donchian", "long")
    assert s.leverage("X", None, 1, 1, 10, "man:1a2b3c4d:3:100:200", "long") == 3.0
    assert s.leverage("X", None, 1, 1, 2, "man:1a2b3c4d:3:100:200", "long") == 2.0  # tope del exchange
    trade = types.SimpleNamespace(enter_tag="man:1a2b3c4d:3:100:200", leverage=3.0)
    assert s.custom_exit("X", trade, None, 1, -0.031) == "manual_stop"
    import pandas as pd

    df = s.populate_entry_trend(pd.DataFrame({"close": [1.0, 2.0]}), {})
    assert df["enter_long"].sum() == 0 and df["enter_short"].sum() == 0


def test_donchian_ignores_manual_trades_and_keeps_its_own(monkeypatch):
    pytest.importorskip("numpy")
    mod = _load(DONCHIAN, "donchian_test", monkeypatch)
    s = mod.DonchianEnsembleV1()
    manual = types.SimpleNamespace(enter_tag="man:1a2b3c4d:1:200:400", leverage=1.0, pair="XRP/USDT:USDT", stake_amount=100)
    own = types.SimpleNamespace(enter_tag="donchian", leverage=1.0, pair="XRP/USDT:USDT", stake_amount=100)
    # salida por canal: no para la manual, si para la propia
    assert not s.confirm_trade_exit("X", manual, "market", 1, 1, "gtc", "canal", None)
    assert s.confirm_trade_exit("X", manual, "market", 1, 1, "gtc", "force_exit", None)
    assert s.confirm_trade_exit("X", manual, "market", 1, 1, "gtc", "manual_stop", None)
    assert s.confirm_trade_exit("X", own, "market", 1, 1, "gtc", "canal", None)
    # sin ajuste de tamano para la manual
    assert s.adjust_trade_position(manual, None, 1, 0, None, 1000, 1, 1, 0, 0) is None
    # el monto de la manual es el pedido (la propia lo calcula la estrategia)
    assert s.custom_stake_amount("X", None, 1, 250.0, 10.0, 1000.0, 1, "man:1a2b3c4d:1:200:400", "long") == 250.0
    assert s.custom_exit("X", own, None, 1, -0.5) is None
    assert s.custom_exit("X", manual, None, 1, -0.021) == "manual_stop"


# ---- revision de riesgo ----------------------------------------------------------------------------------------

def _check(req=None, bot=None, limits=None, today=(), open_trades=(), wl=WL):
    bot = bot or M.BotSpec("manual", "Bot manual", "x", None, can_short=True, shared=False)
    return M.check_open({**REQ, **(req or {})}, bot, {**M.DEFAULT_LIMITS, **(limits or {})}, today_opens=list(today),
                        open_trades=list(open_trades), whitelist=wl)


def test_check_passes_and_reports_numbers():
    c = _check()
    assert c["ok"] and c["blocks"] == []
    assert c["notional_usd"] == 100 and c["max_loss_usd"] == pytest.approx(100 * (0.02 + M.FEE_ROUNDTRIP))
    assert c["reward_risk"] == pytest.approx(2.0) and c["pair"] == "XRP/USDT:USDT"
    assert c["suggested_stake"] == pytest.approx(50 / 0.021)


@pytest.mark.parametrize("req,limits,text", [
    ({"stop_pct": None}, {}, "stop obligatorio"),
    ({"stake": 3000, "leverage": 2}, {}, "supera la maxima por operacion"),
    ({"take_pct": 1.0}, {}, "ganancia/riesgo 0.50"),
    ({"leverage": 4}, {}, "el maximo para Bot manual es 3x"),
    ({"stake": 5}, {}, "tiene que estar entre"),
    ({"symbol": "DOGE-USDT"}, {}, "no esta en la lista"),
    ({"stop_pct": 60}, {}, "entre 0,05 % y 50 %"),
])
def test_check_blocks(req, limits, text):
    c = _check(req, limits=limits)
    assert not c["ok"] and any(text in b for b in c["blocks"]), c["blocks"]


def test_check_daily_limits_and_busy_pairs():
    today = [{"max_loss_usd": 50.0}] * 2
    c = _check({"stake": 1000, "stop_pct": 2.5, "take_pct": 5}, today=today)  # 1000*0.026 = 26 -> 126 de 150: pasa
    assert c["ok"], c["blocks"]
    c = _check({"stake": 1000, "stop_pct": 4.4, "take_pct": 9}, today=[{"max_loss_usd": 60.0}, {"max_loss_usd": 50.0}])
    # 110 usados + 1000 * 0,045 = 45 -> 155 > 150
    assert any("limite diario" in b for b in c["blocks"])
    c = _check(today=[{"max_loss_usd": 1}] * 5)
    assert any("ya hay 5 operaciones hoy" in b for b in c["blocks"])
    c = _check(open_trades=[{"pair": "XRP/USDT:USDT", "enter_tag": "donchian"}])
    assert any("la estrategia tiene una posicion" in b for b in c["blocks"])
    c = _check(open_trades=[{"pair": "XRP/USDT:USDT", "enter_tag": "man:1a2b3c4d:1:1:1"}])
    assert any("ya hay una operacion manual" in b for b in c["blocks"])


def test_check_demo_long_only_and_1x_with_warning():
    demo = M.BotSpec("demo", "Demo de Bybit", "x", None, can_short=False, shared=True)
    c = _check({"side": "short", "leverage": 2}, bot=demo)
    assert any("solo largo" in b for b in c["blocks"]) and any("1x" in b for b in c["blocks"])
    c = _check(bot=demo)
    assert c["ok"] and any("la estrategia no puede entrar" in w for w in c["warnings"])


def test_check_without_required_stop():
    c = _check({"stop_pct": None, "take_pct": None}, limits={"require_stop": False})
    assert c["ok"] and c["max_loss_usd"] is None


# ---- limites y registro -----------------------------------------------------------------------------------

def test_action_log_is_append_only(setup):
    setup.log.record("abrir", "ok", target="x")
    with sqlite3.connect(setup.log.path) as c:
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            c.execute("UPDATE panel_actions SET status='error'")
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            c.execute("DELETE FROM panel_actions")
    assert [a["action"] for a in setup.log.recent()] == ["abrir"]


def test_limits_default_edit_validate_and_history(setup):
    lg = setup.log
    assert lg.limits()["version"] == 0 and lg.limits()["limits"] == M.DEFAULT_LIMITS
    out = lg.set_limits({"max_loss_trade_usd": 80, "max_trades_day": 8}, note="mas margen", now_ms=NOW)
    assert out["changed"] == {"max_loss_trade_usd": [50.0, 80.0], "max_trades_day": [5, 8]}
    cur = lg.limits()
    assert cur["limits"]["max_loss_trade_usd"] == 80.0 and cur["version"] == out["version"] and cur["note"] == "mas margen"
    for bad, text in (({"max_leverage_manual": 9}, "entre 1 y 5"), ({"max_trades_day": 2.5}, "valor invalido"),
                      ({"require_stop": 1}, "valor invalido"), ({"nada": 1}, "no es un limite"),
                      ({"max_loss_trade_usd": 500}, "no puede superar la del dia"),
                      ({"min_stake_usd": 900, "max_stake_usd": 100}, "minimo no puede ser mayor"),
                      ({"max_leverage_demo": 2}, "entre 1 y 1")):
        with pytest.raises(M.ManualError, match=text):
            lg.set_limits(bad)
    with pytest.raises(M.ManualError, match="no cambio"):
        lg.set_limits({"max_trades_day": 8})
    assert len(lg.limits_history()) == 1
    acts = [(a["action"], a["status"]) for a in lg.recent()]
    assert acts[-1] == ("editar limites", "ok") and ("editar limites", "rechazada") in acts
    with sqlite3.connect(lg.path) as c, pytest.raises(sqlite3.DatabaseError):
        c.execute("DELETE FROM risk_limits")


# ---- abrir y cerrar contra la API falsa ------------------------------------------------------------------------

def test_open_ok_logs_with_limits_version_and_counts_for_the_day(setup):
    r = M.open_trade(setup.log, setup.bots["manual"], setup.client("manual"), {**REQ, "leverage": 2, "note": "idea"},
                     now_ms=NOW)
    assert r["status"] == "ok" and r["trade"]["trade_id"] == 1
    method, name, payload = setup.ft.calls[-1]
    assert name == "forceenter" and payload["leverage"] == 2 and payload["stakeamount"] == 100.0
    assert re.match(r"^man:[0-9a-f]{8}:2:200:400$", payload["entry_tag"]) and payload["pair"] == "XRP/USDT:USDT"
    a = setup.log.recent()[0]
    assert a["status"] == "ok" and a["params"]["limits_version"] == 0 and a["params"]["note"] == "idea"
    assert setup.log.opens_since(NOW - 1)[0]["max_loss_usd"] == pytest.approx(200 * 0.021)
    assert setup.log.opens_since(NOW + M.DAY_MS) == []  # otro dia UTC


def test_open_rejected_is_logged_and_not_sent(setup):
    r = M.open_trade(setup.log, setup.bots["manual"], setup.client("manual"), {**REQ, "stop_pct": None}, now_ms=NOW)
    assert r["status"] == "rechazada"
    assert not any(n == "forceenter" for _, n, _ in setup.ft.calls)
    a = setup.log.recent()[0]
    assert a["status"] == "rechazada" and "stop obligatorio" in a["detail"]


def test_open_api_down_and_freqtrade_rejection_are_errors(setup):
    setup.ft.down = True
    with pytest.raises(M.ManualError) as e:
        M.open_trade(setup.log, setup.bots["manual"], setup.client("manual"), REQ, now_ms=NOW)
    assert e.value.status == 503 and setup.log.recent()[0]["status"] == "error"
    setup.ft.down = False
    setup.ft.reject_enter = True
    with pytest.raises(M.ManualError) as e:
        M.open_trade(setup.log, setup.bots["manual"], setup.client("manual"), REQ, now_ms=NOW)
    assert e.value.status == 502 and "Error entering" in setup.log.recent()[0]["detail"]
    assert setup.log.opens_since(0) == []  # los errores no cuentan para el dia


def test_close_only_manual_trades(setup):
    setup.ft.strategy_trade("BTC/USDT:USDT")  # id 1, de la estrategia
    r = M.open_trade(setup.log, setup.bots["demo"], setup.client("demo"), REQ, now_ms=NOW)
    tid = r["trade"]["trade_id"]
    with pytest.raises(M.ManualError, match="es de la estrategia"):
        M.close_trade(setup.log, setup.bots["demo"], setup.client("demo"), 1)
    with pytest.raises(M.ManualError) as e:
        M.close_trade(setup.log, setup.bots["demo"], setup.client("demo"), 99)
    assert e.value.status == 404
    out = M.close_trade(setup.log, setup.bots["demo"], setup.client("demo"), tid, "listo")
    assert out["status"] == "ok" and setup.ft.calls[-1][1] == "forceexit"
    st = M.bot_state(setup.bots["demo"], setup.client("demo"))
    assert st["api_ok"] and st["open"] == [] and st["strategy_pairs"] == ["BTC-USDT"]
    assert st["closed"][0]["exit_reason"] == "force_exit" and st["stats"] == {"closed": 1, "wins": 1, "pnl": 5.0}
    assert [a["action"] for a in setup.log.recent()][:1] == ["cerrar"]


def test_bot_state_when_api_down(setup):
    setup.ft.down = True
    st = M.bot_state(setup.bots["manual"], setup.client("manual"))
    assert st["api_ok"] is False and "sin respuesta" in st["error"]
    assert M.bot_state(setup.bots["manual"], None)["error"] == "sin API configurada"


def test_client_without_secrets(tmp_path):
    b = M.BotSpec("manual", "Bot manual", "http://x", tmp_path / "no.json", True, False)
    with pytest.raises(M.ManualError, match="no existe"):
        M.client_for(b)


# ---- estadisticas de la estrategia sin las manuales ---------------------------------------------------------

def test_strategy_stats_exclude_manual_trades(tmp_path):
    T0 = NOW - 30 * 3_600_000
    H = 3_600_000
    db = make_db(tmp_path / "ft.sqlite", [
        {"id": 1, "pair": "BTC/USDT:USDT", "fills": [(T0, 0.01, 100_000.0, "donchian"), (T0 + 4 * H, -0.01, 101_000.0, "canal")]},
        {"id": 2, "pair": "XRP/USDT:USDT", "enter_tag": "man:1a2b3c4d:1:200:400",
         "fills": [(T0 + H, 100.0, 2.0, "man:1a2b3c4d:1:200:400"), (T0 + 2 * H, -100.0, 1.5, "force_exit")]},
    ], bot_start_ms=T0 - H)
    d = ftdb.dump(db)
    st = ftdb.paper_state(d, api={"ok": False}, now_ms=T0 + 10 * H)
    assert st["totals"]["closed"] == 1 and [c["symbol"] for c in st["closed_trades"]] == ["BTCUSDT"]
    assert st["manual"]["closed"] == 1 and st["manual"]["realized"] < 0
    assert any("FUERA de estas estadisticas" in n for n in st["notes"])
    assert len(st["closed_trades"][0]["fills"]) == 2 and st["totals"]["orders"] == 2  # sin los fills de la manual
    assert ftdb.brief(d)["closed"] == 1
    cmp = ftdb.demo_vs_dryrun(d, ftdb.dump(db))
    assert all(p["symbol"] != "XRPUSDT" for p in cmp.get("pairs", []))


# ---- endpoints ------------------------------------------------------------------------------------------------

@pytest.fixture()
def app_client(setup):
    from heatsignal.api import panel_api
    from heatsignal.api.panel import PanelContext, create_panel_app
    from heatsignal.ingestion.health import HealthRegistry

    panel_api._CACHE.clear()
    ctx = PanelContext(health=HealthRegistry(), config={"symbols": ["BTCUSDT", "XRPUSDT"]},
                       manual=M.ManualSources(log_path=setup.tmp / "panel_actions.sqlite", bots=setup.bots,
                                              call=setup.ft))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_panel_app(ctx)), base_url="http://panel")


async def test_endpoints_check_open_close_limits_and_log(app_client, setup):
    async with app_client as c:
        st = (await c.get("/api/manual")).json()
        assert [b["key"] for b in st["bots"]] == ["manual", "demo"] and st["limits"]["version"] == 0
        assert st["symbols"] == ["BTC-USDT", "XRP-USDT"]  # HEATSIGNAL_SYMBOLS viene sin guion
        assert (await c.post("/api/manual/open", json={**REQ, "bot": "manual"})).status_code == 403
        r = await c.post("/api/manual/check", json={**REQ, "bot": "manual"}, headers=H)
        assert r.status_code == 200 and r.json()["ok"]
        assert not any(n == "forceenter" for _, n, _ in setup.ft.calls)  # revisar no manda nada
        r = await c.post("/api/manual/open", json={**REQ, "bot": "manual", "stop_pct": None}, headers=H)
        assert r.status_code == 400 and "stop obligatorio" in r.json()["detail"] and not r.json()["check"]["ok"]
        r = await c.post("/api/manual/open", json={**REQ, "bot": "manual"}, headers=H)
        assert r.status_code == 201 and r.json()["status"] == "ok"
        tid = r.json()["trade"]["trade_id"]
        st = (await c.get("/api/manual")).json()
        assert st["bots"][0]["open"][0]["trade_id"] == tid and st["day"]["trades"] == 1
        r = await c.post("/api/manual/close", json={"bot": "manual", "trade_id": tid}, headers=H)
        assert r.status_code == 200
        r = await c.post("/api/manual/limits", json={"changes": {"max_trades_day": 7}, "note": "x"}, headers=H)
        assert r.status_code == 200 and r.json()["limits"]["max_trades_day"] == 7
        r = await c.post("/api/manual/limits", json={"changes": {"max_leverage_manual": 50}}, headers=H)
        assert r.status_code == 400
        lim = (await c.get("/api/manual/limits")).json()
        assert lim["limits"]["max_trades_day"] == 7 and len(lim["history"]) == 1 and lim["bounds"]["max_trades_day"]["max"] == 100
        acts = (await c.get("/api/actions")).json()["items"]
        assert [a["action"] for a in acts][:3] == ["editar limites", "editar limites", "cerrar"]
        r = await c.post("/api/manual/open", json={**REQ, "bot": "otro"}, headers=H)
        assert r.status_code == 422


async def test_endpoints_without_manual_config():
    from heatsignal.api.panel import PanelContext, create_panel_app
    from heatsignal.ingestion.health import HealthRegistry

    app = create_panel_app(PanelContext(health=HealthRegistry()))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://panel") as c:
        assert (await c.get("/api/manual")).status_code == 503


# ---- la UI (node) -------------------------------------------------------------------------------------------

def test_manual_ui_renders(setup, tmp_path):
    import shutil
    import subprocess

    if shutil.which("node") is None:
        pytest.skip("sin node")
    M.open_trade(setup.log, setup.bots["manual"], setup.client("manual"), REQ, now_ms=NOW)
    M.open_trade(setup.log, setup.bots["manual"], setup.client("manual"), {**REQ, "stop_pct": None}, now_ms=NOW)
    bots = [M.bot_state(b, setup.client(k)) for k, b in setup.bots.items()]
    data = {"ts_ms": NOW, "bots": bots, "limits": setup.log.limits(), "labels": M.LIMIT_LABELS,
            "day": {"trades": 1, "loss_used_usd": 2.1}, "actions": setup.log.recent(), "symbols": ["XRP-USDT"],
            "prices": {"XRP-USDT": {"close": 2.0}}, "fee_roundtrip": M.FEE_ROUNDTRIP, "nota": "Nada de esto es plata real"}
    f = tmp_path / "manual.json"
    f.write_text(json.dumps(data))
    ui = ROOT / "backend/src/heatsignal/api/static/app/manual-ui.js"
    res = subprocess.run(["node", str(Path(__file__).parent / "js" / "render_mount.mjs"), str(ui), str(f), "mountManual"],
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    text = json.loads(res.stdout)["text"]
    for want in ("Nueva operación manual", "Revisar", "Calcular monto", "Bot manual (paper)", "Demo de Bybit",
                 "XRP-USDT", "Cerrar", "Límites de riesgo", "Editar límites", "Registro de acciones", "rechazada",
                 "stop obligatorio", "Nada de esto es plata real"):
        assert want in text, want
