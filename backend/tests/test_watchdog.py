"""Perro guardian de la ingesta (ingestion/watchdog.py): logica de decision, sin systemd."""

from heatsignal.ingestion.watchdog import decide


def test_healthy_resets():
    assert decide(1.5, True, 3, 9999) == (0, False, [])


def test_two_consecutive_failures_restart():
    f, r, why = decide(30, True, 0, 9999)
    assert (f, r) == (1, False) and "30 min" in why[0]
    assert decide(30, False, f, 9999)[:2] == (2, True)


def test_grace_after_start_and_missing_bars():
    f, r, why = decide(None, False, 5, 120)
    assert r is False and any("espero" in w for w in why)
