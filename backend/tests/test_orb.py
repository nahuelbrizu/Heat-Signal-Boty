"""Rangos de apertura por sesion (history/orb.py, orb-v1)."""

from __future__ import annotations

from datetime import date

import pytest

from heatsignal.history import orb as O

M = O.MIN_MS


def test_session_open_dst_and_weekends():
    # Nueva York 09:30: 14:30 UTC en invierno, 13:30 UTC en verano; Londres 08:00: 08:00 / 07:00 UTC
    assert O.session_open_ms("ny", date(2026, 12, 8)) % O.DAY_MS == (14 * 60 + 30) * M
    assert O.session_open_ms("ny", date(2026, 7, 8)) % O.DAY_MS == (13 * 60 + 30) * M
    assert O.session_open_ms("londres", date(2026, 7, 8)) % O.DAY_MS == 7 * 60 * M
    assert O.session_open_ms("asia", date(2026, 12, 8)) % O.DAY_MS == 0  # 09:00 Tokio = 00:00 UTC
    assert O.session_open_ms("ny", date(2026, 12, 12)) is None  # sabado
    assert O.session_open_ms("asia", date(2026, 12, 12)) is not None
    from heatsignal.lab.builder import SESSIONS_OPEN

    assert O.SESSIONS_OPEN == SESSIONS_OPEN  # misma definicion que el laboratorio


def _bars(prices, start=0, spread=0.0):
    return {start + i * M: (p + spread, p - spread, p) for i, p in enumerate(prices)}


def test_break_follow_fail_and_gaps():
    rng = [100.0, 101.0] * 15  # rango 100-101 (ancho 1)
    up = _bars(rng + [100.5] * 5 + [101.5, 101.8, 102.2])
    a = O.analyze(up, 0, 10 * 3_600_000)
    assert a["state"] == "ruptura" and a["side"] == "arriba" and a["break_ms"] == 35 * M
    assert a["outcome"] == "sigue" and a["target"] == 102.0 and a["width_pct"] == pytest.approx(1.0)
    fail = O.analyze(_bars(rng + [99.5, 100.5, 101.2, 99.8]), 0, 10 * 3_600_000)
    assert fail["side"] == "abajo" and fail["outcome"] == "falla"
    inside = O.analyze(_bars(rng + [100.5] * 10), 0, 40 * M)
    assert inside["state"] == "dentro"
    assert O.analyze(_bars(rng + [100.5] * 10), 0, 10 * 3_600_000)["state"] == "sin_ruptura"
    assert O.analyze({}, 0, 10 * M)["state"] == "formando"
    gap = O.analyze(_bars([100.0] * 20), 0, 10 * 3_600_000)
    assert gap["state"] == "sin_datos" and "20 de 30" in gap["gap"]
    still = O.analyze(_bars(rng + [101.5]), 0, 32 * M)  # rompio y todavia no paso nada
    assert still["outcome"] == "abierta"


def test_summarize_counts_and_ci():
    days = ([{"state": "ruptura", "side": "arriba", "outcome": "sigue"}] * 6 +
            [{"state": "ruptura", "side": "abajo", "outcome": "falla"}] * 3 +
            [{"state": "ruptura", "side": "abajo", "outcome": "abierta"}, {"state": "sin_ruptura"}, {"state": "sin_datos"}])
    s = O.summarize(days)
    assert s["days"] == 11 and s["no_data"] == 1 and s["breaks"] == 10 and s["by_side"] == {"arriba": 6, "abajo": 4}
    assert s["resolved"] == 9 and s["follow"] == 6 and s["open"] == 1
    lo, hi = s["follow_ci95"]
    assert lo < 6 / 9 < hi
    assert O.summarize([])["follow_rate"] is None
