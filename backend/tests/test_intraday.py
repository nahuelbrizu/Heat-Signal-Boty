"""Velas chicas del dia (features/intraday.py + history/intraday.py): velas cerradas, indicadores, huecos. Sin red."""

from __future__ import annotations

import pytest

from heatsignal.features.intraday import (
    DAY_MS,
    MIN_MS,
    atr,
    candles,
    ema,
    market_moves,
    merge_minutes,
    rsi,
    symbol_day,
    volume_profile,
    vwap,
)
from heatsignal.history.intraday import IntradayProvider
from heatsignal.history.store import HistoryStore

DAY0 = 1_792_195_200_000  # 2026-10-18 00:00 UTC
SYM = "BTC-USDT"
EXS = ("binance", "bybit", "okx", "hyperliquid")


def _row(ex, t, p, *, buy=100.0, sell=100.0, liq_long=0.0, liq_short=0.0, funding=0.0001, oi=1e9):
    return (ex, t, p, p + 1, p - 1, p, buy, sell, 0.0, liq_long, liq_short, funding, oi)


def _day(n_min, price=lambda i: 100.0 + i * 0.1, exs=EXS, start=DAY0, **kw):
    return [_row(ex, start + i * MIN_MS, price(i), **kw) for i in range(n_min) for ex in exs]


# ---- indicadores ------------------------------------------------------------------------------------

def test_ema_needs_n_values_and_seeds_with_sma():
    assert ema([1, 2], 3) is None
    assert ema([1, 2, 3], 3) == pytest.approx(2.0)
    assert ema([1, 2, 3, 4], 3) == pytest.approx(3.0)  # 4*0.5 + 2*0.5


def test_rsi_extremes_and_balance():
    assert rsi(list(range(10)), 14) is None
    assert rsi([float(i) for i in range(30)]) == 100.0
    assert rsi([float(30 - i) for i in range(30)]) == pytest.approx(0.0)
    zig = [100.0 + (1 if i % 2 else 0) for i in range(41)]
    assert rsi(zig) == pytest.approx(50.0, abs=3)


def test_atr_constant_range():
    cs = [{"o": 10, "h": 11, "l": 9, "c": 10} for _ in range(20)]
    assert atr(cs) == pytest.approx(2.0)
    assert atr(cs[:10]) is None


def test_vwap_and_poc_weight_by_volume():
    cs = [{"t": 0, "o": 10, "h": 10, "l": 10, "c": 10, "buy": 900, "sell": 0},
          {"t": 1, "o": 20, "h": 20, "l": 20, "c": 20, "buy": 100, "sell": 0}]
    assert vwap(cs) == pytest.approx(11.0)
    prof = volume_profile(cs, bins=10)
    assert prof["poc"] == pytest.approx(10.5)  # primer nivel, el de mas volumen
    assert vwap([]) is None and volume_profile([]) is None


# ---- velas cerradas y huecos -----------------------------------------------------------------------

def test_candles_only_closed_and_drop_incomplete():
    rows = _day(10, exs=("binance",))
    mins, _ = merge_minutes(rows, DAY0, DAY0 + 10 * MIN_MS)
    cs = candles(mins, 5, DAY0 + 10 * MIN_MS)
    assert [c["t"] for c in cs] == [DAY0, DAY0 + 5 * MIN_MS]
    assert cs[0]["o"] == 100.0 and cs[0]["c"] == pytest.approx(100.4)
    # la vela en curso no cuenta
    assert len(candles(mins, 5, DAY0 + 9 * MIN_MS)) == 1
    # una vela con 3 de 5 minutos (< 80 %) se descarta y se declara
    holed = [m for m in mins if m["t"] not in (DAY0 + MIN_MS, DAY0 + 2 * MIN_MS)]
    gaps: list[str] = []
    cs = candles(holed, 5, DAY0 + 10 * MIN_MS, gaps)
    assert [c["t"] for c in cs] == [DAY0 + 5 * MIN_MS] and "descartadas" in gaps[0]


def test_merge_minutes_sums_flow_but_prices_from_binance():
    rows = [_row("binance", DAY0, 100.0, buy=10, sell=5), _row("okx", DAY0, 999.0, buy=1, sell=2)]
    mins, per_ex = merge_minutes(rows, DAY0, DAY0 + MIN_MS)
    assert mins[0]["price"][3] == 100.0 and mins[0]["buy"] == 11 and mins[0]["sell"] == 7
    assert set(per_ex) == {"binance", "okx"}
    # el minuto en curso queda afuera
    assert merge_minutes(rows, DAY0, DAY0 + MIN_MS - 1)[0] == []


# ---- dia completo -----------------------------------------------------------------------------------

def test_symbol_day_descriptive_numbers():
    now = DAY0 + 120 * MIN_MS
    rows = _day(120, buy=300.0, sell=100.0, liq_long=10.0)
    d = symbol_day(SYM, rows, [("binance", DAY0 + 5 * MIN_MS, "sell", 100.5, 50_000.0)], now, warmup_ms=0)
    assert d["status"] == "ok" and d["data_gaps"] == []
    assert d["open"] == 100.0 and d["last"] == pytest.approx(111.9)
    assert d["change_pct"] == pytest.approx(11.9)
    assert d["high"] == pytest.approx(112.9) and d["low"] == pytest.approx(99.0)
    assert d["buy_share"] == pytest.approx(0.75)
    assert d["liquidations"]["long_usd"] == pytest.approx(10.0 * 120 * 4)
    assert d["liquidations"]["largest"][0]["usd"] == 50_000.0
    assert len(d["hourly"]) == 2 and d["hourly"][0]["net_usd"] == pytest.approx(800.0 * 60)
    assert d["tfs"]["1m"]["trend"] == "alcista" and d["tfs"]["1m"]["rsi14"] == 100.0
    assert d["tfs"]["15m"]["status"] == "partial"  # 8 velas: no alcanzan para EMA50
    assert d["exchanges"]["okx"]["oi_change_pct"] == pytest.approx(0.0)


def test_symbol_day_declares_missing_exchange_and_minutes():
    now = DAY0 + 60 * MIN_MS
    rows = _day(30, exs=("binance", "okx"))  # media hora y solo 2 exchanges
    d = symbol_day(SYM, rows, [], now, warmup_ms=0)
    assert d["status"] == "partial"
    gaps = " ".join(d["data_gaps"])
    assert "bybit: sin minutos hoy" in gaps and "hyperliquid: sin minutos hoy" in gaps
    assert "binance: 30 de 60 minutos del dia sin precio" in gaps


def test_symbol_day_missing_without_binance_price():
    d = symbol_day(SYM, _day(30, exs=("okx",)), [], DAY0 + 30 * MIN_MS, warmup_ms=0)
    assert d["status"] == "missing" and "Binance" in d["reason"]


def test_warmup_feeds_indicators_but_not_day_stats():
    start = DAY0 + DAY_MS
    prev = _day(300, start=start - 300 * MIN_MS, price=lambda i: 50.0)
    today = _day(30, start=start, price=lambda i: 100.0 + i)
    d = symbol_day(SYM, prev + today, [], start + 30 * MIN_MS, start_ms=start)
    assert d["open"] == 100.0 and d["low"] == pytest.approx(99.0)  # el dia anterior no entra en el rango
    assert d["tfs"]["5m"]["status"] == "ok" and d["tfs"]["5m"]["bars"] > 6
    assert all(c["open_ms"] >= start for c in d["tfs"]["1m"]["largest"])


def test_market_moves_needs_most_symbols_same_minute():
    t = DAY0 + 10 * MIN_MS

    def sym(name, moves):
        return {"symbol": name, "status": "ok", "tfs": {"1m": {"largest": [{"open_ms": m, "change_pct": c} for m, c in moves]}}}

    syms = [sym("A", [(t, -1.0)]), sym("B", [(t, -0.8)]), sym("C", [(t, -0.5)]), sym("D", [(t + MIN_MS, 0.4)])]
    moves = market_moves(syms)
    assert moves == [{"minute_ms": t, "direction": "baja", "symbols": ["A", "B", "C"]}]


# ---- lectura de la base ------------------------------------------------------------------------------

def test_provider_reads_history_and_declares_missing_macro(tmp_path):
    db = tmp_path / "history.sqlite"
    store = HistoryStore(db)
    cols = ("exchange, symbol, minute_ms, open, high, low, close, buy_usd, sell_usd, block_usd, liq_long_usd, "
            "liq_short_usd, funding_8h, oi_usd")
    with store._conn:  # noqa: SLF001 - fixture
        store._conn.executemany(  # noqa: SLF001
            f"INSERT INTO bars_1m ({cols}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(r[0], SYM, *r[1:]) for r in _day(90)])
    store.close()
    out = IntradayProvider(db, tmp_path / "no-existe.sqlite").day([SYM, "ETH-USDT"], DAY0 + 90 * MIN_MS)
    btc, eth = out["symbols"]
    assert btc["status"] == "ok" and btc["last"] == pytest.approx(108.9)
    assert eth["status"] == "missing"
    assert out["ranking"][0]["symbol"] == SYM
    assert out["macro"]["status"] == "missing" and out["news"] == []


def test_provider_without_history_db(tmp_path):
    out = IntradayProvider(tmp_path / "nada.sqlite").day([SYM], DAY0 + MIN_MS)
    assert out["symbols"][0]["status"] == "missing" and "base historica no disponible" in out["data_gaps"]


# ---- la vista del panel (node) ----------------------------------------------------------------------

def test_velas_view_renders_provider_output(tmp_path):
    import json
    import shutil
    import subprocess
    from pathlib import Path

    if shutil.which("node") is None:
        pytest.skip("sin node")
    db = tmp_path / "history.sqlite"
    store = HistoryStore(db)
    cols = ("exchange, symbol, minute_ms, open, high, low, close, buy_usd, sell_usd, block_usd, liq_long_usd, "
            "liq_short_usd, funding_8h, oi_usd")
    with store._conn:  # noqa: SLF001 - fixture
        store._conn.executemany(  # noqa: SLF001
            f"INSERT INTO bars_1m ({cols}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(r[0], SYM, *r[1:]) for r in _day(90, liq_long=5.0)])
    store.close()
    out = IntradayProvider(db).day([SYM, "ETH-USDT"], DAY0 + 90 * MIN_MS)
    data = tmp_path / "intraday.json"
    data.write_text(json.dumps(out))
    root = Path(__file__).resolve().parents[1]
    view = root / "src/heatsignal/api/static/app/views/velas.js"
    res = subprocess.run(["node", str(Path(__file__).parent / "js" / "render_mount.mjs"), str(view), str(data)],
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    text = json.loads(res.stdout)["text"]
    for want in ("Velas del día", "Mercado hoy", SYM, "Rango del día", "VWAP", "POC", "Liquidaciones",
                 "ETH-USDT", "sin datos", "Noticias del día", "Sin noticias hoy."):
        assert want in text, want


def test_cli_prints_json_for_panel_subprocess(tmp_path, capsys):
    import json

    from heatsignal.history.intraday import main

    assert main(["solo-una-base"]) == 2
    assert main([str(tmp_path / "nada.sqlite"), "", SYM]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["model_id"] == "intraday-day-v1" and out["symbols"][0]["status"] == "missing"
    assert out["macro"]["status"] == "missing"
