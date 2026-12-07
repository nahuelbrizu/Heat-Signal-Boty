"""
Lectura para las velas chicas del dia (features/intraday.py): bars_1m de los 4 exchanges, liquidaciones y noticias
de `heatsignal_history.sqlite`, y el ultimo dato macro (FRED + Polymarket) de `heatsignal_macro.sqlite`.

Todo read-only, sin cache propio (el panel cachea la respuesta). Un fallo de una base no tumba el resto: esa parte
sale `missing` con el motivo (sin fallos silenciosos).
"""

from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

from ..features.intraday import COLS, HOUR_MS, MODEL_ID, day_start, market_moves, symbol_day

log = logging.getLogger("heatsignal.history.intraday")

WARMUP_MS = 8 * HOUR_MS  # 15m x 50 velas para la EMA50 = 12,5 h; con 8 h la EMA50 de 15m sale 'partial' temprano
NEWS_LIMIT = 80


class IntradayProvider:
    def __init__(self, history_db: str | Path | None, macro_db: str | Path | None = None) -> None:
        self._db = None if history_db is None else Path(history_db)
        self._macro = None if macro_db is None else Path(macro_db)

    def _symbol(self, conn: Any, symbol: str, start: int, now_ms: int) -> dict[str, Any]:
        rows = conn.execute(
            f"SELECT {', '.join(COLS)} FROM bars_1m WHERE symbol=? AND minute_ms >= ? AND minute_ms < ? "
            "ORDER BY minute_ms", (symbol, start - WARMUP_MS, now_ms)).fetchall()
        liqs = conn.execute(
            "SELECT exchange, ts_ms, side, price, notional_usd FROM liquidations WHERE symbol=? AND ts_ms >= ? "
            "AND ts_ms < ? ORDER BY notional_usd DESC LIMIT 3", (symbol, start, now_ms)).fetchall()
        return symbol_day(symbol, rows, liqs, now_ms, start_ms=start, warmup_ms=WARMUP_MS)

    def _news(self, conn: Any, start: int, now_ms: int) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT source, is_primary, title, url, published_ms, symbols, market_wide FROM news "
            "WHERE published_ms >= ? AND published_ms < ? ORDER BY published_ms DESC LIMIT ?",
            (start, now_ms, NEWS_LIMIT)).fetchall()
        return [{"source": r[0], "primary": bool(r[1]), "title": r[2], "url": r[3], "published_ms": int(r[4]),
                 "symbols": [s for s in (r[5] or "").split(",") if s], "market_wide": bool(r[6])} for r in rows]

    def macro(self) -> dict[str, Any]:
        from .store import open_readonly

        if self._macro is None or not self._macro.exists():
            return {"status": "missing", "reason": "base macro no disponible"}
        conn = open_readonly(self._macro)
        try:
            fred = conn.execute(
                "SELECT series_id, obs_date, value FROM fred_observations f WHERE obs_date = "
                "(SELECT MAX(obs_date) FROM fred_observations g WHERE g.series_id = f.series_id) "
                "GROUP BY series_id ORDER BY series_id").fetchall()
            poly = conn.execute(
                "SELECT question, outcome, prob, one_day_change, volume_24h, fetched_ms FROM polymarket_snapshots "
                "WHERE fetched_ms = (SELECT MAX(fetched_ms) FROM polymarket_snapshots) ORDER BY question").fetchall()
        except Exception as exc:  # noqa: BLE001 - se declara
            return {"status": "missing", "reason": f"error leyendo macro: {type(exc).__name__}"}
        finally:
            conn.close()
        return {"status": "ok" if fred or poly else "missing",
                "fred": [{"series": r[0], "date": r[1], "value": r[2]} for r in fred],
                "polymarket": [{"question": r[0], "outcome": r[1], "prob": r[2], "change_1d": r[3],
                                "volume_24h": r[4], "fetched_ms": r[5]} for r in poly]}

    def day(self, symbols: list[str], now_ms: int) -> dict[str, Any]:
        from .store import open_readonly

        start = day_start(now_ms)
        out: dict[str, Any] = {"model_id": MODEL_ID, "ts_ms": now_ms, "day_start_ms": start, "symbols": [],
                               "news": [], "data_gaps": []}
        if self._db is None or not self._db.exists():
            out["data_gaps"].append("base historica no disponible")
            out["symbols"] = [{"symbol": s, "status": "missing", "reason": "base historica no disponible",
                               "data_gaps": []} for s in symbols]
        else:
            conn = open_readonly(self._db)
            try:
                for s in symbols:
                    try:
                        out["symbols"].append(self._symbol(conn, s, start, now_ms))
                    except Exception as exc:  # noqa: BLE001
                        log.exception("intraday: fallo %s", s)
                        out["symbols"].append({"symbol": s, "status": "missing", "data_gaps": [],
                                               "reason": f"error leyendo bars_1m: {type(exc).__name__}"})
                try:
                    out["news"] = self._news(conn, start, now_ms)
                except Exception as exc:  # noqa: BLE001
                    out["data_gaps"].append(f"noticias: {type(exc).__name__}")
            finally:
                conn.close()
        out["market_moves"] = market_moves(out["symbols"])
        ranked = [s for s in out["symbols"] if s.get("change_pct") is not None]
        out["ranking"] = [{"symbol": s["symbol"], "change_pct": s["change_pct"], "vs_vwap_pct": s.get("vs_vwap_pct")}
                          for s in sorted(ranked, key=lambda s: s["change_pct"], reverse=True)]
        out["macro"] = self.macro()
        return out


def main(argv: list[str] | None = None) -> int:
    """`python -m heatsignal.history.intraday HISTORY_DB MACRO_DB SYM...` -> JSON por stdout.

    El panel lo corre en un proceso aparte: el calculo es Python puro (varios segundos) y dentro del proceso de
    ingesta competiria por el GIL con los websockets de los 4 exchanges, frenando a los dos.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 3:
        print("uso: python -m heatsignal.history.intraday HISTORY_DB MACRO_DB SYM [SYM...]", file=sys.stderr)
        return 2
    macro = args[1] or None
    out = IntradayProvider(args[0], macro).day(args[2:], int(time.time() * 1000))
    json.dump(out, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
